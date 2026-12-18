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
from typing import Optional

#: Longest the child waits for the hook pid to exit before it records a failure.
HOOK_EXIT_WAIT_CAP_S = 60.0
POLL_S = 0.05
#: Longest a second emitter waits for a live holder of the run's emit record to write the script.
LIVE_HOLDER_WAIT_CAP_S = HOOK_EXIT_WAIT_CAP_S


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


def _fail(root: Path, run_id: str, reason: str, *, deterministic: bool = False) -> int:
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
    return 1


def start_minted(root: Path, run_id: str, session_id: Optional[str], fire=None) -> bool:
    """Start the run whose script this child just wrote, through the drain's fire path (`ask_spool.drain._default_fire`); True when a fire was issued.

    A hook-minted run has no spool `.minted` entry, so no drain fires it and the sweep halts it `minted_without_dispatch`.
    The fire routes as the drain's spec-less entry does: a native Claude session gets the one `Workflow(...)` handoff
    notice (an in-session run cannot be started from outside the session), any other route a headless fire. A run
    already past `minted` (started by hand meanwhile) is left alone. Never raises; a failure is a housekeeping line."""
    from coordinator_core.ops.dispatch_emit import emit_failure, minted_run

    try:
        if not minted_run.is_minted_only(_run_dir(root, run_id)):
            return False
        reply = minted_run.start_args(root, run_id, wait=False, mint=False)
        if not (isinstance(reply, dict) and reply.get("ok") and reply.get("script_path")):
            raise RuntimeError(f"start_args refused: {reply.get('refusal') if isinstance(reply, dict) else reply}")
        if fire is None:
            from coordinator_core.ask_spool.drain import _default_fire as fire
        header = {"session_id": session_id, "script_path": reply["script_path"], "fire_args": reply.get("fire_args") or {}}
        fire(root, run_id, script=root / reply["script_path"], spool_header=header)
        return True
    except Exception as exc:  # noqa: BLE001 - the emit succeeded; the sweep and `dispatch.minted_run` remain the fallback
        emit_failure.log_housekeeping(root, __file__, f"the detached emit of {run_id} wrote the script but could not start it: {type(exc).__name__}: {exc}")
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


def _wait_for_hook_exit(
    root: Path, run_id: str, hook_pid: int, cap_s: float, poll_s: float, hook_birth: Optional[float] = None
) -> str:
    """`exited` once the hook pid is gone or no longer the process born at `hook_birth`, `done` when the run script appears first, `timeout` at the cap."""
    from coordinator_core.group_em.session_registry import pid_alive
    from coordinator_core.ops.dispatch_emit.minted_run import process_birth

    deadline = time.monotonic() + cap_s
    while True:
        if _script_exists(root, run_id):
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


def _await_live_holder(root: Path, run_id: str, cap_s: float, poll_s: float) -> str:
    """`done` once the run script exists, `gone` when the record's holder is no longer live, `capped` at `cap_s` with the holder still live."""
    from coordinator_core.ops.dispatch_emit import minted_run

    path = minted_run._emit_record_path(root, run_id)
    deadline = time.monotonic() + cap_s
    while True:
        if _script_exists(root, run_id):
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
    waited = _wait_for_hook_exit(root, run_id, hook_pid, wait_cap_s, poll_s, hook_birth)
    if waited == "done":
        return 0
    if waited == "timeout":
        return _fail(root, run_id, f"the submitting hook (pid {hook_pid}) still held the emit after {wait_cap_s:.0f}s")
    try:
        params = json.loads(Path(params_file).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return _fail(root, run_id, f"the spilled emit params are unreadable: {exc}")
    if not isinstance(params, dict):
        return _fail(root, run_id, "the spilled emit params are not an object")
    minted_run.set_emit_kind(params.pop("emit_kind", None))
    params = {**params, "preminted_run_id": run_id}
    if emit is None:
        from coordinator_core.hooks.submit_engine_ask import _default_emit as emit
    cap_s = LIVE_HOLDER_WAIT_CAP_S if live_holder_cap_s is None else live_holder_cap_s
    for _attempt in range(2):
        with minted_run.emit_scope(root, run_id):
            path = minted_run._emit_record_path(root, run_id)
            record: Optional[dict] = minted_run._read_emit_record(path) if path is not None else None
            if record is None:
                return _fail(root, run_id, "the emit record of this run could not be claimed")
            if record.get("pid") == os.getpid():
                from coordinator_core.session.core import session_identity_override

                sid = params.get("session_id")
                try:
                    with session_identity_override(sid if isinstance(sid, str) else None):
                        reply = emit(params, root)
                except Exception as exc:  # noqa: BLE001 - the emit's own refusal types vary; the record names it
                    import traceback

                    traceback.print_exc()
                    return _fail(root, run_id, f"{type(exc).__name__}: {exc}", deterministic=True)
                break
        held = _await_live_holder(root, run_id, cap_s, poll_s)
        if held == "done":
            return 0
        if held == "capped":
            emit_failure.log_housekeeping(
                root, __file__,
                f"the live holder of the emit record of {run_id} wrote no run script within {cap_s:.0f}s; the holder owns the outcome",
            )
            return 1
    else:
        emit_failure.log_housekeeping(root, __file__, f"the emit record of {run_id} changed holders twice without a run script")
        return 1
    if isinstance(reply, dict) and reply.get("error"):
        text = str(reply["error"])
        return _fail(root, run_id, text, deterministic="over cap" in text.lower() or "_OverCap" in text)
    if not _script_exists(root, run_id):
        return _fail(root, run_id, "the emit returned without writing the run script")
    sid = params.get("session_id")
    start_minted(root, run_id, sid if isinstance(sid, str) else None, fire)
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
    try:
        return run(Path(argv[0]), argv[1], int(argv[2]), Path(argv[3]), hook_birth=birth)
    except Exception as exc:  # noqa: BLE001 -- a detached child reports through the shared failures log
        from coordinator_core.ops.ceremony.detached_spawn import record_child_failure

        record_child_failure(argv[0], __file__, exc=exc)
        return 1
    finally:
        try:
            Path(argv[3]).unlink(missing_ok=True)
        except OSError:
            pass


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
