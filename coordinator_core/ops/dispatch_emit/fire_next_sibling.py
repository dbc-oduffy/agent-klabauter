"""
coordinator_core.ops.dispatch_emit.fire_next_sibling -- ``dispatch.fire_next_sibling``, the
continuation op after an XL-exit split: fire the next unfired sibling of a split bundle.

Purpose: after an xl_exit split, an EM with no Workflow tool had no callable continuation -- the
parent sizing refuses at the split halt and the recorded next call is Workflow syntax. This op
recomputes the same ``run_close.release_view`` ``dispatch.sibling_status`` serves, picks the
first unfired sibling in fanout order whose fire call is released, and fires it in-process
through the same submit and fire legs ``engine_ask.submit`` composes.

Params: ``{parent_id}`` or ``{run_id}`` (a sibling's id; its parent is resolved as
``dispatch.sibling_status`` resolves it). The caller's EM identity (``session_id``, ``caller``,
``backend``, absolute ``cwd``) resolves from params, else the authenticated caller env, and an
unresolved identity is refused naming every missing field, never guessed. Optional
``executor`` (headless by default) and ``notify_to`` (default the submitting session).

Reply: ``{exit_code, applied, parent_id, siblings, blocked, superseded?}`` plus, when a sibling
fired, ``{run_id, fire_id, sizing}``; with ``applied: false`` and ``reason`` when nothing is
releasable, naming every sibling's status. ``run_id`` is the SiblingRun's fanout-minted id: the
slice sizing pins it through its ``ask_parent`` marker.

Negative-spec:
  - Fires exactly one sibling per call; the EM re-calls for the next. No lock is added: a
    concurrent second call that picks the same sibling lands on the submit door's existing-run
    refusal.
  - A submit refusal is the submit door's own refusal, returned verbatim, never retried here.
  - A fire receipt with no ``fire_id`` is a fire_error, never a guessed handle.
  - Writes no file of its own: the view is read-only (``release_view`` default), and every write
    happens inside the submit and fire doors.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Optional

from coordinator_core.ipc import register_op
from coordinator_core.ops._path_guard import safe_id
from coordinator_core.ops.dispatch_emit import ask_fanout_contract as contract
from coordinator_core.ops.dispatch_emit import run_close
from coordinator_core.ops.dispatch_emit.sibling_status import _parent_of_run
from coordinator_core.warp_fire import fire_command

FIRE_NEXT_SIBLING_OP = "dispatch.fire_next_sibling"

#: The submit door leg: ``(**kwargs) -> reply``; overridable so tests exercise the registered op.
SubmitFn = Callable[..., dict]
#: The fire leg: ``(fire_params, cwd) -> receipt``; same override seam.
FireFn = Callable[[dict, Path], dict]


def _err(msg: str) -> dict:
    return {"exit_code": 1, "applied": False, "error": msg}


def _submit_leg(**kwargs: Any) -> dict:
    from coordinator_core.hooks._engine_ask_gates import submit_ask

    return submit_ask(**kwargs)


def _fire_leg(fire_params: dict, cwd: Path) -> dict:
    from coordinator_core.ops.workflow_fire.op import _workflow_fire

    return _workflow_fire(fire_params, cwd)


def _identity(params: dict, root: Path) -> dict:
    """``session_id``/``caller``/``cwd`` from params, else the authenticated caller env."""
    from coordinator_core.ops.engine_ask_submit import _with_bound_identity

    return _with_bound_identity(
        {k: params[k] for k in ("session_id", "caller", "cwd") if params.get(k) is not None},
        root,
    )


def fire_next_sibling(
    params: dict, root: Path, *, submit: Optional[SubmitFn] = None, fire: Optional[FireFn] = None
) -> dict:
    """Fire the next unfired released sibling of ``parent_id``'s (or ``run_id``'s) split bundle."""
    parent_id = params.get("parent_id")
    run_id = params.get("run_id")
    if bool(parent_id) == bool(run_id):
        return _err("dispatch.fire_next_sibling: pass exactly one of parent_id or run_id")
    for label, value in (("parent_id", parent_id), ("run_id", run_id)):
        if value is not None and (not isinstance(value, str) or not safe_id(value)):
            return _err(f"dispatch.fire_next_sibling: {label} {value!r} is not a single safe path segment")
    base = Path(root)
    if run_id:
        parent_id = _parent_of_run(base, run_id)
        if parent_id is None or not safe_id(parent_id):
            return _err(f"dispatch.fire_next_sibling: no parent record found for run {run_id}")
    data = run_close._read_json(base / contract.parent_record_rel(parent_id))
    if data is None:
        return _err(f"dispatch.fire_next_sibling: no parent record for {parent_id}")
    try:
        parent = contract.ParentRecord.from_json(data)
    except (ValueError, KeyError, TypeError):
        return _err(f"dispatch.fire_next_sibling: unreadable parent record for {parent_id}")
    statuses, view = run_close.release_view(base, parent)
    siblings = [
        {"run_id": r.run_id, "label": r.label, "status": statuses[r.run_id]} for r in parent.runs
    ]

    def idle(reason: str, **extra: Any) -> dict:
        reply: dict[str, Any] = {
            "exit_code": 0,
            "applied": False,
            "parent_id": parent.parent_id,
            "reason": reason,
            "siblings": siblings,
            "blocked": view["blocked"],
        }
        reply.update(extra)
        if "superseded" in view:
            reply["superseded"] = view["superseded"]
        return reply

    target = None
    for run in parent.runs:
        if (
            statuses[run.run_id] in (contract.STATUS_READY, contract.STATUS_AFTER)
            and run.slice_sizing
            and fire_command(run.slice_sizing) in view["released"]
        ):
            target = run
            break
    if target is None:
        return idle("no released sibling to fire")

    from coordinator_core.ops.engine_ask_submit import _caller_family, _present
    from coordinator_core.ops.workflow_fire.backends import BACKENDS

    ident = _identity(params, base)
    session, who = ident.get("session_id"), ident.get("caller")
    backend = params["backend"] if "backend" in params else _caller_family(who)
    executor = params.get("executor", "headless")
    missing = [name for name, value in (("session_id", session), ("caller", who)) if not _present(value)]
    if backend is None:
        missing.append("backend")
    if missing:
        return _err(
            "dispatch.fire_next_sibling: caller identity unresolved: missing "
            f"{', '.join(missing)}. Pass them, or run from an EM session the engine can authenticate."
        )
    if executor not in ("headless", "claude") or backend not in BACKENDS:
        return _err(
            "dispatch.fire_next_sibling: executor must be headless or claude; "
            f"backend must be one of {', '.join(sorted(BACKENDS))}."
        )
    cwd = ident.get("cwd") if _present(ident.get("cwd")) else str(base)
    notify_to = params.get("notify_to") or session

    submit = submit or _submit_leg
    fire = fire or _fire_leg
    reply = submit(
        sizing=target.slice_sizing,
        session_id=session,
        caller=who,
        cwd=cwd,
        repo=str(base),
        require_em=True,
        queue_fire={
            "backend": backend, "executor": executor, "notify_to": notify_to,
            "caller_session_id": session, "private_engine": None, "start": True,
        },
    )
    if isinstance(reply, dict) and reply.get("queued"):
        return idle(
            "submission queued behind blockers",
            queued=True,
            spool_id=reply.get("spool_id"),
            blockers=list(reply.get("blockers") or []),
        )
    if not isinstance(reply, dict) or (
        "refused" not in reply and not (reply.get("script_path") and reply.get("sha256"))
    ):
        return _err(
            "dispatch.fire_next_sibling: submit returned no emitted script and hash. "
            "Check existing run records before resubmitting."
        )
    if "refused" in reply:
        return _err(
            f"dispatch.fire_next_sibling: submit refused ({reply.get('refused')}): {reply.get('reason')}"
        )
    fire_params: dict[str, Any] = {
        "script_path": reply["script_path"],
        "expected": reply["sha256"],
        "notify_to": notify_to,
        "executor": executor,
        "backend": backend,
        "caller_session_id": session,
    }
    if reply.get("fire_args"):
        fire_params["args"] = reply["fire_args"]
    if reply.get("run_id"):
        fire_params["run_id"] = reply["run_id"]
    minted_run = reply.get("run_id") if isinstance(reply.get("run_id"), str) and reply["run_id"].strip() else target.run_id
    try:
        fired = fire(fire_params, Path(cwd))
    except Exception as exc:  # the submit stands; the caller fires by hand with the handle
        return _err(
            f"dispatch.fire_next_sibling: fire raised {type(exc).__name__}: {exc}. "
            f"Run {minted_run} is minted at {reply['script_path']}."
        )
    if isinstance(fired, dict) and fired.get("refused"):
        return _err(
            f"dispatch.fire_next_sibling: fire refused ({fired['refused']}): {fired.get('reason', '')}"
        )
    if not isinstance(fired, dict) or not isinstance(fired.get("fire_id"), str) or not fired["fire_id"].strip():
        return _err(
            "dispatch.fire_next_sibling: fire returned no fire_id; reconcile the minted run before retrying."
        )
    return {
        "exit_code": 0,
        "applied": True,
        "parent_id": parent.parent_id,
        "run_id": minted_run,
        "fire_id": fired["fire_id"],
        "sizing": target.slice_sizing,
        "siblings": siblings,
    }


@register_op(FIRE_NEXT_SIBLING_OP)
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "dispatch.fire_next_sibling" handler: `fire_next_sibling` over the repo root."""
    if repo_root is None:
        return _err("dispatch.fire_next_sibling: repo_root is required")
    return fire_next_sibling(params, repo_root)
