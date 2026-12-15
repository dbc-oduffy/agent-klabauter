"""Bind explicit-path frozen review slices to a halted run: the bind check, the bind record, the regenerate rewrite."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Iterable, Optional

from coordinator_core.atomic_replace import atomic_write_bytes
from coordinator_core.ops.dispatch_emit import ask_contract, halted_run, halted_withheld_index
from coordinator_core.ops.dispatch_emit.ask_fanout_contract import STATUS_HALTED
from coordinator_core.ops.dispatch_emit.run_add_writes import ADD_WRITES_FILE

FROZEN_BIND_FILE = "frozen-bind.json"


def _witnessed_add_writes(record_dir: Path) -> tuple:
    """Normalised paths of `add_writes.jsonl` lines carrying a non-empty `witness`; never raises."""
    try:
        text = (Path(record_dir) / ADD_WRITES_FILE).read_text(encoding="utf-8")
    except (OSError, ValueError):
        return ()
    out = []
    for line in text.splitlines():
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        path, witness = obj.get("path"), obj.get("witness")
        if isinstance(path, str) and path and isinstance(witness, str) and witness.strip():
            out.append(halted_withheld_index._norm(path))
    return tuple(out)


def _within(path: str, footprint: Iterable[str]) -> bool:
    for entry in footprint:
        if path == entry or path.startswith(entry.rstrip("/") + "/"):
            return True
    return False


def check_bind(repo_root, run_id: str, paths) -> dict:
    """Check explicit `paths` against the halted run's footprint (manifest footprint plus witnessed add_writes).

    Returns `{"ok": bool, "paths": [normalised paths], "added": [witnessed-only paths], "refusal": str | None}`.
    `added` is present on acceptance: accepted paths that came only from a witnessed add_writes line.
    The refusal names the run or every path outside the footprint.
    """
    def refuse(text: str, normed=()) -> dict:
        return {"ok": False, "paths": list(normed), "refusal": text}

    try:
        record_dir = ask_contract.record_dir(Path(repo_root), run_id)
    except ValueError:
        return refuse(f"run id {run_id!r} is not a safe run id")
    try:
        marker = halted_run.read_strict(record_dir)
    except ValueError as exc:
        return refuse(f"run {run_id} is not halted: {exc}")
    if not isinstance(marker, dict) or marker.get("status") != STATUS_HALTED:
        return refuse(f"run {run_id} is not halted")
    if not isinstance(paths, (list, tuple)) or not paths or not all(isinstance(p, str) and p for p in paths):
        return refuse(f"paths for run {run_id} must be a non-empty list of path strings")
    normed = sorted({halted_withheld_index._norm(p) for p in paths})
    declared = set(halted_withheld_index._manifest_declared(record_dir))
    witnessed = set(_witnessed_add_writes(record_dir))
    outside = [p for p in normed if not _within(p, declared | witnessed)]
    if outside:
        return refuse(
            f"paths outside run {run_id} declared writes and witnessed add_writes: " + ", ".join(outside),
            normed,
        )
    added =[p for p in normed if p in witnessed and not _within(p, declared)]
    return {"ok": True, "paths": normed, "added": added, "refusal": None}


def record_bind(
    record_dir, base: str, slice_prefix: str, paths, added: Optional[Iterable[str]] = None,
    pre_review_manifest: Optional[str] = None,
) -> Path:
    """Write `frozen-bind.json` atomically under `record_dir`; `added` are the witnessed add_writes paths bound."""
    payload = {
        "base": base,
        "slice_prefix": slice_prefix,
        "paths": sorted(paths),
        "added": sorted(added or ()),
    }
    if isinstance(pre_review_manifest, str) and pre_review_manifest:
        payload["pre_review_manifest"] = pre_review_manifest
    target = Path(record_dir) / FROZEN_BIND_FILE
    target.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_bytes(target, (json.dumps(payload, indent=2) + "\n").encode("utf-8"))
    return target


_PASS_VERDICTS = frozenset({"PASS", "PASSED", "APPROVED", "APPROVE", "CLEAN", "OK", "WARN"})
BOUND_REASON = "bound frozen slice"


def _refuse(text: str) -> dict:
    return {"ok": False, "error": text, "refusal": text}


def _share_sessions(repo_root: Path) -> list:
    from coordinator_core.session.machinery_paths import share_roots

    out = []
    for root in share_roots(str(repo_root)):
        try:
            out.extend(sorted(p for p in Path(root).iterdir() if p.is_dir()))
        except OSError:
            continue
    return out


def _find_manifest(repo_root: Path, bind: dict) -> Optional[Path]:
    from coordinator_core.ops.pre_review_dir import pre_review_dir

    named = bind.get("pre_review_manifest")
    if isinstance(named, str) and named:
        root = Path(repo_root).resolve()
        cand = (root / named).resolve()
        if (cand == root or root in cand.parents) and cand.is_file():
            return cand
    for share in _share_sessions(repo_root):
        cand = pre_review_dir(share, bind["slice_prefix"]) / "manifest.json"
        if cand.is_file():
            return cand
    return None


def _named_for_prefix(name: str, slice_prefix: str) -> bool:
    """A review sidecar is the prefix, or the prefix plus a `-` or `.` boundary, then `.md`."""
    if not name.endswith(".md") or not name.startswith(slice_prefix):
        return False
    rest = name[len(slice_prefix):-len(".md")]
    return rest == "" or rest[:1] in "-."


def _pass_verdict(repo_root: Path, slice_prefix: str, frozen_manifest: Optional[Path] = None) -> tuple:
    """`(ok, detail)`: a reviewer sidecar named for `slice_prefix` states a passing verdict and none states another.

    A sidecar older than `frozen_manifest` judged an earlier freeze and is ignored.
    """
    from coordinator_core.ops.dispatch_emit.terminal_commit_review import _sidecar_verdict

    floor = None
    if frozen_manifest is not None:
        try:
            floor = frozen_manifest.stat().st_mtime
        except OSError:
            floor = None
    seen = []
    for share in _share_sessions(repo_root):
        for cand in sorted(share.glob(f"{slice_prefix}*.md")):
            if not _named_for_prefix(cand.name, slice_prefix) or cand.name.endswith(".review-prep.md"):
                continue
            try:
                if floor is not None and cand.stat().st_mtime < floor:
                    continue
                verdict = _sidecar_verdict(cand.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError):
                continue
            if verdict is not None:
                seen.append(verdict.strip())
    if not seen:
        return False, f"no review verdict sidecar for {slice_prefix}"
    bad = [v for v in seen if "_".join(v.upper().split()) not in _PASS_VERDICTS]
    if bad:
        return False, f"review of {slice_prefix} has no pass verdict: {', '.join(bad)}"
    return True, ""


def _read_json_object(path: Path) -> Optional[dict]:
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return obj if isinstance(obj, dict) else None


def _snapshot_prints(manifest: Path, paths) -> tuple:
    """`(prints, dropped, refusal)`: git blob id of each bound path's frozen bytes; the worktree is never read."""
    from coordinator_core.ops.dispatch_emit.kept_work import blob_sha

    snap = _read_json_object(manifest)
    files = snap.get("files") if snap else None
    if not isinstance(files, dict):
        return {}, [], f"pre-review manifest {manifest} is unreadable"
    normed = {halted_withheld_index._norm(k): v for k, v in files.items() if isinstance(k, str)}
    prints, dropped = {}, []
    for path in paths:
        digest = normed.get(path)
        if digest is None:
            dropped.append(path)
            continue
        try:
            data = (manifest.parent / str(digest)).read_bytes()
        except OSError:
            return {}, [], f"snapshot blob {digest} for {path} is missing"
        if hashlib.sha256(data).hexdigest() != digest:
            return {}, [], f"snapshot blob {digest} for {path} does not match its hash"
        prints[path] = blob_sha(data)
    return prints, dropped, None


def regenerate(repo_root, run_id: str) -> dict:
    """Rewrite the halted run's withheld entries from the frozen snapshot blobs after a pass review.

    Reads `frozen-bind.json`, requires a pass verdict on the bound slice prefix, then sets
    `halted.json` `run_artifacts.withheld`, `withheld-prints.json` and the index entry to the bound paths
    with the git blob id of their pre-review snapshot bytes (a path deleted at the freeze is dropped).
    Returns `{"ok": True, "withheld": [...], "prints": {...}, "dropped": [...]}`, or `{"ok": False,
    "error", "refusal"}` with every store untouched when a check refuses. The three stores are written in order
    (`halted.json`, prints file, index) with no rollback: an OSError mid-sequence propagates and leaves a partial rewrite.
    """
    from coordinator_core.ops.dispatch_emit.write_baseline import WITHHELD_PRINTS_FILE

    root = Path(repo_root)
    try:
        record_dir = ask_contract.record_dir(root, run_id)
    except ValueError:
        return _refuse(f"run id {run_id!r} is not a safe run id")
    bind = _read_json_object(record_dir / FROZEN_BIND_FILE)
    if bind is None:
        return _refuse(f"no bind recorded for run {run_id}")
    prefix, bound = bind.get("slice_prefix"), bind.get("paths")
    if not (isinstance(prefix, str) and prefix and isinstance(bound, list) and bound):
        return _refuse(f"bind record for run {run_id} is malformed")
    try:
        marker = halted_run.read_strict(record_dir)
    except ValueError as exc:
        return _refuse(f"run {run_id} is not halted: {exc}")
    if not isinstance(marker, dict) or marker.get("status") != STATUS_HALTED:
        return _refuse(f"run {run_id} is not halted")
    manifest = _find_manifest(root, {**bind, "slice_prefix": prefix})
    ok, detail = _pass_verdict(root, prefix, manifest)
    if not ok:
        return _refuse(detail)
    if manifest is None:
        return _refuse(f"no pre-review snapshot for {prefix}")
    paths = sorted({halted_withheld_index._norm(p) for p in bound if isinstance(p, str) and p})
    prints, dropped, refusal = _snapshot_prints(manifest, paths)
    if refusal:
        return _refuse(refusal)

    arts = marker.get(halted_run.HALT_RUN_ARTIFACTS_FIELD)
    arts = dict(arts) if isinstance(arts, dict) else {}
    prior_withheld = arts.get("withheld")
    withheld = {k: v for k, v in prior_withheld.items() if isinstance(k, str)} if isinstance(prior_withheld, dict) else {}
    for path in dropped:
        withheld.pop(path, None)
    for path in prints:
        withheld.setdefault(path, BOUND_REASON)
    withheld = dict(sorted(withheld.items()))
    prior_prints = _read_json_object(record_dir / WITHHELD_PRINTS_FILE) or {}
    merged = {
        k: v for k, v in {**prior_prints, **prints}.items()
        if isinstance(k, str) and isinstance(v, str) and k in withheld and k not in dropped
    }

    halted_run._write(record_dir, {**marker, halted_run.HALT_RUN_ARTIFACTS_FIELD: {**arts, "withheld": withheld}}, mirror=False)
    atomic_write_bytes(record_dir / WITHHELD_PRINTS_FILE, (json.dumps(merged, indent=2, sort_keys=True) + "\n").encode("utf-8"))
    halted_withheld_index.add_run(root, run_id, list(withheld), sizing_rel=marker.get("sizing_rel") or None, prints=merged)
    return {"ok": True, "withheld": list(withheld), "prints": merged, "dropped": dropped, "error": None, "refusal": None}
