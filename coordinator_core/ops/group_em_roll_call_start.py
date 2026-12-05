"""
coordinator_core.ops.group_em_roll_call_start -- JSON-RPC "groupem.roll_call_start".

Purpose: the single operator action of a PM-invoked roll call. One call opens the roll call and
launches the detached fan-out (`groupem.roll_call`); later calls on the returned `roll_call_id`
advance the durable run in `coordinator_core.group_em.roll_call_run` (collect, assemble, one rewrite
brief, package). `groupem.roll_call` and `groupem.roll_call_document` stay registered as internal
and recovery ops. Self-registration: importing this module registers the op as a side-effect.

Negative-spec:
    - Never sends: `roll_call_deliver` is the only sender and a resume never re-launches it.
    - Never spawns the rewrite worker and never waits: each call returns the stage it reached.
    - A non-holder caller, or a new run without `pm_invocation`, writes nothing.
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from coordinator_core.group_em import gem_home, roll_call, roll_call_run
from coordinator_core.ipc import CallerFacingValidationError, register_op
from coordinator_core.ops import group_em_roll_call


def _optional_str(op: str, p: dict, key: str) -> Optional[str]:
    value = p.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise CallerFacingValidationError(f"{op}: {key} must be a non-empty string")
    return value


@register_op("groupem.roll_call_start")
def _groupem_roll_call_start(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "groupem.roll_call_start" handler.

    Params: pm_invocation (str; the PM turn ref, required to start a run), caller_session_id (str;
    must be the live Group EM holder's session, defaulting to the current session), roll_call_id
    (str; resumes that run), exec_text (str; the rewrite text, accepted once the brief was
    returned), note, deadline_minutes, scout_deadline_minutes, dry_run and repo_root (as
    `groupem.roll_call`, used when starting).

    Starting (no `roll_call_id`) opens one roll call per `pm_invocation` (the id derives from it, so
    a repeat resumes and never re-sends) and returns `{ok, roll_call_id, stage: "collecting",
    delivery, local, far, excluded, record_path, deadlines}`. Resuming returns the stage reached:
    `collecting` with `waiting` and per-phase `coverage` until every addressee replied in both
    phases or both deadlines passed; then `rewrite_pending` with one `rewrite: {agent_type,
    brief_path, brief_text, output_path}` naming each missing or late EM per phase, which the Group
    EM fires natively and passes back as `exec_text`; then `done` with `package_path` (index.html),
    `exec_path` and `source: {record, receipts}`. A second resume on `done` returns the same package.

    Refusals (typed, nothing written): `unknown_roll_call` (any caller), `not_group_em`,
    `not_pm_invoked`, `not_a_started_roll_call`, `rewrite_not_ready`, `empty_exec_text`.
    """
    p = params if isinstance(params, dict) else {}
    op = "groupem.roll_call_start"
    pm_invocation = _optional_str(op, p, "pm_invocation")
    supplied = _optional_str(op, p, "roll_call_id")
    exec_text = p.get("exec_text")
    if exec_text is not None and not isinstance(exec_text, str):
        raise CallerFacingValidationError(f"{op}: exec_text must be a string")
    if supplied is not None:
        try:
            roll_call.record_path(supplied)
        except ValueError as exc:
            raise CallerFacingValidationError(f"{op}: {exc}") from exc
        if roll_call.load_record(supplied) is None:
            return {"ok": False, "reason": "unknown_roll_call"}
    caller = _optional_str(op, p, "caller_session_id")
    if caller is None:
        from coordinator_core.ops.session_context import resolve_current_session_id

        caller = resolve_current_session_id() or None
    holder = gem_home.gem_holder()
    if not (caller and isinstance(holder, dict) and holder.get("session_id") == caller):
        return {"ok": False, "reason": "not_group_em"}
    if supplied is not None:
        return roll_call_run.advance(supplied, exec_text)
    if pm_invocation is None:
        return {"ok": False, "reason": "not_pm_invoked"}
    rc_id = roll_call_run.invocation_roll_call_id(pm_invocation)
    if roll_call.load_record(rc_id) is not None:
        roll_call_run.mark_started(rc_id, pm_invocation, caller)
        return roll_call_run.advance(rc_id, exec_text)
    opened = group_em_roll_call._groupem_roll_call(
        {
            **{k: p[k] for k in ("note", "deadline_minutes", "scout_deadline_minutes", "dry_run", "repo_root") if k in p},
            "caller_session_id": caller,
            "roll_call_id": rc_id,
        },
        repo_root,
    )
    if opened.get("ok") is False:
        return opened
    run = roll_call_run.mark_started(rc_id, pm_invocation, caller)
    record = roll_call.load_record(rc_id) or {}
    return {
        "ok": True,
        "roll_call_id": rc_id,
        "stage": (run or {}).get("stage", "collecting"),
        "pm_invocation": pm_invocation,
        "delivery": opened.get("delivery"),
        "local": opened.get("local", []),
        "far": opened.get("far", []),
        "excluded": opened.get("excluded", []),
        "record_path": opened.get("record_path"),
        "deadlines": record.get("deadlines"),
    }
