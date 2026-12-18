"""``dispatch.cancel_run``: terminally cancels a run that holds no halt record, no live fire and no withheld path.

Params: ``run_id`` (required), ``reason`` (required, non-empty), ``superseded_by`` (optional: a full commit sha or a
run id). For a minted, re-armed (``resumed`` or marker-less) or halted run that no fire holds and that withholds no
path: ``halted.json`` is rewritten ``status: closed`` carrying ``cancelled: {reason, at, superseded_by?}`` (the
terminal marker every closed-status reader already honours), the run-stage stamps ``halted``, the run token is
retired, the run leaves the live-run index, the halt-withheld index and the live listings, and the run's sizing
moves to ``superseded`` (``superseded_by`` given, which also writes the ``dispatch.supersede_slice`` fire-block
marker) or ``declined``. A sizing already terminal stays as it is; one in another status is reported under
``sizing.error`` and left unwritten. A sizing a live run is also bound to (``live_co_bound_run``: a run holding
a token, or a chained descendant not landed, closed or superseded) is left untouched and reported as
``sizing: {rel, kept: "bound to live run <id>"}``. The run's baton (``run-baton.json``) at ``ready_to_fire`` closes with
``closed_reason: cancelled``; a baton in another state is left as it is and a close failure is reported under
``baton.error``. Repeating a cancel replies ``already_cancelled``.
Refuses, writing nothing, when a headless fire is pending or running for the run, a path is withheld
(``dispatch.close_halted_run_superseded`` / ``dispatch.close_halted_run_rejected`` own those), a terminal commit holds the run's
claimed token, or the run already landed, closed or superseded. No git spawn and no closure commit.
Reply: ``{ok, run_id, recorded, sizing, baton, token_retired, already_cancelled, superseded_by?}`` or ``{ok: false, error}``.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from coordinator_core.ipc import register_op
from coordinator_core.lifecycle import main_worktree_root

OP_NAME = "dispatch.cancel_run"
CANCELLED_FIELD = "cancelled"


def _refuse(error: str) -> dict:
    return {"ok": False, "error": error}


def _successor(params: dict) -> tuple:
    """``(by, None)`` (``by`` empty when absent) or ``(None, refusal)``."""
    from coordinator_core.ops._path_guard import safe_id

    by = params.get("superseded_by")
    if by is None:
        return "", None
    by = by.strip() if isinstance(by, str) else ""
    if not by or not safe_id(by):
        return None, "superseded_by must be a full commit sha or a run id"
    return by, None


def _retire_sizing(root: Path, run_id: str, sizing_rel: Optional[str], by: str, reason: str) -> dict:
    """The sizing outcome: ``{rel, status}`` or ``{rel, error}``. Never raises (the run is already cancelled)."""
    from coordinator_core.locked_write import LockTimeout, MutateAbort
    from coordinator_core.ops._path_guard import contained_path
    from coordinator_core.ops.sizing_supersede import _SUPERSEDABLE_FROM, retire_sizing
    from coordinator_core.session import record_homes

    if not sizing_rel:
        return {"rel": None, "status": "unbound"}
    target = contained_path(root / sizing_rel, [Path(record_homes.home_dir(str(root), "sizings"))])
    if target is None or not target.is_file():
        return {"rel": sizing_rel, "error": "sizing not found under state/sizings/"}
    status = "superseded" if by else "declined"
    note = f"run {run_id} cancelled: {reason}" + (f" (superseded by {by})" if by else "")
    allowed = _SUPERSEDABLE_FROM if by else frozenset({"routed"})
    try:
        result = retire_sizing(target, status, note, root, allowed)
    except (MutateAbort, LockTimeout, OSError) as exc:
        return {"rel": sizing_rel, "error": str(exc.args[0]) if exc.args else type(exc).__name__}
    return {"rel": sizing_rel, "status": status, "applied": result["applied"]}


def live_co_bound_run(root: Path, run_id: str, sizing_rel: Optional[str]) -> Optional[str]:
    """The id of another run bound to `sizing_rel` that is live, else None: one that holds a run token, or a
    chained descendant of `run_id` (its `chain_parent` lineage reaches `run_id`) whose marker is not landed,
    closed or superseded. Only runs minted after `run_id` are scanned for descent (run ids sort by mint
    time). Never raises: an unreadable record is not live."""
    if not sizing_rel:
        return None
    import os

    from coordinator_core.ops import warp_run_deliverable
    from coordinator_core.ops.dispatch_emit import halted_run, run_token
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, read_run_stage, record_dir

    try:
        for record in run_token.held_records(root):
            other = record.get("run_id")
            if isinstance(other, str) and other != run_id and halted_run.bound_sizing_rel(root, other) == sizing_rel:
                return other
        with os.scandir(root / RECORD_DIR_ROOT) as entries:
            names = sorted(e.name for e in entries if e.is_dir() and e.name > run_id)
    except (OSError, ValueError):
        return None
    ended = (halted_run.STATUS_LANDED, halted_run.STATUS_CLOSED, halted_run.STATUS_SUPERSEDED)
    for name in names:
        try:
            if halted_run.bound_sizing_rel(root, name) != sizing_rel:
                continue
            if run_id not in warp_run_deliverable.chain_ancestors(root, name):
                continue
            if (halted_run._read(record_dir(root, name)) or {}).get("status") in ended:
                continue
            if (read_run_stage(root, name) or {}).get("stage") == "landed":
                continue
        except (OSError, ValueError):
            continue
        return name
    return None


def _retire_baton(root: Path, run_id: str) -> dict:
    """The baton outcome: ``{rel, deployment_state}``, ``{rel, error}`` or ``{rel: None, status: unbound}``. Never raises.

    A baton at ``ready_to_fire`` closes with ``closed_reason: cancelled``; any other state is reported and left as it is."""
    from coordinator_core.frontmatter.primitives import read_fm_field, split_frontmatter
    from coordinator_core.ops import handoff_transition
    from coordinator_core.ops.dispatch_emit import ask_contract

    rel = ask_contract.read_run_baton(root, run_id)
    if not rel:
        return {"rel": None, "status": "unbound"}
    try:
        path = handoff_transition._resolve_path(rel, root)
        split = split_frontmatter(path.read_text(encoding="utf-8"))
        state = read_fm_field(split.fm_text, "deployment_state") if split else None
        if state != "ready_to_fire":
            return {"rel": rel, "deployment_state": state}
        reply = handoff_transition._close(rel, "cancelled", root, root)
    except Exception as exc:  # noqa: BLE001 - the run is already cancelled; report the baton error
        return {"rel": rel, "error": str(exc.args[0]) if exc.args else type(exc).__name__}
    if reply.get("exit_code") != 0:
        return {"rel": rel, "error": reply.get("error", "close refused")}
    return {"rel": rel, "deployment_state": "closed"}


def _cancel(root: Path, record: Path, run_id: str, marker: Optional[dict], by: str, reason: str) -> dict:
    from coordinator_core.ops.dispatch_emit import halted_run, halted_withheld_index, live_run_writes, run_token
    from coordinator_core.ops.dispatch_emit.ask_contract import stamp_run_stage_at
    from coordinator_core.ops.dispatch_emit.halted_run_superseded import _end_parent_ask

    sizing_rel = halted_run.bound_sizing_rel(root, run_id)
    at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    cancelled = {"reason": reason, "at": at, **({"superseded_by": by} if by else {})}
    halted_run._write(record, {
        **(marker or {"halted": run_id, "sizing_rel": sizing_rel}),
        "status": halted_run.STATUS_CLOSED,
        "closed": {"reason": f"cancelled: {reason}", "at": at},
        CANCELLED_FIELD: cancelled,
    })
    retired = run_token.discard(root, run_id, wake=False) is not None
    halted_withheld_index.remove_run(root, run_id)
    live_run_writes.index_remove(root, run_id)
    halted_run._live_index_drop(record)
    stamp_run_stage_at(record, "halted")
    live = live_co_bound_run(root, run_id, sizing_rel)
    sizing = {"rel": sizing_rel, "kept": f"bound to live run {live}"} if live else _retire_sizing(root, run_id, sizing_rel, by, reason)
    baton = _retire_baton(root, run_id)
    if by:
        from coordinator_core.ops.dispatch_emit.sibling_hold import SupersedeRefused, mark_superseded

        try:
            mark_superseded(root, run_id, by)
        except SupersedeRefused:
            pass
    _end_parent_ask(root, run_id, sizing_rel)
    reply = {
        "ok": True, "run_id": run_id, "recorded": (record / halted_run.HALTED_FILE).relative_to(root).as_posix(),
        "sizing": sizing, "baton": baton, "token_retired": retired, "already_cancelled": False,
    }
    if by:
        reply["superseded_by"] = by
    return reply


@register_op(OP_NAME)
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "dispatch.cancel_run": refuse a live fire or withheld path, else cancel the run terminally."""
    from coordinator_core.ops._path_guard import safe_id
    from coordinator_core.ops.dispatch_emit import ask_contract, halted_run, run_token

    if repo_root is None:
        return _refuse(f"{OP_NAME} requires repo_root")
    params = params if isinstance(params, dict) else {}
    run_id, reason = params.get("run_id"), params.get("reason")
    if not isinstance(run_id, str) or not run_id or not safe_id(run_id):
        return _refuse(f"{OP_NAME} requires a safe string run_id")
    if not isinstance(reason, str) or not reason.strip():
        return _refuse(f"{OP_NAME} requires a non-empty reason")
    by, why = _successor(params)
    if by is None:
        return _refuse(why)
    root = main_worktree_root(Path(repo_root))
    record = ask_contract.record_dir(root, run_id)
    if not record.is_dir():
        return _refuse(f"{run_id} has no run record")
    try:
        marker = halted_run.read_strict_run(record)
        withheld = halted_run.halted_withheld_strict(record)
    except halted_run.UnreadableHaltRecord as exc:
        return _refuse(f"{exc.reason}: halt marker unreadable; {run_id} is not cancelled")
    except ValueError as exc:
        return _refuse(str(exc))
    held = marker or {}
    status = held.get("status")
    if status == halted_run.STATUS_CLOSED and CANCELLED_FIELD in held:
        return {"ok": True, "run_id": run_id, "already_cancelled": True, "cancelled": held[CANCELLED_FIELD]}
    if status in (halted_run.STATUS_LANDED, halted_run.STATUS_CLOSED, halted_run.STATUS_SUPERSEDED):
        return _refuse(f"{run_id} is {status}; only a minted, re-armed or halted run cancels")
    if (ask_contract.read_run_stage(root, run_id) or {}).get("stage") == "landed":
        return _refuse(f"{run_id} landed; only a minted, re-armed or halted run cancels")
    from coordinator_core.git import call_io_scope

    call_io_scope.invalidate("fire-records")
    if halted_run.fire_live(root, run_id):
        return _refuse(f"{run_id} has a live fire; stop it with workflow.cancel, then cancel the run")
    if withheld:
        return _refuse(
            f"{run_id} withholds {len(withheld)} path(s) ({', '.join(sorted(withheld)[:3])}); "
            "close it with dispatch.close_halted_run_superseded or dispatch.close_halted_run_rejected"
        )
    if run_token._read_rec(root, run_id, claimed=True) is not None:
        return _refuse(f"{run_id} holds a claimed token; a terminal commit is in flight, wait for it")
    return _cancel(root, record, run_id, marker, by, reason.strip())
