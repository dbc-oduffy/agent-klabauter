"""``dispatch.release_run_token``: the sanctioned peer release of one warp run token.

Params: ``{"run_id": str}``.
Reply: ``{ok, run_id, released, token_removed, index_entry_removed, claim_markers_removed,
record: {session_id, sizing_rel, minted_at} | None}``; ``released`` is true when the unclaimed
token record, the live-run index entry or a footprint claim marker existed and is now gone, and
``record`` is null only when no token record was held. A stopped run (nothing executes it) is marked
``abandoned`` (``abandoned_marked``) even when nothing was left to release, so its paths stop being claimed;
the marker names this op and the caller's session, and no sweep restarts the run. The token's sha256 is never echoed. Removes the unclaimed record only
(``run_token.discard``), so a terminal commit holding the claim is unaffected. A run marked abandoned
has its record committed (``record_commit``); otherwise no spawn, no git call.
``stage_wait_removed`` is true when the run held a stage-wait record, no fire was live, no hold was set and
``orphan_adopt.orphan_verdict`` read its recorded owner session dead: the record is cleared and the waiters blocked
behind it are woken; that counts in ``released``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from coordinator_core.ipc import register_op
from coordinator_core.ops.dispatch_emit import run_token

OP_NAME = "dispatch.release_run_token"
_ECHOED = ("session_id", "sizing_rel", "minted_at")


@register_op(OP_NAME)
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "dispatch.release_run_token": delete one run's unclaimed token record."""
    if repo_root is None:
        return {"ok": False, "error": f"{OP_NAME} requires repo_root"}
    run_id = params.get("run_id") if isinstance(params, dict) else None
    if not isinstance(run_id, str) or not run_id:
        return {"ok": False, "error": "run_id must be a non-empty string; pass {\"run_id\": \"<id>\"}"}
    root = Path(repo_root)
    from coordinator_core.ops.dispatch_emit import live_run_index

    indexed = _indexed(root, run_id)
    markers = live_run_index.release(root, run_id)
    record = run_token.discard(root, run_id)
    from coordinator_core.ops.dispatch_emit import abandoned_runs, release_halted_path
    from coordinator_core.ops.session_context import resolve_current_session_id

    # trap: a marked run reads "already-halted", so the orphan verdict is taken before the run is marked.
    orphan_wait = _orphan_stage_wait(root, run_id)
    sizing = record.get("sizing_rel") if record else None
    who = {"op": OP_NAME, "session_id": resolve_current_session_id()}
    marked = (
        abandoned_runs.mark_abandoned_if_stopped(root, run_id, sizing if isinstance(sizing, str) else None, **who)
        or release_halted_path.settle_stopped(root, run_id, **who)
        or abandoned_runs.end_released(root, run_id, **who)
    )
    if orphan_wait:
        _clear_stage_wait(root, run_id)
    committed: dict = {}
    if marked:
        from coordinator_core.ops.dispatch_emit.run_record_set import commit_run_record

        committed = commit_run_record(root, root, run_id, f"warp: record abandoned run {run_id}")
    return {
        **({"record_commit": committed} if committed else {}),
        "ok": True,
        "run_id": run_id,
        "abandoned_marked": marked,
        "released": record is not None or indexed or markers > 0 or orphan_wait,
        "stage_wait_removed": orphan_wait,
        "token_removed": record is not None,
        "index_entry_removed": indexed and not _indexed(root, run_id),
        "claim_markers_removed": markers,
        "record": None if record is None else {k: record.get(k) for k in _ECHOED},
    }


def _orphan_stage_wait(root: Path, run_id: str) -> bool:
    """True when the run holds a stage-wait record and its driver is positively dead.
    Trap: an unreadable or absent owner session is not death evidence; a live fire, a hold or a halt marker keeps the record."""
    from coordinator_core.ops.dispatch_emit import halted_run, orphan_adopt, run_hold, stage_wait
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    try:
        if stage_wait.read(root, run_id) is None:
            return False
        if halted_run.fire_live(root, run_id):
            return False
        if run_hold.read_hold_state(record_dir(root, run_id)).kind != run_hold.ABSENT:
            return False
        verdict = orphan_adopt.orphan_verdict(root, run_id, "")
    except Exception:  # noqa: BLE001
        return False
    return bool(verdict.get("orphaned") and verdict.get("recorded_session"))


def _clear_stage_wait(root: Path, run_id: str) -> None:
    """Clear the run's stage-wait record and wake the waiters blocked behind it."""
    from coordinator_core.ops.dispatch_emit import stage_wait

    stage_wait.clear(root, run_id)
    run_token._wake_stage_waiters(root, run_id)


def _indexed(root: Path, run_id: str) -> bool:
    """True when the live-run index holds an entry for `run_id`; False on any read failure."""
    from coordinator_core.ops.dispatch_emit import live_run_index

    try:
        path = live_run_index.index_path(root)
        return path is not None and run_id in live_run_index._load(root, path)
    except Exception:  # noqa: BLE001
        return False
