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
REOPENED = "reopened"

_PARAMS = (
    Field("run_id", "nonempty_str", required=True),
    Field("reason", "str"),
)

_CHECK_PARAMS = (
    Field("run_id", "nonempty_str", required=True),
    Field("row_id", "nonempty_str", required=False),
)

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


def reopen(root: Path, run_id: str, reason: str) -> bool:
    """Its owner continues a run `workflow.cancel` stopped (Example-Game-Repo 3c561b: a fire was cancelled to stop a bad
    recompose, and the run's revisions and writes had to survive). The `cancelled` marker becomes a `reopened` halt
    that a refire resumes as a full pass; the cancel moves to the marker's history. The reopen stamps a resume
    request, so the refire's live fire supersedes the marker to `resumed` and workflow.revise reads the run live. False when the run is not
    cancelled: nothing is written."""
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

    record_dir = Path(root) / RECORD_DIR_ROOT / run_id
    if cancelled_refusal(record_dir) is None:
        return False
    marker = halted_run.read_strict(record_dir) or {}
    halted_run.write_halt_marker(
        record_dir, halted=REOPENED, sizing_rel=halted_run.bound_sizing_rel(Path(root), run_id),
        reason=f"reopened by its owner after workflow.cancel: {reason}",
        extra={"run_artifacts": marker["run_artifacts"]} if marker.get("run_artifacts") else None,
    )
    halted_run.stamp_resume_requested(record_dir)
    return True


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


def _ancestors(root: Path, run_id: str) -> list[str]:
    """`run_id`'s `LINEAGE_KEYS` ancestors, nearest first (run.json links, depth `_LINEAGE_MAX_DEPTH`, cycle-safe)."""
    from coordinator_core.ops.dispatch_emit import ask_contract as ac

    seen = {run_id}
    out: list[str] = []
    frontier = [run_id]
    for _ in range(ac._LINEAGE_MAX_DEPTH):
        nxt: list[str] = []
        for rid in frontier:
            try:
                run = ac._read_json_object(ac.record_dir(root, rid) / "run.json") or {}
            except ValueError:
                continue
            for key in ac.LINEAGE_KEYS:
                parent = run.get(key)
                if isinstance(parent, str) and parent and parent not in seen:
                    seen.add(parent)
                    out.append(parent)
                    nxt.append(parent)
        if not nxt:
            break
        frontier = nxt
    return out


def _successors(root: Path, run_id: str) -> list[str]:
    """The `superseded_by` chain after `run_id` (depth `_LINEAGE_MAX_DEPTH`, cycle-safe). File reads only."""
    from coordinator_core.ops.dispatch_emit import ask_contract as ac
    from coordinator_core.ops.dispatch_emit.ask_fanout_contract import read_superseded_by

    seen = {run_id}
    out: list[str] = []
    current = run_id
    for _ in range(ac._LINEAGE_MAX_DEPTH):
        try:
            nxt = read_superseded_by(root, current)
        except ValueError:
            break
        if not nxt or nxt in seen or not safe_id(nxt):
            break
        seen.add(nxt)
        out.append(nxt)
        current = nxt
    return out


def exited_owner_live(record: dict) -> bool:
    """True when a fire record stored `exited` still has a driver `owner_alive` reads `live`.

    Only a record carrying a numeric `pid_birth` is re-judged (a recycled pid with no recorded birth
    is not the driver); `unknown` and `dead` both leave the stored verdict standing."""
    if record.get("state") != "exited" or type(record.get("pid_birth")) not in (int, float):
        return False
    pid = record.get("pid")
    if type(pid) is not int or pid <= 0:
        return False
    try:
        from coordinator_core.warm.owner_liveness import owner_alive

        verdict = owner_alive(pid=pid, pid_birth=record["pid_birth"], heartbeat_paths=(record.get("log_path"),))
    except Exception:  # noqa: BLE001 - a failed probe leaves the stored verdict standing
        return False
    return verdict.state == "live"


def run_has_exited_record_with_live_owner(root: Path, run_id: str) -> bool:
    """True when a fire record naming `run_id` is stored `exited` while its owner reads live."""
    from coordinator_core.ops.dispatch_emit import staged_stall

    return any(exited_owner_live(rec) for _, rec in staged_stall.fire_records_for_run(root, run_id))


def _has_live_fire(root: Path, run_id: str) -> bool:
    from coordinator_core.ops.dispatch_emit import staged_stall

    return any(
        rec.get("state") != "exited" or exited_owner_live(rec)
        for _, rec in staged_stall.fire_records_for_run(root, run_id)
    )


def lineage_fire_runs(root: Path, run_id: str) -> list[str]:
    """`run_id`, its `LINEAGE_KEYS` ancestors and its `superseded_by` successors that hold a non-exited fire record."""
    candidates = dict.fromkeys([run_id, *_ancestors(root, run_id), *_successors(root, run_id)])
    return [rid for rid in candidates if _has_live_fire(root, rid)]


def row_start_stop(root: Path, run_id: str) -> Optional[dict]:
    """`cancelled_stop`'s reply, extended: also a stop when `run_id` is superseded or a `superseded_by`
    successor carries a live cancel. File reads only; a corrupt marker reads as not stopped (fail open)."""
    stop = cancelled_stop(root, run_id)
    if stop is not None:
        return stop
    from coordinator_core.ops.dispatch_emit.ask_fanout_contract import read_superseded_by

    for successor in _successors(root, run_id):
        if cancelled_stop(root, successor) is not None:
            return {
                "cancelled": True, "run_id": run_id,
                "error": f"run {run_id} was superseded by {successor}, which was cancelled by workflow.cancel; no further row starts.",
            }
    try:
        marker = halted_run.read_strict(Path(root) / RECORD_DIR_ROOT / run_id)
        superseded = (marker or {}).get("status") == halted_run.STATUS_SUPERSEDED or bool(
            read_superseded_by(root, run_id)
        )
    except ValueError:
        superseded = False
    if superseded:
        return {
            "cancelled": True, "run_id": run_id,
            "error": f"run {run_id} was superseded; no further row starts under it.",
        }
    return None


@register_op("workflow.cancelled_check")
def _cancelled_check_handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "workflow.cancelled_check": params `run_id` (str, required), `row_id` (str, optional). Read-only.

    With `row_id` and no cancel, the reply adds `parked: {row, reason}` when the run's park chain names the row.

    Replies `row_start_stop(...)` (`{cancelled: true, run_id, error}`) for a live cancel, a superseded run or
    a run with a cancelled `superseded_by` successor, else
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
    stop = row_start_stop(root, run_id)
    if stop is not None:
        return stop
    reply = {"cancelled": False, "run_id": run_id}
    row_id = params.get("row_id")
    if row_id:
        reason = _parked_reason(root, run_id, row_id)
        if reason:
            reply["parked"] = {"row": row_id, "reason": reason}
    return reply


def _parked_reason(root: Path, run_id: str, row_id: str) -> Optional[str]:
    """The park reason `row_id` carries on `run_id`'s `resumed_from` chain, else None; a read failure reads as not parked."""
    from coordinator_core.ops.dispatch_emit import run_park_rows

    try:
        return run_park_rows.read_chain(root, run_id).get(row_id)
    except (OSError, ValueError, KeyError):
        return None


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
    marker is landed, closed or superseded replies `{"error": str}` unless a run of its lineage
    (`lineage_fire_runs`) holds a live fire: each such run is then marked cancelled and stopped. A run bound to no sizing is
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
    ended = status in (halted_run.STATUS_LANDED, halted_run.STATUS_CLOSED, halted_run.STATUS_SUPERSEDED)
    fire_runs = lineage_fire_runs(root, run_id)
    if ended and not fire_runs:
        return {"error": f"workflow.cancel: run {run_id} is already {status}; nothing to cancel"}
    sizing_rel = halted_run.bound_sizing_rel(root, run_id)
    already = status == halted_run.STATUS_HALTED and (marker or {}).get("halted") == CANCELLED
    targets = ([] if ended else [run_id]) + [r for r in fire_runs if r != run_id or ended]
    for rid in targets:
        _mark_cancelled(root, rid, params.get("reason"))
    others = [r for r in targets if r != run_id]
    return _release(root, run_id, sizing_rel, already_cancelled=already, others=others)


def _mark_cancelled(root: Path, run_id: str, reason: Optional[str]) -> None:
    """Write `run_id`'s cancelled halt marker unless it already reads cancelled; no record dir or a corrupt marker writes nothing."""
    record_dir = root / RECORD_DIR_ROOT / run_id
    if not record_dir.is_dir():
        return
    try:
        marker = halted_run.read_strict(record_dir)
    except ValueError:
        return
    prior = marker or {}
    if prior.get("status") == halted_run.STATUS_HALTED and prior.get("halted") == CANCELLED:
        return
    if prior.get("status") in (halted_run.STATUS_LANDED, halted_run.STATUS_CLOSED):
        return
    sizing_rel = halted_run.bound_sizing_rel(root, run_id)
    detail = (reason or "").strip() or (_DEFAULT_DETAIL if sizing_rel else _UNBOUND_DETAIL)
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


def _release(
    root: Path, run_id: str, sizing_rel: Optional[str], *, already_cancelled: bool, others: Optional[list] = None
) -> dict:
    """Stop the live fire(s) of `run_id` and of each lineage run in `others`, then drop those runs from the index.
    The marker is already written, so a fire that outlives the stop halts itself at its next agent
    (`headless.execute`). A surviving verified fire PID keeps the runs indexed and replies `released=false`
    with `fire_still_running`; `lineage_cancelled` names `others` when non-empty."""
    from coordinator_core.ops.dispatch_emit import fire_stop

    runs = [run_id, *(others or [])]
    stopped: set = set()
    survivors: set = set()
    for rid in runs:
        fires = fire_stop.stop_run_fires(root, rid)
        stopped.update(fires["stopped"])
        survivors.update(fires["survivors"])
    reply = {
        "ok": True, "run_id": run_id, "halted": CANCELLED, "sizing": sizing_rel,
        "already_cancelled": already_cancelled, "stopped": bool(stopped),
        "stopped_pids": sorted(stopped),
    }
    if others:
        reply["lineage_cancelled"] = list(others)
    if not stopped:
        for rid in runs:
            identity = _task_identity(root, rid)
            if identity:
                reply.update(identity)
                break
    if survivors:
        reply.update(released=False, fire_still_running=sorted(survivors))
        return reply
    for rid in runs:
        live_run_index.remove(root, rid)
    reply["released"] = all(live_run_index.run_holds_no_claim(root, rid) for rid in runs)
    return reply
