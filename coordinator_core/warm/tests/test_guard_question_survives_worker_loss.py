"""A PreToolUse question whose pool worker is lost gets a verdict or is sent to run cold, never the
indeterminate envelope the door lets through; an op whose submit itself raised is asked once more; an op that had started never is.

Real `ProcessPoolExecutor`s with a stand-in worker body. Commands are question text; nothing runs them.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from coordinator_core.warm import dispatch_ack, server
from coordinator_core.win_portability import no_console_creationflags

_WAIT_SECS = 60.0
_SHAPES = ("door", "direct")
_COMMIT = "ceremony.scoped_git_commit"
#: The refusal on which the door runs the call cold.
_ASK_COLD = -32007


def _light_init(*_args) -> None:
    pass


def _slow_init(*_args) -> None:
    time.sleep(3.0)


def _fake_worker(msg, caller, dispatch_key=None, claim_dir=None, stall_secs=0.0):
    """Appends one byte to the frame's `ran` file per run; dies on a `die` frame, or on a `die_once` frame's first run."""
    params = msg.get("params") or {}
    if params.get("ran"):
        with open(params["ran"], "a", encoding="ascii") as handle:
            handle.write("x")
    if params.get("die") or (params.get("die_once") and os.path.getsize(params["ran"]) == 1):
        os._exit(1)
    return {"jsonrpc": "2.0", "id": msg.get("id"), "result": {"pid": os.getpid()}}


def _question(shape, event="PreToolUse", tool="Bash", command="git reset --hard", cwd=None, **extra):
    payload = {"tool_name": tool, "tool_input": {"command": command}, "session_id": "worker-loss"}
    if event is not None:
        payload["hook_event_name"] = event
    if cwd is not None:
        payload["cwd"] = str(cwd)
    if shape == "direct":
        return {"jsonrpc": "2.0", "id": 1, "method": "hooks.dispatch_event", "params": {**payload, **extra}}
    params = {
        "entrypoint": "hook-run",
        "argv": ["hooks.dispatch_event"],
        "stdin": json.dumps(payload),
        "cwd": str(cwd or os.getcwd()),
        **extra,
    }
    return {"jsonrpc": "2.0", "id": 1, "method": "invoke.from_argv", "params": params}


def _op(method, **params):
    return {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "_pool_dispatch_worker", _fake_worker)
    monkeypatch.setattr(server, "_worker_process_init", _light_init)
    monkeypatch.setattr(server.breadcrumb, "svc_dir", lambda _root: tmp_path / "svc")
    context = server._ServerContext.__new__(server._ServerContext)
    context.engine_root = tmp_path
    context._dispatch_pool = None
    context._guard_pool = None
    context._dispatch_pool_lock = threading.Lock()
    context._guard_pool_lock = threading.Lock()
    context._pool_outstanding = server.InFlightCounter()
    yield context
    for healed in context.__dict__.get("_pool_healing", {}).values():
        healed.wait(_WAIT_SECS)
    for pool in (context._dispatch_pool, context._guard_pool):
        if pool is not None:
            pool.shutdown(wait=False, cancel_futures=True)


@pytest.fixture
def here(monkeypatch):
    """Stands in for the in-process run; the list holds each frame it was handed."""
    frames: list = []

    def _run(msg, **_kwargs):
        frames.append(msg)
        return {"jsonrpc": "2.0", "id": msg.get("id"), "result": {"here": True}}

    monkeypatch.setattr(server, "_run_dispatch", _run)
    return frames


def _boot(ctx, guard):
    done, _ = server.concurrent.futures.wait(ctx._prewarm_pool(guard), timeout=_WAIT_SECS)
    assert done, "the workers never booted"
    return ctx._guard_pool if guard else ctx._dispatch_pool


def _break_idle(ctx, guard):
    """Boot the lane, end its workers while nothing runs, and wait until the pool knows."""
    pool = _boot(ctx, guard)
    for proc in list(pool._processes.values()):
        proc.kill()
    deadline = time.monotonic() + _WAIT_SECS
    while not pool._broken and time.monotonic() < deadline:
        time.sleep(0.01)
    assert pool._broken, "the pool never noticed its dead workers"
    return pool


@pytest.mark.spawns_process
@pytest.mark.parametrize("shape", _SHAPES)
def test_a_real_guard_still_denies_after_the_pool_broke_idle(ctx, tmp_path, shape):
    repo = _repo(tmp_path)
    _break_idle(ctx, True)

    out = ctx._pool_dispatch(_question(shape, cwd=repo))

    assert "error" not in out, out
    assert "deny" in json.dumps(out["result"]) and "git reset --hard" in json.dumps(out["result"]), out


def _repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=str(repo), check=True, capture_output=True, **no_console_creationflags())
    return repo


@pytest.mark.spawns_process
@pytest.mark.parametrize("command", ["git reset --hard", "ls -la"])
def test_the_answer_equals_what_hook_run_prints(ctx, tmp_path, command):
    frame = _question("door", command=command, cwd=_repo(tmp_path))
    printed = server._run_dispatch(frame)["result"]

    answer = ctx._answer_question_here(frame, None, None)["result"]

    assert json.loads(answer["stdout"]) == json.loads(printed["stdout"])
    assert answer["exit_code"] == printed["exit_code"]


@pytest.mark.spawns_process
def test_answering_leaves_process_wide_state_alone(ctx, tmp_path, monkeypatch):
    """A worker started meanwhile would inherit it."""
    frame = _question("door", cwd=_repo(tmp_path))
    before, seen = (os.getcwd(), dict(os.environ), sys.stdout, sys.stdin), []
    from coordinator_core import ipc

    real = ipc.dispatch_message

    async def _spy(*args, **kwargs):
        out = await real(*args, **kwargs)
        seen.append((os.getcwd(), dict(os.environ), sys.stdout, sys.stdin))
        return out

    monkeypatch.setattr(ipc, "dispatch_message", _spy)
    assert "deny" in json.dumps(ctx._answer_question_here(frame, None, None))
    assert seen == [before]


@pytest.mark.parametrize(
    "params",
    [
        {"argv": ["--stdin-hook", "--advisory", "hooks.dispatch_event"]},
        {"argv": ["--when-applies=x", "--", "python3"]},
        {"argv": []},
        {"entrypoint": "coordinator-invoke"},
    ],
    ids=["advisory", "when-applies", "empty", "other-entrypoint"],
)
def test_a_frame_that_asks_for_more_than_one_op_is_sent_cold(ctx, here, params):
    frame = _question("door")
    frame["params"].update(params)

    assert ctx._answer_question_here(frame, None, None)["error"]["code"] == _ASK_COLD
    assert not here


@pytest.mark.parametrize("shape", _SHAPES)
def test_a_workflow_question_is_sent_cold_never_run_here(ctx, here, shape):
    """It can mint a run; left behind at the time limit it would mint one beside the cold run's."""
    _break_idle(ctx, True)

    assert ctx._pool_dispatch(_question(shape, tool="Workflow"))["error"]["code"] == _ASK_COLD
    assert not here


def test_questions_left_behind_are_capped_and_the_next_goes_cold_at_the_one_deadline(ctx, monkeypatch):
    release, started = threading.Event(), []

    def _run(_msg, **_kwargs):
        started.append(1)
        release.wait(_WAIT_SECS)
        return {}

    monkeypatch.setattr(server, "_run_dispatch", _run)
    monkeypatch.setattr(server, "_ANSWER_HERE_SECS", 0.4)
    monkeypatch.setattr(server, "_ANSWERS_HERE", threading.BoundedSemaphore(2))
    try:
        for _ in range(4):
            began = time.monotonic()
            assert ctx._answer_question_here(_question("door"), None, None)["error"]["code"] == _ASK_COLD
            assert 0.35 < time.monotonic() - began < 0.7, "place and answer share one deadline"
        assert len(started) == 2
    finally:
        release.set()
    deadline = time.monotonic() + _WAIT_SECS
    while server._ANSWERS_HERE._value < 2 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert server._ANSWERS_HERE._value == 2, "a finished question kept its place"


def test_a_question_that_waited_for_its_place_has_only_the_rest_of_the_deadline(ctx, monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(server, "_run_dispatch", lambda _msg, **_kw: release.wait(_WAIT_SECS) and {} or {})
    monkeypatch.setattr(server, "_ANSWER_HERE_SECS", 0.6)
    monkeypatch.setattr(server, "_ANSWERS_HERE", threading.BoundedSemaphore(1))
    server._ANSWERS_HERE.acquire()
    freed = threading.Timer(0.4, server._ANSWERS_HERE.release)
    freed.start()
    try:
        began = time.monotonic()
        assert ctx._answer_question_here(_question("door"), None, None)["error"]["code"] == _ASK_COLD
        assert 0.55 < time.monotonic() - began < 0.9
    finally:
        release.set()
        freed.join()


def test_a_place_is_given_back_when_no_thread_can_start(ctx, here, monkeypatch):
    class _NoThread:
        def __init__(self, **_kw):
            pass

        def start(self):
            raise RuntimeError("can't start new thread")

    monkeypatch.setattr(server, "_ANSWERS_HERE", threading.BoundedSemaphore(1))
    with monkeypatch.context() as patch:
        patch.setattr(threading, "Thread", _NoThread)
        assert ctx._answer_question_here(_question("door"), None, None)["error"]["code"] == _ASK_COLD
    assert server._ANSWERS_HERE._value == 1 and not here


@pytest.mark.parametrize("shape", _SHAPES)
def test_a_question_whose_worker_died_answering_is_answered_by_a_fresh_worker(ctx, tmp_path, here, shape):
    _boot(ctx, True)
    ran = tmp_path / "ran"

    out = ctx._pool_dispatch(_question(shape, ran=str(ran), die_once=True))

    assert out.get("result", {}).get("pid"), out
    assert ran.read_text() == "xx" and not here


@pytest.mark.parametrize("shape", _SHAPES)
def test_a_question_that_ends_two_workers_is_sent_cold_never_run_here(ctx, tmp_path, here, shape):
    """It may be what ended them; run in the server process it would end the engine."""
    _boot(ctx, True)
    ran = tmp_path / "ran"

    out = ctx._pool_dispatch(_question(shape, ran=str(ran), die=True))

    assert out["error"]["code"] == _ASK_COLD, out
    assert ran.read_text() == "xx" and not here


def test_a_question_asked_again_stays_inside_the_hook_budget(ctx, tmp_path, here, monkeypatch):
    """The replacement is slow to start: no waiting past the budget, and no run here either."""
    _boot(ctx, True)
    monkeypatch.setattr(server, "_worker_process_init", _slow_init)
    monkeypatch.setattr(server, "_HOOK_LANE_BUDGET_SECS", 2.0)

    began = time.monotonic()
    out = ctx._pool_dispatch(_question("door", ran=str(tmp_path / "ran"), die_once=True))

    assert out["error"]["code"] == _ASK_COLD, out
    assert time.monotonic() - began < 2.0 and not here


@pytest.mark.parametrize("fault", ["wedged", "raises"])
def test_a_guard_that_cannot_finish_here_is_sent_cold_in_time(ctx, monkeypatch, fault):
    release = threading.Event()

    def _run(_msg, **_kwargs):
        if fault == "raises":
            raise RuntimeError("guard broke")
        release.wait(_WAIT_SECS)
        return {}

    monkeypatch.setattr(threading, "excepthook", lambda _args: None)
    monkeypatch.setattr(server, "_run_dispatch", _run)
    monkeypatch.setattr(server, "_ANSWER_HERE_SECS", 0.2)
    try:
        assert ctx._answer_question_here(_question("door"), None, None)["error"]["code"] == _ASK_COLD
    finally:
        release.set()


def test_a_read_only_op_lost_twice_is_sent_cold_never_run_here(ctx, tmp_path, here, monkeypatch):
    """In the server process it would share std streams and cwd with the guard answers given meanwhile."""
    _boot(ctx, False)
    ran = tmp_path / "ran"

    out = ctx._pool_dispatch(_op("ping", ran=str(ran), die=True))

    assert out["error"]["code"] == _ASK_COLD, out
    assert ran.read_text() == "xx" and not here


@pytest.mark.parametrize("shape", _SHAPES)
@pytest.mark.parametrize("event", ["PostToolUse", "Stop", "SessionStart", None])
def test_a_started_recording_event_is_not_run_again(ctx, tmp_path, here, shape, event):
    _boot(ctx, True)
    ran = tmp_path / "ran"

    out = ctx._pool_dispatch(_question(shape, event=event, ran=str(ran), die=True))

    assert out["error"]["code"] == server.WARM_DISPATCH_INDETERMINATE, out
    assert ran.read_text() == "x" and not here


def test_a_started_workflow_question_is_not_asked_again(ctx, tmp_path, here):
    _boot(ctx, True)
    ran = tmp_path / "ran"

    out = ctx._pool_dispatch(_question("door", tool="Workflow", ran=str(ran), die=True))

    assert out["error"]["code"] == server.WARM_DISPATCH_INDETERMINATE, out
    assert ran.read_text() == "x" and not here


def test_a_mutating_op_whose_submit_raised_runs_exactly_once(ctx, tmp_path, here, monkeypatch):
    store = dispatch_ack.AckStore()
    monkeypatch.setattr(server, "_ack_store", store)
    lost = _break_idle(ctx, False)
    key = dispatch_ack.mint_key()
    assert store.admit(key, _COMMIT)
    ran = tmp_path / "ran"

    out = ctx._pool_dispatch(_op(_COMMIT, ran=str(ran)), dispatch_key=key)

    assert out.get("result", {}).get("pid") not in (None, os.getpid()), out
    assert ran.read_text() == "x" and not here
    assert ctx._dispatch_pool is not lost
    _drain_stamps()
    assert store.status(key)["result"] == out["result"]


def test_a_mutating_op_that_had_started_is_never_run_again(ctx, tmp_path, here):
    _boot(ctx, False)
    ran = tmp_path / "ran"

    out = ctx._pool_dispatch(_op(_COMMIT, ran=str(ran), die=True))

    assert out["error"]["code"] == server.WARM_DISPATCH_INDETERMINATE, out
    assert ran.read_text() == "x" and not here


def _drain_stamps():
    deadline = time.monotonic() + 5.0
    while not server._stamp_queue.empty() and time.monotonic() < deadline:
        time.sleep(0.01)
    time.sleep(0.1)


@pytest.mark.parametrize(
    "event, outcome",
    [("PreToolUse", dispatch_ack.OUTCOME_NOT_DISPATCHED), ("PostToolUse", dispatch_ack.OUTCOME_WORKER_LOST)],
)
def test_the_dispatch_key_reads_what_the_caller_was_told(ctx, monkeypatch, event, outcome):
    store = dispatch_ack.AckStore()
    monkeypatch.setattr(server, "_ack_store", store)
    _boot(ctx, True)
    key = dispatch_ack.mint_key()
    assert store.admit(key, "hooks.dispatch_event")

    ctx._pool_dispatch(_question("door", event=event, die=True), dispatch_key=key)
    _drain_stamps()

    status = store.status(key)
    assert outcome in json.dumps(status), status


def test_the_answer_does_not_wait_for_the_post_mortem(ctx, here, monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(server, "_dead_worker_diagnosis", lambda *a, **k: release.wait(5.0) and {} or {})
    _break_idle(ctx, True)
    try:
        assert ctx._pool_dispatch(_question("direct")).get("result") == {"here": True}
    finally:
        release.set()


def test_questions_do_not_wait_behind_a_replacement_still_starting(ctx, here, monkeypatch):
    _break_idle(ctx, True)
    monkeypatch.setattr(server, "_worker_process_init", _slow_init)
    ctx._pool_dispatch(_question("door"))
    healing = ctx._pool_healing[server._LANE_GUARD]

    out = ctx._pool_dispatch(_question("direct"))

    assert out.get("result") == {"here": True}, out
    assert not healing.is_set(), "the replacement was already up; nothing was shown"
    healing.wait(_WAIT_SECS)
    assert ctx._pool_dispatch(_question("door"))["result"].get("pid"), "the replacement never took over"


def test_boot_imports_the_hook_chain_into_the_server_process(ctx, monkeypatch):
    monkeypatch.setattr(ctx, "_kick_spool_drain_at_warm", lambda: None)
    called = []
    real = server._import_hook_chain
    monkeypatch.setattr(server, "_import_hook_chain", lambda: (real(), called.append(True)))

    ctx._boot_prewarm_run()

    assert called and "coordinator_core.hooks.event_dispatch" in sys.modules
