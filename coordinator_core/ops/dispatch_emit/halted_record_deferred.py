"""The deferred halt record of a run whose land ref is diverged: persisted beside the run record, committed once the divergence is reconciled."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

from coordinator_core.atomic_replace import atomic_write_bytes
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

DEFERRED_FILE = "halted-record-deferred.json"


def _path(root: Path, run_id: str) -> Path:
    return record_dir(root, run_id) / DEFERRED_FILE


def defer(root: Path, run_id: str, params: dict) -> Optional[Path]:
    """Persist the halted-record call `params` for `run_id`; the file stays out of every commit until `flush` lands it. None when it cannot be written."""
    path = _path(root, run_id)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(path, json.dumps(params, sort_keys=True, default=str).encode("utf-8"))
    except (OSError, TypeError, ValueError):
        return None
    return path


def discard(root: Path, run_id: str) -> None:
    """Remove the run's deferred halt record once its commit has landed."""
    _path(root, run_id).unlink(missing_ok=True)


def pending(root: Path, run_id: str) -> Optional[dict]:
    """The deferred halted-record params of `run_id`, or None."""
    try:
        data = json.loads(_path(root, run_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def flush(root: Path, repo_root: Path, run_id: str) -> dict:
    """Commit the run's deferred halt record through `commit_halted_record` once its land ref is not diverged.

    Returns `{}` when nothing is deferred; `{"deferred": "land-ref-diverged", ...}` while the divergence stands
    (the record stays deferred, no commit is made); else the `commit_halted_record` reply, and the deferred file
    is removed only when that reply is `committed`."""
    params = pending(root, run_id)
    if params is None:
        return {}
    from coordinator_core.ops.dispatch_emit import upstream_behind
    from coordinator_core.ops.dispatch_emit.halted_record_commit import commit_halted_record

    verdict = upstream_behind.check(root, run_id, mutate=False)
    if verdict.state == upstream_behind.DIVERGED:
        return {"deferred": "land-ref-diverged", "land_ref_ahead": verdict.ahead, "land_ref_behind": verdict.behind}
    reply = commit_halted_record(root, repo_root, params)
    if reply.get("committed") is True:
        discard(root, run_id)
    return reply
