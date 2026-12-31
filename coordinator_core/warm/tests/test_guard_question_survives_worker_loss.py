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
import types
from pathlib import Path

import pytest

from coordinator_core.warm import dispatch_ack, server
from coordinator_core.testing import git_setup
from coordinator_core.win_portability import no_console_creationflags

_WAIT_SECS = 60.0
_SHAPES = ("door", "direct")
_COMMIT = "ceremony.scoped_git_commit"
#: The refusal on which the door runs the call cold.
_ASK_COLD = -32007


def _light_init(*_args) -> None:
    """The real start-up's watch on its parent, which this stands in for: a run that is killed leaves no worker."""
    threading.Thread(target=server._exit_with_parent, args=(os.getppid(),), daemon=True).start()


def _slow_init(*_args) -> None:
    _light_init()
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
            pool.shutdown(wait=True, cancel_futures=True)


@pytest.fixture
def here(monkeypatch):
    """Stands in for the in-process run; the list holds each frame it was handed."""
    frames: list = []

    def _run(msg, **_kwargs):
        frames.append(msg)
        return {"jsonrpc": "2.0", "id": msg.get("id"), "result": {"here": True}}

    monkeypatch.setattr(server, "_run_dispatch", _run)
    return frames


@pytest.fixture
def time_for_a_fresh_worker(monkeypatch):
    """Which worker answers is the question here; on a busy box the replacement starts later than a hook may wait."""
    monkeypatch.setattr(server, "_HOOK_LANE_BUDGET_SECS", _WAIT_SECS)
    monkeypatch.setattr(server, "_HEAL_RETRY_WAIT_SECS", _WAIT_SECS)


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
    git_setup.run(["git", "init", "-q"], cwd=str(repo), check=True, capture_output=True, **no_console_creationflags())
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
def test_a_question_whose_worker_died_answering_is_answered_by_a_fresh_worker(
    ctx, tmp_path, here, shape, time_for_a_fresh_worker
):
    _boot(ctx, True)
    ran = tmp_path / "ran"

    out = ctx._pool_dispatch(_question(shape, ran=str(ran), die_once=True))

    assert out.get("result", {}).get("pid"), out
    assert ran.read_text() == "xx" and not here


@pytest.mark.parametrize("shape", _SHAPES)
def test_a_question_that_ends_two_workers_is_sent_cold_never_run_here(
    ctx, tmp_path, here, shape, time_for_a_fresh_worker
):
    """It may be what ended them; run in the server process it would end the engine."""
    _boot(ctx, True)
    ran = tmp_path / "ran"

    out = ctx._pool_dispatch(_question(shape, ran=str(ran), die=True))

    assert out["error"]["code"] == _ASK_COLD, out
    assert ran.read_text() == "xx" and not here


def _dies_judging(msg, caller, dispatch_key=None, claim_dir=None, stall_secs=0.0):
    """The real worker's first act, then `_fake_worker`; a `last_words` frame dies with them in its log."""
    assert server._mark_started(msg.pop(server._START_PLACE_KEY, None))
    words = (msg.get("params") or {}).get("last_words")
    if words and not os.path.exists(msg["params"]["ran"]):
        Path(server._worker_stderr_log(msg["params"]["log_dir"], os.getpid())).write_text(words, encoding="utf-8")
    return _fake_worker(msg, caller)


def _marking_init(*args) -> None:
    _light_init()
    server._WORKER_START_MARKS = args[5]


@pytest.mark.parametrize("last_words, refusal", [
    ("", True),
    ("Traceback (most recent call last):\nModuleNotFoundError: No module named 'x'", False),
    ('Fatal Python error: Segmentation fault\n  File "<frozen importlib._bootstrap>", line 1 in _load', False),
])
def test_a_worker_lost_while_judging_refuses_work_loss_until_a_retry_is_judged(
    ctx, tmp_path, here, monkeypatch, last_words, refusal
):
    """Dying on a broken import is allowed: a refusal would block the repair."""
    from coordinator_core.hooks import _unjudged_work_loss as loss

    log = _no_worker_for_a_second_ask(ctx, monkeypatch)
    msg = _question("door", ran=str(tmp_path / "ran"), die_once=True, last_words=last_words, log_dir=str(ctx._worker_stderr_dir))

    first = json.dumps(ctx._pool_dispatch(json.loads(json.dumps(msg))))
    _boot(ctx, True)
    again = ctx._pool_dispatch(json.loads(json.dumps(msg)))

    assert (loss.WORKER_LOST in first) is refusal, (first, log)
    assert "result" in again and loss.WORKER_LOST not in json.dumps(again), again  # a worker's answer, or this process's
    causes = [cause for cause, _form in log if cause.startswith("unjudged-")]
    assert causes == (["unjudged-worker-lost-refused", "unjudged-retry-judged"] if refusal else ["unjudged-broken-allowed"])


def _no_worker_for_a_second_ask(ctx, monkeypatch) -> list:
    """Workers that die while judging, and none for the second ask, so that no guard run follows. Returns the log."""
    from coordinator_core.hooks import _unjudged_work_loss as loss

    monkeypatch.setattr(server, "_pool_dispatch_worker", _dies_judging)
    monkeypatch.setattr(server, "_worker_process_init", _marking_init)
    monkeypatch.setattr(loss, "_waiting", {})
    log: list = []
    monkeypatch.setattr(server.hook_http, "record_failure", lambda _e, cause, form, *_a: log.append((cause, form)))
    monkeypatch.setattr(server, "_offload_fs", lambda fn, *args: fn(*args))
    _boot(ctx, True)
    ctx._worker_stderr_dir.mkdir(parents=True, exist_ok=True)
    real = server._ServerContext._pool_dispatch_untimed

    def _full_on_the_second_ask(msg, **kwargs):
        if kwargs.get("_healed_retry"):
            return server._guard_held_verdict(msg, [], over_cap=False)
        return real(ctx, msg, **kwargs)

    healed = threading.Event()
    healed.set()
    monkeypatch.setattr(ctx, "_heal_lost_pool", lambda *_a: healed, raising=False)
    monkeypatch.setattr(ctx, "_pool_dispatch_untimed", _full_on_the_second_ask, raising=False)
    return log


@pytest.mark.deliberate_wall_clock(reason="the worker is gone; the deadline must end the wait for its cause")
@pytest.mark.parametrize("arrives", [True, False], ids=["late", "never"])
def test_the_cause_of_a_lost_worker_is_waited_for_within_the_deadline(ctx, tmp_path, here, monkeypatch, arrives):
    from coordinator_core.hooks import _unjudged_work_loss as loss

    log = _no_worker_for_a_second_ask(ctx, monkeypatch)
    waited: list = []
    real = server._why_worker_was_lost

    def _timed(postmortem, secs):
        if arrives:  # behind the 0.25 s any other question waits, inside the limit
            threading.Timer(0.5, postmortem.put, [{"exitcode": 3, "stderr_tail": ""}]).start()
        began = time.monotonic()
        try:
            return real(postmortem, secs)
        finally:
            waited.append((time.monotonic() - began, secs))

    monkeypatch.setattr(server, "_why_worker_was_lost", _timed)
    monkeypatch.setattr(server, "_start_postmortem", lambda *_a: server.queue.Queue())
    if arrives:  # a slow box must not use up the budget before the wait begins
        monkeypatch.setattr(server, "_HOOK_LANE_BUDGET_SECS", 60.0)
    began = time.monotonic()
    out = json.dumps(ctx._pool_dispatch(_question("door", ran=str(tmp_path / "ran"), die=True)))
    took = time.monotonic() - began

    ((_waited, secs),) = waited
    assert secs <= server._LOST_CAUSE_SECS
    if arrives:
        assert loss.WORKER_LOST in out, (out, log)
        assert ("unjudged-worker-lost-refused", "git reset --hard") in log
        return
    assert loss.WORKER_LOST not in out and "deny" not in out, out
    assert ("unjudged-broken-allowed", "git reset --hard: worker died, cause not known in time") in log
    assert took < server._HOOK_LANE_BUDGET_SECS, (took, secs)


@pytest.mark.parametrize("command, left, secs", [
    ("git reset --hard", 3.0, 1.0), ("git clean -fd", 3.0, 1.0),
    ("git reset --hard", 0.75, 0.5), ("git reset --hard", 0.2, 0.0), ("git reset --hard", -1.0, 0.0),
    ("ls", 3.0, 0.25), ("ls", 0.1, 0.25), ("git checkout -- .", 3.0, 1.0), ("git checkout -- notes.md", 3.0, 0.25), ("rm -rf state", 3.0, 0.25),
])
def test_only_work_loss_waits_longer_and_never_past_its_deadline(monkeypatch, command, left, secs):
    monkeypatch.setattr(server, "time", types.SimpleNamespace(monotonic=lambda: 100.0))
    assert server._lost_cause_wait_secs(_question("door", command=command), 100.0 + left) == pytest.approx(secs)


@pytest.mark.parametrize("command, refused", [("git reset --hard", True), ("ls", False)])
def test_a_recycled_worker_refuses_work_loss_only(ctx, tmp_path, here, monkeypatch, command, refused):
    from coordinator_core.hooks import _unjudged_work_loss as loss

    monkeypatch.setattr(loss, "_waiting", {})
    _boot(ctx, True)
    monkeypatch.setattr(ctx, "_take_recycled", lambda _future: {"op": "hooks.dispatch_event"}, raising=False)
    out = json.dumps(ctx._pool_dispatch(_question("door", command=command, ran=str(tmp_path / "ran"), die=True)))
    assert (loss.WORKER_LOST in out) is refused, out


def test_a_question_asked_again_stays_inside_the_hook_budget(ctx, tmp_path, here, monkeypatch):
    """The replacement is slow to start: no waiting past the budget, and no run here either."""
    _boot(ctx, True)
    monkeypatch.setattr(server, "_worker_process_init", _slow_init)
    monkeypatch.setattr(server, "_HOOK_LANE_BUDGET_SECS", 2.0)

    began = time.monotonic()
    out = ctx._pool_dispatch(_question("door", ran=str(tmp_path / "ran"), die_once=True))

    assert out["error"]["code"] == _ASK_COLD, out
    assert time.monotonic() - began < 2.0 and not here


def test_the_shipped_budget_leaves_a_fresh_worker_time_to_answer(ctx, tmp_path, here, monkeypatch):
    """The tests that wait for a real replacement widen the budget; this one takes it as it ships."""
    waited, second = [], []
    ready = types.SimpleNamespace(wait=lambda secs: waited.append(secs) or True)
    real = server._ServerContext._pool_dispatch_untimed

    def _ask(msg, **kwargs):
        if not kwargs.get("_healed_retry"):
            return real(ctx, msg, **kwargs)
        second.append(kwargs["_budget_secs"])
        return {"jsonrpc": "2.0", "id": 1, "result": {}}

    _boot(ctx, True)
    monkeypatch.setattr(ctx, "_heal_lost_pool", lambda *_a: ready, raising=False)
    monkeypatch.setattr(ctx, "_pool_dispatch_untimed", _ask, raising=False)
    began = time.monotonic()
    out = ctx._pool_dispatch(_question("door", ran=str(tmp_path / "ran"), die=True))
    took = time.monotonic() - began

    assert "result" in out and not here
    left = server._HOOK_LANE_BUDGET_SECS - took - 0.1
    assert max(0.0, left - server._FRESH_WORKER_RUN_SECS) <= waited[0] <= server._HOOK_LANE_BUDGET_SECS - server._FRESH_WORKER_RUN_SECS
    assert max(server._FRESH_WORKER_RUN_SECS, left) <= second[0] <= server._HOOK_LANE_BUDGET_SECS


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


def test_a_read_only_op_lost_twice_is_sent_cold_never_run_here(ctx, tmp_path, here, monkeypatch, time_for_a_fresh_worker):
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


_A_PARENT_THAT_DIES = """
import concurrent.futures, multiprocessing, os, sys, time
from coordinator_core.warm import server
from coordinator_core.warm.tests import test_guard_question_survives_worker_loss as t
if __name__ == "__main__":
    context = multiprocessing.get_context(server._POOL_START_METHOD)
    pool = concurrent.futures.ProcessPoolExecutor(2, mp_context=context, initializer=getattr(t, sys.argv[1]))
    asked = [pool.submit(time.sleep, 600) for _ in range(2)]
    while not all(f.running() for f in asked):
        time.sleep(0.05)
    time.sleep(1.0)
    print(*pool._processes, flush=True)
    os._exit(1)
"""


@pytest.mark.cadence
@pytest.mark.spawns_process
@pytest.mark.parametrize("init", ["_light_init", "_slow_init"])
def test_no_worker_of_this_file_outlives_its_parent(tmp_path, init):
    import psutil

    script = tmp_path / "parent.py"
    script.write_text(_A_PARENT_THAT_DIES, encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": str(Path(server.__file__).parents[2])}
    # The workers inherit the pipe, so a worker that stays would also hold `run` until its timeout.
    out = subprocess.run([sys.executable, str(script), init], env=env, capture_output=True, text=True,
                         timeout=2 * _WAIT_SECS, **no_console_creationflags())
    pids = [int(pid) for pid in out.stdout.split()]
    assert len(pids) == 2, out.stderr

    deadline = time.monotonic() + _WAIT_SECS
    while any(psutil.pid_exists(pid) for pid in pids) and time.monotonic() < deadline:
        time.sleep(0.1)
    left = [pid for pid in pids if psutil.pid_exists(pid)]
    for pid in left:
        psutil.Process(pid).kill()
    assert not left


def test_boot_imports_the_hook_chain_into_the_server_process(ctx, monkeypatch):
    monkeypatch.setattr(ctx, "_kick_spool_drain_at_warm", lambda: None)
    called = []
    real = server._import_hook_chain
    monkeypatch.setattr(server, "_import_hook_chain", lambda: (real(), called.append(True)))

    ctx._boot_prewarm_run()

    assert called and "coordinator_core.hooks.event_dispatch" in sys.modules
