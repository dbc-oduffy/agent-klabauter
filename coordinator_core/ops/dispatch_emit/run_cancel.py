"""workflow.cancel: stop one live warp run by run_id.

Writes the run's `halted.json` with `halted="cancelled"` (a halted record no refire resumes) and drops
the run from the live-run index, releasing its claim markers. `dispatch.ask_stage` refuses the next
stage start of a run whose marker reads cancelled (`cancelled_refusal`), and the headless driver checks it
before each agent. The run's live headless fire is stopped in-engine (`fire_stop`): identity-verified, tree
leaf-first, driver last. No git.
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from coordinator_core.ipc import register_op
from coordinator_core.lifecycle import main_worktree_root
from coordinator_core.ops._path_guard import safe_id
from coordinator_core.ops.dispatch_emit import halted_run, live_run_index
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, refire_next_action_for
from coordinator_core.ops.dispatch_emit.request_validation import Field, validate_params

CANCELLED = "cancelled"

_PARAMS = (
    Field("run_id", "nonempty_str", required=True),
    Field("reason", "str"),
)

_CHECK_PARAMS = (Field("run_id", "nonempty_str", required=True),)

_DEFAULT_DETAIL = "cancelled by workflow.cancel; fire the sizing fresh"
_UNBOUND_DETAIL = (
    "cancelled by workflow.cancel; the run is bound to no sizing, so no refire resumes it"
)


def cancelled_refusal(record_dir: Path) -> Optional[str]:
    """The refusal text when `record_dir`'s marker is a live `cancelled` halt, else None.

    One marker read. A refire rewrites the marker to `resumed`, which this lets through; a later
    halt of another kind overwrites `cancelled` and is not refused here either.
    """
    marker = halted_run.read_strict(Path(record_dir))
    if marker is None or marker.get("status") != halted_run.STATUS_HALTED or marker.get("halted") != CANCELLED:
        return None
    return (
        f"run {Path(record_dir).name} was cancelled by workflow.cancel; no further stage starts. "
        "Fire its sizing fresh (`args.fresh: true`)."
    )


def cancelled_stop(root: Path, run_id: str) -> Optional[dict]:
    """`{"cancelled": True, "run_id", "error": <refusal text>}` when the run's marker is a live cancel, else None.

    A corrupt marker reads as not cancelled (None), so a caller fails open.
    """
    try:
        refusal = cancelled_refusal(Path(root) / RECORD_DIR_ROOT / run_id)
    except ValueError:
        return None
    if refusal is None:
        return None
    return {"cancelled": True, "run_id": run_id, "error": refusal}


@register_op("workflow.cancelled_check")
def _cancelled_check_handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "workflow.cancelled_check": params `run_id` (str, required). Read-only.

    Replies `cancelled_stop(...)` (`{cancelled: true, run_id, error}`) for a live cancel, else
    `{"cancelled": false, "run_id"}`; an unknown run is not cancelled. `{"error": str}` when repo_root
    is missing or run_id is not a safe id.
    """
    if repo_root is None:
        return {"error": "workflow.cancelled_check requires repo_root"}
    refusal = validate_params("workflow.cancelled_check", params, _CHECK_PARAMS, strict=True)
    if refusal is not None:
        return refusal
    run_id = params["run_id"]
    if not safe_id(run_id):
        return {"error": f"workflow.cancelled_check: run_id {run_id!r} is not a safe run id"}
    root = main_worktree_root(Path(repo_root))
    return cancelled_stop(root, run_id) or {"cancelled": False, "run_id": run_id}


@register_op("workflow.cancel")
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "workflow.cancel": params `run_id` (str, required), `reason` (str, optional).

    Marks the live run cancelled in `state/warp/<run_id>/halted.json` (`halted: "cancelled"`, with a
    `next_action` when the run is bound to a sizing), then drops it from the live-run index and
    releases its claims. Replies `{ok, run_id, halted, sizing, already_cancelled, stopped, stopped_pids, released}`
    (`stopped` is true only when a fire process was ended), plus `fire_still_running`
    (pids) with `released=false` when a verified fire process survives the stop. When no process was stopped and the
    run's fire is an in-session task, the reply adds `task_id`, `fire_id`, `task_still_running: true` and a
    `next_action` naming the TaskStop the caller owes; a non-unique fire owner adds its ownership fields. A run with no record dir, one whose
    marker is landed, closed or superseded replies `{"error": str}`. A run bound to no sizing is
    cancelled the same way with `sizing: null` and a marker carrying no refire `next_action`;
    cancelling an already-cancelled run is an ok that changes nothing but the index.
    """
    if repo_root is None:
        return {"error": "workflow.cancel requires repo_root"}
    refusal = validate_params("workflow.cancel", params, _PARAMS, strict=True)
    if refusal is not None:
        return refusal
    run_id = params["run_id"]
    if not safe_id(run_id):
        return {"error": f"workflow.cancel: run_id {run_id!r} is not a safe run id"}
    root = main_worktree_root(Path(repo_root))
    record_dir = root / RECORD_DIR_ROOT / run_id
    if not record_dir.is_dir():
        return {"error": f"workflow.cancel: unknown run {run_id}: no record dir {RECORD_DIR_ROOT}/{run_id}"}
    try:
        marker = halted_run.read_strict(record_dir)
    except ValueError as exc:
        return {"error": f"workflow.cancel: {exc}"}
    status = (marker or {}).get("status")
    if status in (halted_run.STATUS_LANDED, halted_run.STATUS_CLOSED, halted_run.STATUS_SUPERSEDED):
        return {"error": f"workflow.cancel: run {run_id} is already {status}; nothing to cancel"}
    sizing_rel = halted_run.bound_sizing_rel(root, run_id)
    if status == halted_run.STATUS_HALTED and (marker or {}).get("halted") == CANCELLED:
        return _release(root, run_id, sizing_rel, already_cancelled=True)
    detail = (params.get("reason") or "").strip() or (_DEFAULT_DETAIL if sizing_rel else _UNBOUND_DETAIL)
    prior = marker or {}
    halted_run.write_halt_marker(
        record_dir,
        halted=CANCELLED,
        sizing_rel=sizing_rel,
        plan_rel=prior.get(halted_run.HALT_PLAN_FIELD),
        run_base_sha=prior.get(halted_run.HALT_RUN_BASE_FIELD),
        held_rows=prior.get(halted_run.HALT_HELD_ROWS_FIELD),
        reason=detail,
        next_action=(
            None if sizing_rel is None
            else refire_next_action_for(CANCELLED, run_id=run_id, sizing_rel=sizing_rel, detail=detail)
        ),
    )
    return _release(root, run_id, sizing_rel, already_cancelled=False)


def _task_identity(root: Path, run_id: str) -> dict:
    """Reply fields naming the live in-session task the engine cannot stop, or the non-unique fire ownership."""
    from coordinator_core.ops.workflow_fire import session_runs

    owner = session_runs.resolve_run_fire(root, run_id)
    if owner.status != session_runs.UNIQUE:
        return owner.as_reply()
    task_id = (owner.record or {}).get("task_id")
    if not task_id:
        return {}
    return {
        "task_id": task_id, "fire_id": owner.fire_id, "task_still_running": True,
        "next_action": f"TaskStop task_id={task_id}: the engine cannot stop an in-session workflow script",
    }


def _release(root: Path, run_id: str, sizing_rel: Optional[str], *, already_cancelled: bool) -> dict:
    """Stop the run's live fire(s), then drop the run from the index. The marker is already written, so a
    fire that outlives the stop halts itself at its next agent (`headless.execute`). A surviving verified
    fire PID keeps the run indexed and replies `released=false` with `fire_still_running`."""
    from coordinator_core.ops.dispatch_emit import fire_stop

    fires = fire_stop.stop_run_fires(root, run_id)
    reply = {
        "ok": True, "run_id": run_id, "halted": CANCELLED, "sizing": sizing_rel,
        "already_cancelled": already_cancelled, "stopped": bool(fires["stopped"]),
        "stopped_pids": fires["stopped"],
    }
    if not fires["stopped"]:
        reply.update(_task_identity(root, run_id))
    if fires["survivors"]:
        reply.update(released=False, fire_still_running=fires["survivors"])
        return reply
    live_run_index.remove(root, run_id)
    reply["released"] = live_run_index.run_holds_no_claim(root, run_id)
    return reply
