"""A guard question no worker has started within a second is judged in the server, never left to the
timeout envelope the door lets through; one a worker has started stays with that worker.

Real `ProcessPoolExecutor`s whose workers boot slowly. Commands are question text; nothing runs them.
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from pathlib import Path

import pytest

from coordinator_core.warm import dispatch_ack, server
from coordinator_core.testing import git_setup
from coordinator_core.win_portability import no_console_creationflags

_WAIT_SECS = 60.0
_BOOT_SECS = 6.0
_FIRST = "R41_FIRST_WORKER"


def _bind(args) -> None:
    server._WORKER_START_MARKS = args[5] if len(args) > 5 else None


def _end_with_parent() -> None:
    """The real start-up's watch, which these stand in for: a run that is killed leaves no worker."""
    threading.Thread(target=server._exit_with_parent, args=(os.getppid(),), daemon=True).start()


def _slow_boot(*args) -> None:
    _end_with_parent()
    time.sleep(_BOOT_SECS)
    _bind(args)


def _only_the_first_boots_fast(*args) -> None:
    _end_with_parent()
    try:
        os.close(os.open(os.environ[_FIRST], os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644))
    except FileExistsError:
        time.sleep(_BOOT_SECS)
    _bind(args)


def _fast_boot(*args) -> None:
    _end_with_parent()
    _bind(args)


def _worker(msg, caller, dispatch_key=None, claim_dir=None, stall_secs=0.0):
    """The real worker's first act, then a stand-in run: one byte in `ran`, `secs` of work."""
    msg.pop(server._SUBMIT_STAMP_KEY, None)
    if not server._mark_started(msg.pop(server._START_PLACE_KEY, None)):
        return {server._NOT_DISPATCHED_MARKER: True}
    with open(msg["params"]["ran"], "a", encoding="ascii") as handle:
        handle.write("x")
    time.sleep(msg["params"].get("secs", 0.0))
    return {"jsonrpc": "2.0", "id": msg.get("id"), "result": {"pid": os.getpid()}}


def _question(cwd, *, tool="Bash", command="git reset --hard", **extra) -> dict:
    payload = {"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": {"command": command},
               "session_id": "unstarted", "cwd": str(cwd)}
    params = {"entrypoint": "hook-run", "argv": ["hooks.dispatch_event"], "stdin": json.dumps(payload), "cwd": str(cwd)}
    return {"jsonrpc": "2.0", "id": 1, "method": "invoke.from_argv", "params": {**params, **extra}}


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    monkeypatch.setattr(server.breadcrumb, "svc_dir", lambda _root: tmp_path / "svc")
    monkeypatch.setenv(_FIRST, str(tmp_path / "first-worker"))
    context = server._ServerContext.__new__(server._ServerContext)
    context.engine_root = tmp_path
    context._dispatch_pool = None
    context._guard_pool = None
    context._dispatch_pool_lock = threading.Lock()
    context._guard_pool_lock = threading.Lock()
    context._pool_outstanding = server.InFlightCounter()
    yield context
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


@pytest.mark.deliberate_wall_clock(reason="no worker has started; the verdict must come inside the hook's budget")
@pytest.mark.cadence
@pytest.mark.spawns_process
def test_a_real_guard_denies_while_every_worker_is_still_starting(ctx, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(server, "_worker_process_init", _slow_boot)
    repo = tmp_path / "repo"
    repo.mkdir()
    git_setup.run(["git", "init", "-q"], cwd=repo, check=True, capture_output=True, **no_console_creationflags())
    server._import_hook_chain()  # as the server does at boot
    began = time.monotonic()

    out = ctx._pool_dispatch(_question(repo))

    took = time.monotonic() - began
    assert "deny" in json.dumps(out.get("result")), out
    assert took < server._hook_lane_budget_secs("hooks.dispatch_event"), took


@pytest.mark.spawns_process
def test_a_question_behind_a_busy_worker_is_answered_here_while_the_others_start(ctx, here, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(server, "_worker_process_init", _only_the_first_boots_fast)
    monkeypatch.setattr(server, "_pool_dispatch_worker", _worker)
    busy, behind = tmp_path / "busy", tmp_path / "behind"
    ctx._prewarm_pool(server._LANE_GUARD, 1)[0].result(_WAIT_SECS)
    replies: list = []
    holder = threading.Thread(target=lambda: replies.append(ctx._pool_dispatch(_question(tmp_path, ran=str(busy), secs=3.0))))
    holder.start()
    deadline = time.monotonic() + _WAIT_SECS
    while not busy.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    monkeypatch.setattr(server, "_ack_store", dispatch_ack.AckStore())
    key = dispatch_ack.mint_key()
    assert server._ack_store.admit(key, "hooks.dispatch_event")

    out = ctx._pool_dispatch(_question(tmp_path, ran=str(behind)), dispatch_key=key)
    told = json.dumps(server._ack_store.status(key))
    holder.join(_WAIT_SECS)

    assert json.loads(out["result"]["stdout"]) == {"here": True}, out
    assert replies[0]["result"].get("pid"), "the started question left its worker"
    assert len(here) == 1
    server.concurrent.futures.wait(list(ctx._guard_futs), timeout=_WAIT_SECS)
    assert not behind.exists(), "a worker ran the withdrawn question as well"
    assert json.dumps(server._ack_store.status(key)) == told
    assert dispatch_ack.OUTCOME_NOT_DISPATCHED not in told


@pytest.mark.spawns_process
def test_a_started_question_stays_with_its_worker(ctx, here, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(server, "_worker_process_init", _fast_boot)
    monkeypatch.setattr(server, "_pool_dispatch_worker", _worker)
    server.concurrent.futures.wait(ctx._prewarm_pool(server._LANE_GUARD), timeout=_WAIT_SECS)
    ran = tmp_path / "ran"

    out = ctx._pool_dispatch(_question(tmp_path, ran=str(ran), secs=server._UNSTARTED_SECS + 0.5))

    assert out["result"].get("pid"), out
    assert ran.read_text(encoding="ascii") == "x" and not here


@pytest.mark.spawns_process
def test_a_workflow_question_waits_for_its_worker(ctx, here, tmp_path, monkeypatch) -> None:
    """It can mint a run: asked twice it could mint two."""
    monkeypatch.setattr(server, "_worker_process_init", _slow_boot)
    monkeypatch.setattr(server, "_pool_dispatch_worker", _worker)
    ran = tmp_path / "ran"

    ctx._pool_dispatch(_question(tmp_path, tool="Workflow", ran=str(ran)))

    server.concurrent.futures.wait(list(ctx._guard_futs), timeout=_WAIT_SECS)
    assert not here


def test_the_real_worker_marks_a_question_and_drops_a_withdrawn_one(monkeypatch) -> None:
    marks = server._StartMarks()
    monkeypatch.setattr(server, "_WORKER_START_MARKS", marks.shared)
    ran: list = []
    monkeypatch.setattr(server, "_pool_dispatch_worker_body", lambda msg, _caller: ran.append(msg) or {"result": {}})
    for withdrawn in (False, True):
        ticket = marks.take_ticket()
        frame = {**_question(Path.cwd()), server._SUBMIT_STAMP_KEY: time.monotonic(), server._START_PLACE_KEY: ticket}
        assert not marks.started(ticket)
        if withdrawn:
            assert marks.withdraw(ticket)
        out = server._pool_dispatch_worker(frame, None)
        assert marks.started(ticket) is not withdrawn
        assert (out == {server._NOT_DISPATCHED_MARKER: True}) is withdrawn
    assert len(ran) == 1 and server._START_PLACE_KEY not in ran[0]


class _Between:
    """The marks, with `act` run between the first reader's comparison and its write."""

    def __init__(self, marks, act) -> None:
        self.marks, self.act = marks, act

    def __getitem__(self, place):
        seen, act, self.act = self.marks[place], self.act, None
        if act is not None:
            act()
        return seen

    def __setitem__(self, place, mark) -> None:
        self.marks[place] = mark


@pytest.mark.parametrize("first", ["worker", "server"])
def test_start_and_withdrawal_have_one_winner_even_when_they_meet(monkeypatch, first) -> None:
    """The second side acts after the first has compared and before it has written."""
    marks = server._StartMarks()
    monkeypatch.setattr(marks, "_LOCK_SECS", 5.0)
    ticket, other = marks.take_ticket(), []
    array, lock = marks.shared
    calls = {"worker": lambda: server._mark_started(ticket), "server": lambda: marks.withdraw(ticket)}
    second = threading.Thread(target=lambda: other.append(calls["server" if first == "worker" else "worker"]()))

    def _meet() -> None:
        second.start()
        second.join(0.3)

    shared = (_Between(array, _meet), lock)
    monkeypatch.setattr(marks, "shared", shared)
    monkeypatch.setattr(server, "_WORKER_START_MARKS", shared)

    won = calls[first]()
    second.join(10)

    assert (won, other) == (True, [False])
    assert marks.started(ticket) is (first == "worker")


def test_a_late_task_leaves_a_newer_mark_alone(monkeypatch) -> None:
    marks = server._StartMarks()
    monkeypatch.setattr(server, "_WORKER_START_MARKS", marks.shared)
    old = marks.take_ticket()
    assert marks.withdraw(old)
    marks.release(old)
    tickets = [marks.take_ticket() for _ in range(marks._PLACES)]
    newer = next(ticket for ticket in tickets if ticket[0] == old[0])
    assert marks.take_ticket() is None, "a place still in use was given out"
    assert server._mark_started(newer)

    assert not server._mark_started(old)
    assert marks.started(newer) and not marks.started(old)


def test_a_lock_a_dead_worker_kept_leaves_the_question_with_the_workers() -> None:
    marks = server._StartMarks()
    ticket = marks.take_ticket()
    marks.shared[1].acquire()
    assert marks.withdraw(ticket) is False
