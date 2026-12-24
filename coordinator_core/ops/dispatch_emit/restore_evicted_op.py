"""Restore a halted run's evicted work from its recorded own delta."""
from pathlib import Path

from coordinator_core.ipc import CallerFacingValidationError, register_op
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.halt_tree_evict import (
    HEAD_SUPERSEDED,
    OWN_EDIT_SUPERSEDED,
    _load,
    _read,
    restore_own_delta,
)
from coordinator_core.ops.dispatch_emit.kept_work import blob_sha


#: Typed refusal: evicted work is recorded but every path was skipped for a reason that is not drift.
RESTORE_NOTHING_REFUSAL = "restore-evicted-nothing-restored"

_SETTLED_STATUSES = frozenset({"restored", "already-restored", OWN_EDIT_SUPERSEDED, HEAD_SUPERSEDED})
# A path another writer moved, or a legacy record naming no base, is left untouched and never blocks the resume.
_NON_BLOCKING_REASONS = frozenset({"restore-drift", "older-than-head", "unknown-base"})


def _refusal_text(root: Path, rec: Path, paths: dict) -> str:
    """`RESTORE_NOTHING_REFUSAL` plus each skipped path with its reason, evicted blob and current blob."""
    index = _load(rec)
    parts = []
    for rel, item in sorted(paths.items()):
        entry = index.get(rel) or {}
        current = _read(root, rel)
        parts.append(
            f"{rel} ({item.get('reason') or item.get('status')}; evicted blob {entry.get('blob')}, "
            f"current blob {'absent' if current is None else blob_sha(current)})"
        )
    return f"{RESTORE_NOTHING_REFUSAL}: " + "; ".join(parts)


@register_op("dispatch.restore_evicted")
def _handler(params: dict, repo_root: Path | None = None) -> dict:
    """Restore the run's evicted own delta; `refused` (a non-null string naming each path and both blobs) appears
    only when every path was skipped for a reason other than own-edit or foreign drift.
    With `hand_edit_paths` (list) it instead records the EM's hand edit of those run-declared paths as the run's own write print (halted or not).
    `accept_blobs` (`{path: digest}`, as a landing refusal prints it) accepts exactly those file bytes as the run's own;
    the digest `deleted` accepts that the file is gone, and `snapshot_id` takes the bytes from that frozen snapshot."""
    if repo_root is None:
        raise CallerFacingValidationError("dispatch.restore_evicted requires a repository")
    root = Path(repo_root)
    if "accept_blobs" in params and "hand_edit_paths" not in params:
        raise CallerFacingValidationError("accept_blobs needs hand_edit_paths")
    if "hand_edit_paths" in params:
        from coordinator_core.ops.dispatch_emit.hand_edit_record import record_hand_edits

        try:
            record_dir(root, params.get("run_id"))
        except ValueError as exc:
            raise CallerFacingValidationError(str(exc)) from exc
        return record_hand_edits(
            root, params["run_id"], params["hand_edit_paths"], str(params.get("session_id") or ""),
            params.get("accept_blobs"), params.get("snapshot_id"), params.get("snapshot_run_id"),
        )
    run_id = params.get("run_id")
    try:
        record = record_dir(root, run_id)
    except ValueError as exc:
        raise CallerFacingValidationError(str(exc)) from exc
    paths = restore_own_delta(root, record, run_id)
    settled = any(
        item["status"] in _SETTLED_STATUSES or item.get("reason") in _NON_BLOCKING_REASONS for item in paths.values()
    )
    if paths and not settled:
        return {"refused": _refusal_text(root, record, paths), "paths": paths}
    return {"paths": paths}
