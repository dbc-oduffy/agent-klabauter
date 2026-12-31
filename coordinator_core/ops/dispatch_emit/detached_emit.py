"""Detached owner of a post-mint emit that outran the submit hook's budget.

The hook's emit thread dies with the hook process, so a minted run whose emit is still running at the
answer is handed here: `main` takes `<root> <run_id> <hook_pid> <params_file>`, waits for the hook pid to
exit, claims the run's emit liveness record under its own pid and re-runs `dispatch.emit` with the
spilled params. `ops.ceremony.detached_spawn` runs a script by absolute path, hence the `__main__`.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Optional

#: Longest the child waits for the hook pid to exit before it records a failure.
HOOK_EXIT_WAIT_CAP_S = 60.0
POLL_S = 0.05
#: Longest a second emitter waits for a live holder of the run's emit record to write the script.
LIVE_HOLDER_WAIT_CAP_S = HOOK_EXIT_WAIT_CAP_S
#: Suffix naming the params file of a hand-off.
HAND_OFF_SUFFIX = ".handoff.json"
#: Set for a child handed off by a test: it writes the script and starts no run.
NO_START_ENV = "COORDINATOR_EMIT_CHILD_NO_START"
WORKFLOW_SESSION_ENV = "COORDINATOR_EMIT_WORKFLOW_SESSION"


def child_env_extra() -> Optional[dict]:
    """The child-only variables of a hand-off made by a test-marked process; None outside tests.

    trap: `spawn_detached` scrubs the test markers, and a test's session is on no roster, so an unmarked child
    takes the headless route and launches a paid run."""
    from coordinator_core.warm.client import process_is_test_marked

    return {NO_START_ENV: "1"} if process_is_test_marked() else None


def _script_exists(root: Path, run_id: str) -> bool:
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT
    from coordinator_core.ops.dispatch_emit.nested_run_contract import RUN_SCRIPT_SUFFIX

    return (root / RUN_DIR_ROOT / f"{run_id}{RUN_SCRIPT_SUFFIX}").is_file()


STDERR_FILE = "emit-stderr.log"
FAILURES_FILE = "emit-failures.jsonl"
STDERR_TAIL_CHARS = 600


def _run_dir(root: Path, run_id: str) -> Path:
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    return record_dir(root, run_id)


def capture_stderr(root: Path, run_id: str) -> None:
    """Point this process's fd 2 and `sys.stderr` at `emit-stderr.log` in the run dir, so an emit's traceback survives its death. Never raises."""
    try:
        path = _run_dir(root, run_id) / STDERR_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        sink = open(path, "a", encoding="utf-8", buffering=1)
        os.dup2(sink.fileno(), 2)
        sys.stderr = sink
    except OSError:
        return


def _stderr_tail(root: Path, run_id: str) -> str:
    try:
        text = (_run_dir(root, run_id) / STDERR_FILE).read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""
    return text[-STDERR_TAIL_CHARS:]


def _repeated(root: Path, run_id: str, reason: str) -> bool:
    """True when `reason` was already recorded as a failure of this run's emit (an identical failure is deterministic); appends it."""
    path = _run_dir(root, run_id) / FAILURES_FILE
    seen = False
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            if json.loads(line).get("reason") == reason:
                seen = True
    except (OSError, ValueError):
        pass
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"reason": reason, "at": round(time.time(), 2)}) + "\n")
    except OSError:
        pass
    return seen


def _read_params(params_file: Path) -> tuple[Optional[dict], str]:
    """(params, "") or (None, why the spill cannot be used)."""
    try:
        params = json.loads(Path(params_file).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return None, f"the spilled emit params are unreadable: {exc}"
    if not isinstance(params, dict):
        return None, "the spilled emit params are not an object"
    return params, ""


def _minted_run_call(run_id: str, action: str) -> str:
    return f'coordinator-invoke dispatch.minted_run \'{{"run_id":"{run_id}","action":"{action}"}}\''


def _resume_call(root: Path, run_id: str, params_file: Optional[Path]) -> str:
    """The call that emits the script of `run_id` again, chosen by what is on record.

    `recompose` refuses a run that was staged (a refire) and one with no recorded params, so each gets its own call."""
    from coordinator_core.ops.dispatch_emit import minted_run

    never_staged = minted_run._never_staged(_run_dir(root, run_id))
    params, _why = _read_params(params_file) if params_file is not None else (None, "")
    if params is not None and params_file is not None:
        if never_staged:
            return _minted_run_call(run_id, "recompose")
        return f'coordinator-invoke dispatch.emit --params-file "{Path(params_file).resolve().as_posix()}"'
    sizing = minted_run._run_sizing(root, run_id)
    if sizing:
        args = {"ask": True, "sizing_path": sizing, "preminted_run_id": run_id, "target_root": root.as_posix()}
        return f"coordinator-invoke dispatch.emit '{json.dumps(args, separators=(',', ':'))}'"
    if never_staged and minted_run._recorded_emit_params(root, run_id) is not None:
        return _minted_run_call(run_id, "recompose")
    return "no recorded params, sizing or ask name this run, so it cannot be resumed: submit the ask again (new run id)"


def _submitting_session(root: Path, run_id: str, session_id: Optional[str]) -> Optional[str]:
    """`session_id`, else the run token's session; None when neither records one. Never raises."""
    if session_id:
        return session_id
    from coordinator_core.ops.dispatch_emit import run_token

    try:
        record = run_token._read_rec(root, run_id)
        return record.get("session_id") if record else None
    except Exception:  # noqa: BLE001 - an unreadable token names no session
        return None


def writing_notice(root: Path, run_id: str, owner: str) -> None:
    """Leave the Workflow owner its command before Stop can outrun the writer."""
    try:
        from coordinator_core.agent_pipe import notice_ledger, roster
        from coordinator_core.ask_spool import drain
        from coordinator_core.ops.workflow_fire import native_route

        with roster.workflow_recipient(owner):
            route, target = drain._spool_route({"session_id": owner})
            if route.kind != native_route.NATIVE or not target or (roster.resolve(target) or {}).get("id") != owner:
                return
            text = (
                f"Run {run_id} is being written. Start it with {native_route.minted_start_command(run_id)}. "
                "On emit_pending wait retry_after seconds and repeat the same command."
            )
            sent = notice_ledger.deliver_workflow(f"{run_id}.writing", native_route.FROM_IDENTITY, target, text)
            if sent.status not in drain._HANDOFF_DELIVERED:
                raise RuntimeError(sent.status)
    except Exception as exc:  # noqa: BLE001 - a confirmed handoff must stay confirmed
        from coordinator_core.ops.dispatch_emit import emit_failure

        emit_failure.log_housekeeping(root, __file__, f"early notice of {run_id} failed: {type(exc).__name__}")


def _notify_failure(
    root: Path, run_id: str, cause: str, session_id: Optional[str] = None,
    *, params_file: Optional[Path] = None, call: Optional[str] = None,
    workflow_session: Optional[str] = None,
) -> None:
    """Send the submitting session one notice naming the run, the cause and the resume call. Never raises.

    The session is `session_id`, else the run token's. `params_file` names the attempt, so a later attempt
    failing the same way is told again. An undelivered notice is a housekeeping line."""
    from coordinator_core.ops.dispatch_emit import emit_failure

    try:
        session_id = _submitting_session(root, run_id, session_id) or workflow_session
        if not session_id:
            raise RuntimeError("no submitting session is recorded")
        from contextlib import nullcontext

        from coordinator_core.agent_pipe import notice_ledger, roster

        text = (
            f"the emit of run {run_id} failed: {cause[:STDERR_TAIL_CHARS]}. "
            f"Resume it once the cause is gone: {call or _resume_call(root, run_id, params_file)}"
        )
        attempt = f".{Path(params_file).name}" if params_file is not None else ""
        with roster.workflow_recipient(session_id) if session_id == workflow_session else nullcontext():
            delivery = notice_ledger.deliver(f"{run_id}.emit-failed{attempt}", "workflow.fire", session_id, text)
        if delivery.status not in ("delivered", "already-delivered", "handed-off", "queued"):
            raise RuntimeError(f"{delivery.status}: {delivery.reason}")
    except Exception as exc:  # noqa: BLE001 - the halt marker stays, so the failure stays readable
        emit_failure.log_housekeeping(root, __file__, f"emit-failure notice of {run_id} undelivered: {type(exc).__name__}: {exc}")


def _fail(
    root: Path, run_id: str, reason: str, *, deterministic: bool = False, session_id: Optional[str] = None,
    params_file: Optional[Path] = None, workflow_session: Optional[str] = None,
) -> int:
    """Record a refusal `dispatch.minted_run start` replies as `emit-failed` and a `housekeeping-failures.log` line; returns 1.

    The refusal quotes the tail of the run's `emit-stderr.log`. An identical `reason` seen before for this run (or a `deterministic` one, an exception or `_OverCap`) is typed `emit defect` and names the exception, with no re-submit remedy: a re-submit repeats it."""
    from coordinator_core.ops.dispatch_emit import emit_failure, minted_run

    again = _repeated(root, run_id, reason)
    tail = _stderr_tail(root, run_id)
    quoted = f"; stderr: {tail!r}" if tail else ""
    if again or deterministic:
        refusal = (
            f"emit defect: the detached emit of {run_id} failed{' again' if again else ''} with {reason}{quoted}; "
            f"re-submitting repeats it: fix that cause, then dispatch.minted_run start {run_id}"
        )
    else:
        refusal = f"the detached emit of {run_id} failed: {reason}{quoted}; recovery: {minted_run.dead_emit_recovery(run_id)}"
    try:
        emit_failure.record(
            root, run_id, sizing_rel=minted_run._run_sizing(root, run_id), session_id=None, refusal=refusal,
            origin=emit_failure.ORIGIN_DETACHED_EMIT,
        )
    except (OSError, ValueError):
        pass
    emit_failure.log_housekeeping(root, __file__, refusal)
    _notify_failure(root, run_id, reason, session_id, params_file=params_file, workflow_session=workflow_session)
    return 1


def _run_live(root: Path, run_id: str) -> bool:
    from coordinator_core.ops.dispatch_emit import halted_run, minted_run

    return halted_run.fire_live(root, run_id) or minted_run.live_resume_holder(root, run_id) is not None


def _split_part(run_id: str, reply: Any) -> Optional[dict]:
    """A start reply for the written first part of a split chain (`<run_id>-<label>.workflow.mjs`), else None."""
    from coordinator_core.ops.dispatch_emit.nested_run_contract import RUN_SCRIPT_SUFFIX

    if not isinstance(reply, dict) or not isinstance(reply.get("path"), str):
        return None
    path = Path(reply["path"])
    if not (path.name.startswith(f"{run_id}-") and path.name.endswith(RUN_SCRIPT_SUFFIX) and path.is_file()):
        return None
    return {"ok": True, "script_path": str(path), "fire_args": reply.get("fire_args") or {}}


def start_minted(
    root: Path, run_id: str, session_id: Optional[str], fire=None, *, refired: bool = False,
    params_file: Optional[Path] = None, part: Optional[dict] = None,
) -> bool:
    """Start the run whose script this child just wrote, through the drain's fire path (`ask_spool.drain._default_fire`); True when a fire was issued.

    A hook-minted run has no spool `.minted` entry, so no drain fires it and the sweep halts it `minted_without_dispatch`.
    The fire routes as the drain's spec-less entry does: a native Claude session gets the one `Workflow(...)` handoff
    notice (an in-session run cannot be started from outside the session), any other route a headless fire. A run
    already past `minted` (started by hand meanwhile) is left alone, unless it is `refired` (this child rewrote
    its script) and not live. Never raises; a failure is a housekeeping line and a notice."""
    from coordinator_core.ops.dispatch_emit import emit_failure, minted_run

    reply = None
    try:
        if not minted_run.is_minted_only(_run_dir(root, run_id)):
            live = _run_live(root, run_id)
            if not live and not refired:
                emit_failure.log_housekeeping(
                    root, __file__, f"the detached emit of {run_id} wrote the script but left the run alone: it is past minted and not live"
                )
            if live or not refired:
                return False
        if not refired:
            from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage

            stage = read_run_stage(root, run_id) or {}
            if stage.get("driver_session_ids") or stage.get("fire_id"):
                return False
        reply = part or minted_run.start_args(root, run_id, wait=False, mint=False)
        if not (isinstance(reply, dict) and reply.get("ok") and reply.get("script_path")):
            raise RuntimeError(f"start_args refused: {reply.get('refusal') if isinstance(reply, dict) else reply}")
        if fire is None and os.environ.get(NO_START_ENV):
            emit_failure.log_housekeeping(root, __file__, f"the detached emit of {run_id} wrote the script; a test's child starts no run")
            return False
        if fire is None:
            from coordinator_core.ask_spool.drain import _default_fire as fire
        header = {"session_id": session_id, "script_path": reply["script_path"], "fire_args": reply.get("fire_args") or {}}
        fire(root, run_id, script=root / reply["script_path"], spool_header=header)
        return True
    except Exception as exc:  # noqa: BLE001 - the emit succeeded; the sweep and `dispatch.minted_run` remain the fallback
        emit_failure.log_housekeeping(root, __file__, f"the detached emit of {run_id} wrote the script but could not start it: {type(exc).__name__}: {exc}")
        call = _minted_run_call(run_id, "start")
        if refired and isinstance(reply, dict) and reply.get("script_path"):
            # trap: `start` refuses a run past `minted`; the native call starts the written script.
            from coordinator_core.ops.workflow_fire import native_route

            call = native_route.native_call(str(root / reply["script_path"]), reply.get("fire_args") or {}, run_id)
        _notify_failure(
            root, run_id, f"the script is written but its start failed: {type(exc).__name__}: {exc}", session_id,
            params_file=params_file, call=call,
        )
        return False


PRIORITY_EVENT = "emit-priority-lower-failed"


def record_priority_failure(root: Path, run_id: str, hook_pid: int, started_at: float) -> Optional[dict]:
    """Log `emit-priority-lower-failed` (errno, emit pid, child pid, mint run_id, seconds since mint) when this child is not at the prime-tenant priority; the event, else None. Never raises."""
    try:
        from coordinator_core import tenant_priority

        failure = tenant_priority.lowering_failure()
        if failure is None:
            return None
        from coordinator_core.ops.dispatch_emit import emit_failure, run_token

        minted = run_token.minted_at(root, run_id)
        event = {
            "event": PRIORITY_EVENT, "errno": failure.get("errno"), "strerror": failure.get("strerror"),
            "emit_pid": hook_pid, "child_pid": os.getpid(), "run_id": run_id,
            "elapsed_s": round(time.time() - (minted if isinstance(minted, (int, float)) else started_at), 3),
        }
        emit_failure.log_housekeeping(root, __file__, f"{PRIORITY_EVENT} {json.dumps(event, sort_keys=True)}")
        return event
    except Exception:  # noqa: BLE001 - measuring the lowering never fails the emit
        return None


#: Creation-time tolerance when comparing a holder's recorded birth to its live birth (`minted_run._holder_live`).
BIRTH_TOLERANCE_S = 2.0


def hook_holder_identity() -> tuple[Optional[int], Optional[float]]:
    """(pid, creation time) of the process whose exit releases this emit, else (None, None).

    Outside a warm-served request (and not a multiprocessing child) it is this process. Inside one it is the
    caller pid an isolated dispatch carried, when alive; never a pool worker pid, never an inherited `CLAUDE_PID`."""
    import multiprocessing

    from coordinator_core.group_em.session_registry import pid_alive
    from coordinator_core.ops.dispatch_emit.minted_run import process_birth
    from coordinator_core.session.core import in_warm_served_request

    if in_warm_served_request():
        from coordinator_core.warm.entry_seam import isolated_caller_pid

        pid = isolated_caller_pid()
        if pid is None or not pid_alive(pid):
            return None, None
    elif multiprocessing.parent_process() is not None:
        return None, None
    else:
        pid = os.getpid()
    return pid, process_birth(pid)


def _script_written(root: Path, run_id: str, since: Optional[float]) -> bool:
    """True when the run script exists and, given `since`, was written at or after it (not a halted attempt's leftover)."""
    if since is None:
        return _script_exists(root, run_id)
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT
    from coordinator_core.ops.dispatch_emit.nested_run_contract import RUN_SCRIPT_SUFFIX

    try:
        return (root / RUN_DIR_ROOT / f"{run_id}{RUN_SCRIPT_SUFFIX}").stat().st_mtime >= since
    except OSError:
        return False


def _earlier_attempt_since(root: Path, run_id: str, params_file: Path) -> Optional[float]:
    """The hand-off time (the spill's mtime) when the run holds an earlier attempt (a halt marker or a staged
    record), whose script must not count as this emit's; else None."""
    from coordinator_core.ops.dispatch_emit import halted_run, minted_run

    run_dir = _run_dir(root, run_id)
    if not (run_dir / halted_run.HALTED_FILE).exists() and minted_run._never_staged(run_dir):
        return None
    try:
        return Path(params_file).stat().st_mtime
    except OSError:
        return time.time()


def _other_writer_finished(root: Path, run_id: str, session: Optional[str], owner: Optional[str], refired: bool) -> int:
    """The inline writer owes the file only. A proved Workflow handoff still owes the ready line."""
    if refired or not session or owner != session:
        return 0
    from coordinator_core.agent_pipe import roster
    from coordinator_core.ask_spool import drain
    from coordinator_core.ops.dispatch_emit import ask_contract, emit_failure, handoff_start, run_hold
    from coordinator_core.ops.workflow_fire import native_route

    try:
        stage = ask_contract.read_run_stage(root, run_id) or {}
        if ((stage.get("submitter_session_id") or stage.get("session_id")) != session
                or handoff_start.driver(stage) or handoff_start.busy(handoff_start.recovery(_run_dir(root, run_id)))
                or run_hold.blocks_launch(root, run_id) or not handoff_start._unlaunched(root, run_id, stage, session)):
            return 0
        with roster.workflow_recipient(session):
            route, target = drain._spool_route({"session_id": session})
            if route.kind == native_route.NATIVE and target and (roster.resolve(target) or {}).get("id") == session:
                drain._native_handoff(root, {}, run_id, target)
    except Exception as exc:
        emit_failure.log_housekeeping(root, __file__, f"Ready notice of {run_id} failed: {type(exc).__name__}")
    return 0


def _wait_for_hook_exit(
    root: Path, run_id: str, hook_pid: int, cap_s: float, poll_s: float, hook_birth: Optional[float] = None,
    since: Optional[float] = None,
) -> str:
    """`exited` once the hook pid is gone or no longer the process born at `hook_birth`, `done` when the run script (written since `since`) appears first, `timeout` at the cap."""
    from coordinator_core.group_em.session_registry import pid_alive
    from coordinator_core.ops.dispatch_emit.minted_run import process_birth

    deadline = time.monotonic() + cap_s
    while True:
        if _script_written(root, run_id, since):
            return "done"
        if not hook_pid or not pid_alive(hook_pid):
            return "exited"
        if isinstance(hook_birth, (int, float)):
            live = process_birth(hook_pid)
            if live is not None and abs(live - hook_birth) > BIRTH_TOLERANCE_S:
                return "exited"
        if time.monotonic() >= deadline:
            return "timeout"
        time.sleep(poll_s)


def _await_live_holder(
    root: Path, run_id: str, cap_s: float, poll_s: float, since: Optional[float] = None
) -> str:
    """`done` once the run script (written since `since`) exists,`gone` when the record's holder is no longer live, `capped` at `cap_s` with the holder still live."""
    from coordinator_core.ops.dispatch_emit import minted_run

    path = minted_run._emit_record_path(root, run_id)
    deadline = time.monotonic() + cap_s
    while True:
        if _script_written(root, run_id, since):
            return "done"
        if path is None or not minted_run._holder_live(minted_run._read_emit_record(path)):
            return "gone"
        if time.monotonic() >= deadline:
            return "capped"
        time.sleep(poll_s)


def run(
    root: Path,
    run_id: str,
    hook_pid: int,
    params_file: Path,
    *,
    hook_birth: Optional[float] = None,
    workflow_session: Optional[str] = None,
    emit=None,
    wait_cap_s: float = HOOK_EXIT_WAIT_CAP_S,
    poll_s: float = POLL_S,
    live_holder_cap_s: Optional[float] = None,
    fire=None,
) -> int:
    """Re-run the emit of `run_id` under this pid's liveness record; 0 when the script stands afterwards, else 1 with the failure recorded.

    `emit(params, root)` defaults to the hook's own emit. A record another live holder keeps is a wait, never a halt:
    0 once the script exists, a re-claim and emit if the holder dies first, and at `live_holder_cap_s`
    (default `LIVE_HOLDER_WAIT_CAP_S`) a housekeeping flag line and 1 with no halt marker, the holder owning the outcome."""
    from coordinator_core.ops.dispatch_emit import emit_failure, minted_run

    record_priority_failure(root, run_id, hook_pid, time.time())
    # invariant: read before the rewrite below moves the spill's mtime.
    since = _earlier_attempt_since(root, run_id, params_file)
    refired = since is not None
    params, unusable = _read_params(params_file)
    session = None
    if params is not None:
        kind = params.pop("emit_kind", None)
        minted_run.set_emit_kind(minted_run.EMIT_KIND_REFIRE if refired else kind)
        params = {**params, "preminted_run_id": run_id}
        session = params.get("session_id") if isinstance(params.get("session_id"), str) else None
        # trap: a kept spill is what the resume call reads, and dispatch.emit refuses `emit_kind`.
        try:
            Path(params_file).write_text(json.dumps(params, ensure_ascii=True), encoding="utf-8", newline="\n")
        except OSError:
            pass
    told: "dict[str, Any]" = {"session_id": session, "params_file": params_file, "workflow_session": workflow_session}
    waited = _wait_for_hook_exit(root, run_id, hook_pid, wait_cap_s, poll_s, hook_birth, since)
    if waited == "done":
        return _other_writer_finished(root, run_id, session, workflow_session, refired)
    if waited == "timeout":
        return _fail(root, run_id, f"the submitting hook (pid {hook_pid}) still held the emit after {wait_cap_s:.0f}s", **told)
    if params is None:
        return _fail(root, run_id, unusable, **told)
    if emit is None:
        from coordinator_core.hooks.submit_engine_ask import _default_emit as emit
    cap_s = LIVE_HOLDER_WAIT_CAP_S if live_holder_cap_s is None else live_holder_cap_s
    for _attempt in range(2):
        with minted_run.emit_scope(root, run_id):
            path = minted_run._emit_record_path(root, run_id)
            record: Optional[dict] = minted_run._read_emit_record(path) if path is not None else None
            if record is None:
                return _fail(root, run_id, "the emit record of this run could not be claimed", **told)
            if record.get("pid") == os.getpid():
                from coordinator_core.session.core import session_identity_override

                sid = params.get("session_id")
                try:
                    with session_identity_override(sid if isinstance(sid, str) else None):
                        reply = emit(params, root)
                except Exception as exc:  # noqa: BLE001 - the emit's own refusal types vary; the record names it
                    import traceback

                    traceback.print_exc()
                    return _fail(root, run_id, f"{type(exc).__name__}: {exc}", deterministic=True, **told)
                break
        held = _await_live_holder(root, run_id, cap_s, poll_s, since)
        if held == "done":
            return _other_writer_finished(root, run_id, session, workflow_session, refired)
        if held == "capped":
            addressee = _submitting_session(root, run_id, session)
            unheard = "" if addressee else "; no session to notify"
            emit_failure.log_housekeeping(
                root, __file__,
                f"the live holder of the emit record of {run_id} wrote no run script within {cap_s:.0f}s; the holder owns the outcome{unheard}",
            )
            if addressee:
                _notify_failure(root, run_id, f"another emitter still holds it and wrote no script within {cap_s:.0f}s", **told)
            return 1
    else:
        emit_failure.log_housekeeping(root, __file__, f"the emit record of {run_id} changed holders twice without a run script")
        _notify_failure(root, run_id, "the emit record changed holders twice without a run script", **told)
        return 1
    if isinstance(reply, dict) and reply.get("error"):
        text = str(reply["error"])
        return _fail(root, run_id, text, deterministic="over cap" in text.lower() or "_OverCap" in text, **told)
    part = None if _script_written(root, run_id, since) else _split_part(run_id, reply)
    if part is None and not _script_written(root, run_id, since):
        return _fail(root, run_id, "the emit returned without writing the run script", **told)
    from coordinator_core.agent_pipe import roster

    with roster.workflow_recipient(session if workflow_session == session else None):
        start_minted(root, run_id, session, fire, refired=refired, params_file=params_file, part=part)
    return 0


def install_exit_recorders(root: Path, run_id: str) -> None:
    """On SIGTERM/SIGHUP/SIGINT write the signal into this child's emit record (kept for the next reader) and exit 128+signo; a SIGKILL cannot be caught and stays `exit-cause-unobserved`."""
    import signal

    from coordinator_core.ops.dispatch_emit import minted_run

    def _on(signo: int, _frame: object) -> None:
        minted_run.record_emit_exit(root, run_id, exit_code=128 + signo, signal_name=signal.Signals(signo).name)
        os._exit(128 + signo)

    for name in ("SIGTERM", "SIGHUP", "SIGINT"):
        signo = getattr(signal, name, None)
        if signo is not None:
            try:
                signal.signal(signo, _on)
            except (ValueError, OSError):
                pass


def main(argv: list[str]) -> int:
    if len(argv) not in (4, 5):
        print("usage: detached_emit.py <root> <run_id> <hook_pid> <params_file> [<hook_birth>]", file=sys.stderr)
        return 2
    try:
        birth = float(argv[4]) if len(argv) == 5 and argv[4] else None
    except ValueError:
        birth = None
    capture_stderr(Path(argv[0]), argv[1])
    install_exit_recorders(Path(argv[0]), argv[1])
    done = False
    workflow_session = os.environ.pop(WORKFLOW_SESSION_ENV, None)
    try:
        code = run(Path(argv[0]), argv[1], int(argv[2]), Path(argv[3]), hook_birth=birth,
                   workflow_session=workflow_session)
        done = code == 0
        return code
    except Exception as exc:  # noqa: BLE001 -- a detached child reports through the shared failures log
        from coordinator_core.ops.ceremony.detached_spawn import record_child_failure

        record_child_failure(argv[0], __file__, exc=exc)
        params, _why = _read_params(Path(argv[3]))
        session = (params or {}).get("session_id")
        _notify_failure(
            Path(argv[0]), argv[1], f"{type(exc).__name__}: {exc}",
            session if isinstance(session, str) else None, params_file=Path(argv[3]), workflow_session=workflow_session,
        )
        return 1
    finally:
        if done:  # a failed emit keeps its params for the resume call
            try:
                Path(argv[3]).unlink(missing_ok=True)
            except OSError:
                pass


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
