"""reproduce -- rebuild a derived artifact from its pinned inputs and write the reproduction receipt.

Only ``provenance.verify`` calls this; every gate reads the receipt it writes and never rebuilds
(DR-344, DR-368). ``repo`` inputs are exported from HEAD blobs into a temp directory under the
settings-home scratch key (never ``git worktree``), ``rebuild.argv`` runs there with a bounded timeout,
the rebuilt output is compared with the manifest ``output_digest``, and a match writes
``<artifact>.provenance.receipt.json``. The temp directory is deleted before this returns.
"""
from __future__ import annotations

import json
import os
import secrets
import shutil
import stat
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from coordinator_core import run_scratch
from coordinator_core.provenance.contract import (
    DIGEST_MISMATCH, NO_MANIFEST, NOT_REPRODUCED, Config, ContractError, InputKind, Reason,
    SettingsResolver, Verdict, load_config, load_manifest, manifest_path_for, receipt_path_for,
)
from coordinator_core.provenance.resolve import (
    TreeBlobs, _check_input, inputs_digest, normalize_digest, rebuild_argv_digest, sha256_digest,
)
from coordinator_core.win_portability import no_console_creationflags

REBUILD_TIMEOUT_S = 1800
SCRATCH_KEY = "paths.scratch_root"
SCRATCH_SUBDIR = "provenance-verify"
_PYTHON_NAMES = frozenset({"python", "python3", "py"})
_MARKER_LEN = 400

Runner = Callable[..., "subprocess.CompletedProcess[str]"]


@dataclass(frozen=True)
class ReproduceResult:
    """Outcome of one artifact's verification. ``receipt`` is the written receipt dict, empty unless ok."""

    artifact: str
    verdict: Verdict
    receipt_path: str = ""
    receipt: Optional[dict] = None


def scratch_base(resolver: Optional[SettingsResolver] = None) -> Path:
    """The directory rebuild temp dirs live under; raises ``ContractError`` naming ``paths.scratch_root`` when unset."""
    get = resolver or run_scratch.configured
    value = os.environ.get(run_scratch.SCRATCH_PIN_ENV) or get(SCRATCH_KEY)
    if not value:
        raise ContractError("config", SCRATCH_KEY, f"settings-home key {SCRATCH_KEY!r} is unset; a rebuild needs a scratch root")
    return Path(value) / SCRATCH_SUBDIR


def _rmtree_retry(func, path, _exc) -> None:
    try:
        os.chmod(path, stat.S_IWRITE)
        func(path)
    except OSError:
        pass


def _remove_tree(path: Path) -> None:
    shutil.rmtree(path, onerror=_rmtree_retry)


def _safe_dest(base: Path, rel: str) -> Optional[Path]:
    if not rel or rel.startswith(("/", "\\")) or (len(rel) > 1 and rel[1] == ":") or ".." in rel.replace("\\", "/").split("/"):
        return None
    dest = (base / rel).resolve()
    return dest if base.resolve() in dest.parents else None


def _launch_argv(argv: tuple[str, ...]) -> list[str]:
    head = argv[0]
    return [sys.executable, *argv[1:]] if head.lower() in _PYTHON_NAMES else list(argv)


def reproduce_artifact(
    root: Path, artifact: str, *, resolver: Optional[SettingsResolver] = None,
    cfg: Optional[Config] = None, runner: Runner = subprocess.run,
    base: Optional[Path] = None, now: Optional[datetime] = None,
) -> ReproduceResult:
    """Verify ``artifact``: durable-resolve its inputs at HEAD, rebuild, compare, write the receipt.

    The manifest is read from the worktree. Refuses with the durable-check reasons before any spawn,
    ``digest-mismatch`` when the worktree artifact differs from ``output_digest``, and ``not-reproduced``
    when the rebuild fails, times out, produces nothing, or produces different bytes. A refusal writes no
    receipt and leaves any existing one in place. Raises ``ContractError`` when no scratch root is configured.
    """
    root = Path(root)
    cfg = cfg or load_config(root, resolver)
    if cfg.inert:
        return ReproduceResult(artifact, Verdict.inert(cfg.note))
    try:
        manifest = load_manifest(root / manifest_path_for(artifact))
    except ContractError as exc:
        if exc.code == NO_MANIFEST:
            return ReproduceResult(artifact, Verdict.refused([Reason(NO_MANIFEST, artifact, "no sibling .provenance.json manifest")]))
        return ReproduceResult(artifact, exc.to_verdict())
    blobs = TreeBlobs(root, {})
    reasons: list[Reason] = []
    for inp in manifest.inputs:
        reasons.extend(_check_input(inp, cfg, blobs))
    on_disk = root / artifact
    if on_disk.is_file() and normalize_digest(manifest.output_digest) != sha256_digest(on_disk.read_bytes()):
        reasons.append(Reason(DIGEST_MISMATCH, artifact, "artifact on disk does not match manifest output_digest"))
    if not manifest.rebuild_argv:
        reasons.append(Reason(NOT_REPRODUCED, artifact, "manifest declares no rebuild.argv"))
    if reasons:
        return ReproduceResult(artifact, Verdict.refused(reasons))

    parent = base if base is not None else scratch_base(resolver)
    run_scratch.ensure_root_entry(parent, "provenance.reproduce")
    holder = run_scratch.ensure_root_entry(
        parent / f"rebuild-{os.getpid()}-{secrets.token_hex(6)}", "provenance.reproduce", process_bound=True
    )
    work = holder / "w"  # the rebuild starts in an empty folder; the holder carries the owner mark
    try:
        work.mkdir()
        for inp in manifest.inputs:
            if inp.kind is not InputKind.REPO:
                continue
            data = blobs.read(inp.path)
            dest = _safe_dest(work, inp.path)
            if data is None or dest is None:
                return ReproduceResult(artifact, Verdict.refused([Reason(NOT_REPRODUCED, inp.subject, "input cannot be exported from HEAD")]))
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
        out = _safe_dest(work, artifact)
        if out is None:
            return ReproduceResult(artifact, Verdict.refused([Reason(NOT_REPRODUCED, artifact, "artifact path escapes the rebuild directory")]))
        try:
            proc = runner(
                _launch_argv(manifest.rebuild_argv), cwd=str(work), capture_output=True, text=True,
                timeout=REBUILD_TIMEOUT_S, **no_console_creationflags(),
            )
        except subprocess.TimeoutExpired:
            return ReproduceResult(artifact, Verdict.refused([Reason(NOT_REPRODUCED, artifact, f"rebuild exceeded {REBUILD_TIMEOUT_S}s")]))
        except OSError as exc:
            return ReproduceResult(artifact, Verdict.refused([Reason(NOT_REPRODUCED, artifact, f"rebuild could not start: {exc}")]))
        if proc.returncode != 0:
            tail = (proc.stderr or proc.stdout or "").strip()[-_MARKER_LEN:]
            return ReproduceResult(artifact, Verdict.refused([Reason(NOT_REPRODUCED, artifact, f"rebuild exited {proc.returncode}: {tail}")]))
        if not out.is_file():
            return ReproduceResult(artifact, Verdict.refused([Reason(NOT_REPRODUCED, artifact, "rebuild produced no output at the artifact path")]))
        rebuilt = sha256_digest(out.read_bytes())
    finally:
        _remove_tree(holder)

    if rebuilt != normalize_digest(manifest.output_digest):
        return ReproduceResult(artifact, Verdict.refused([Reason(NOT_REPRODUCED, artifact, f"rebuilt digest {rebuilt} differs from the manifest")]))
    stamp = (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")
    receipt = {
        "output_digest": rebuilt, "inputs_digest": inputs_digest(manifest),
        "rebuild_argv_digest": rebuild_argv_digest(manifest.rebuild_argv), "verified_at": stamp,
    }
    rpath = receipt_path_for(artifact)
    (root / rpath).write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return ReproduceResult(artifact, Verdict.ok(), rpath, receipt)


__all__ = ["REBUILD_TIMEOUT_S", "ReproduceResult", "reproduce_artifact", "scratch_base"]
