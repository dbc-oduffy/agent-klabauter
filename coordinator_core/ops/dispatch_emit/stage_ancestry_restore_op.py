"""``dispatch.restore_stage_ancestry``: return a run's record to the Stage ancestry a manifest sha names.

Params: ``{run_id, manifest_sha?}``; ``manifest_sha`` is a hex prefix (4 to 64 chars) and defaults to the
manifest sha256 the run's stage receipt pins. Source order: the ancestry retained under
``<record>/stage-ancestry/`` (`stage_ancestry.find`: manifest, run-stage and receipt restored byte-identically),
then the content-addressed stores a stage leaves behind (reader script, spill file, staged twin), where only the
manifest is recovered and only while the current receipt pins it; the run-stage is then re-stamped ``staged``
through `ask_contract.write_run_stage_at`. Manifest bytes are always sha256-verified and never fabricated; a
missing source refuses naming the sha. Reply: ``{ok, run_id, manifest_sha256, manifest_path, source,
run_stage, receipt_matches_manifest}`` (``run_stage`` is ``restored`` or ``rebuilt``) or ``{ok: False, refusal}``.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any, Optional

from coordinator_core.atomic_replace import atomic_write_bytes
from coordinator_core.ipc import register_op
from coordinator_core.lifecycle import main_worktree_root
from coordinator_core.ops._path_guard import safe_id
from coordinator_core.ops.dispatch_emit import ask_stage_receipt, nested_run_contract, reply_sidecar, stage_ancestry

OP_RESTORE_STAGE_ANCESTRY = "dispatch.restore_stage_ancestry"
_HEX_PREFIX = re.compile(r"[0-9a-f]{4,64}")
_STAGED_INLINE = re.compile(r"^const _STAGED_INLINE = (?:_unpackStaged\()?", re.MULTILINE)
_READER_PREFIX = reply_sidecar.READER_META + "return "


def _refuse(message: str, run_id: Optional[str] = None) -> dict:
    out: dict[str, Any] = {"ok": False, "refusal": message}
    if run_id is not None:
        out["run_id"] = run_id
    return out


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _reader_candidates(root: Path, prefix: str) -> list[bytes]:
    """Manifest bytes carried by each stage reader script whose file name starts with `prefix`."""
    out: list[bytes] = []
    folder = root / reply_sidecar.READER_ROOT
    try:
        paths = sorted(folder.glob(f"{prefix}*.js"))
    except OSError:
        return out
    for path in paths:
        try:
            script = path.read_text(encoding="ascii")
            if not script.startswith(_READER_PREFIX) or not script.rstrip().endswith(";"):
                continue
            literal = script[len(_READER_PREFIX):].rstrip()[:-1]
            out.append(json.loads(literal).encode("ascii"))
        except (OSError, ValueError, UnicodeError):
            continue
    return out


def _spill_candidates(root: Path, run_id: str, prefix: str) -> list[bytes]:
    out: list[bytes] = []
    try:
        paths = sorted((root / "scratch" / "warp").glob(f"{run_id}.staged-{prefix}*.spill.json"))
    except OSError:
        return out
    for path in paths:
        try:
            out.append(path.read_bytes())
        except OSError:
            continue
    return out


def _twin_candidates(root: Path, run_id: str, prefix: str) -> list[bytes]:
    """Manifest bytes inlined (plain or packed) in each staged twin of the run whose sha starts with `prefix`."""
    out: list[bytes] = []
    try:
        paths = sorted((root / "scratch" / "warp").glob(f"{run_id}.staged-{prefix}*.workflow.mjs"))
    except OSError:
        return out
    for path in paths:
        try:
            script = path.read_text(encoding="utf-8")
            found = _STAGED_INLINE.search(script)
            if found is None:
                continue
            payload, _ = json.JSONDecoder().raw_decode(script, found.end())
            text = payload["text"]
            pack = payload.get(nested_run_contract.STAGED_PACK_KEY)
            if pack:
                parts = text.split(pack["m"])
                for i in range(1, len(parts), 2):
                    parts[i] = pack["t"][int(parts[i], 36)]
                text = "".join(parts)
            out.append(text.encode("ascii"))
        except (OSError, ValueError, KeyError, IndexError, TypeError, UnicodeError):
            continue
    return out


def _store_manifest(root: Path, run_id: str, prefix: str) -> tuple[Optional[bytes], Optional[str]]:
    """The sha-verified manifest bytes a stage store holds for `prefix`, and the store's name."""
    for name, candidates in (
        ("reader", lambda: _reader_candidates(root, prefix)),
        ("spill", lambda: _spill_candidates(root, run_id, prefix)),
        ("twin", lambda: _twin_candidates(root, run_id, prefix)),
    ):
        for raw in candidates():
            if _sha(raw).startswith(prefix):
                return raw, name
    return None, None


def _receipt_pin(record: Path) -> Optional[str]:
    data = ask_stage_receipt._read_receipt(record)
    return None if data is None else str(data["manifest_handle"].get("sha256") or "") or None


def _receipt_matches(record: Path) -> bool:
    data = ask_stage_receipt._read_receipt(record)
    return data is not None and ask_stage_receipt._manifest_matches(record, data["manifest_handle"])


def _rebuild_run_stage(record: Path) -> None:
    from coordinator_core.ops.dispatch_emit import ask_contract

    ask_contract.write_run_stage_at(record, "staged")


def restore_ancestry(root: Path, params: dict) -> dict:
    """The ``dispatch.restore_stage_ancestry`` reply for `params` over the main worktree `root`."""
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    run_id = params.get("run_id")
    if not isinstance(run_id, str) or not safe_id(run_id):
        return _refuse("run_id must be a single safe path segment")
    record = record_dir(root, run_id)
    if not record.is_dir():
        return _refuse(f"no run record at {record.as_posix()}", run_id)
    with stage_ancestry.hold(record):
        wanted = params.get("manifest_sha")
        if wanted is None:
            wanted = _receipt_pin(record)
            if wanted is None:
                return _refuse("manifest_sha not given and the run has no readable stage receipt to pin one", run_id)
        prefix = str(wanted).strip().lower()
        if not _HEX_PREFIX.fullmatch(prefix):
            return _refuse(f"manifest_sha {wanted!r} is not a 4 to 64 character hex prefix", run_id)
        snap = stage_ancestry.find(record, prefix)
        if snap is not None and snap.manifest is not None:
            stage_ancestry.restore(record, snap)
            source, manifest_raw = "retained", snap.manifest
            if snap.run_stage is None:
                _rebuild_run_stage(record)
                run_stage = "rebuilt"
            else:
                run_stage = "restored"
        else:
            manifest_raw, source = _store_manifest(root, run_id, prefix)
            if manifest_raw is None:
                return _refuse(
                    f"no retained ancestry, stage reader, spill or staged twin holds a manifest with sha256 prefix "
                    f"{prefix!r}; nothing was changed", run_id,
                )
            pinned = _receipt_pin(record)
            if pinned is None or not pinned.startswith(prefix):
                return _refuse(
                    f"manifest sha256 prefix {prefix!r} was found in the {source} store but the run's stage receipt "
                    f"does not pin it (receipt pins {pinned!r}); nothing was changed", run_id,
                )
            atomic_write_bytes(record / ask_stage_receipt.MANIFEST_NAME, manifest_raw, preserve_mode=False)
            _rebuild_run_stage(record)
            run_stage = "rebuilt"
        return {
            "ok": True, "run_id": run_id, "manifest_sha256": _sha(manifest_raw),
            "manifest_path": (record / ask_stage_receipt.MANIFEST_NAME).relative_to(root).as_posix(),
            "source": source, "run_stage": run_stage, "receipt_matches_manifest": _receipt_matches(record),
        }


@register_op(OP_RESTORE_STAGE_ANCESTRY)
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "dispatch.restore_stage_ancestry": restore a run's manifest, run-stage and receipt to the ancestry a manifest sha names."""
    if repo_root is None:
        return _refuse(f"{OP_RESTORE_STAGE_ANCESTRY} requires repo_root")
    try:
        return restore_ancestry(main_worktree_root(Path(repo_root)), params if isinstance(params, dict) else {})
    except (OSError, ValueError) as exc:
        return _refuse(f"{type(exc).__name__}: {exc}")
