"""A hook call that finds every guard worker merely busy waits for one inside the door's first read (500 ms) and gets its
verdict; only past that does it get the allowed-not-evaluated answer, which leaves a line in the fail-open log."""

from __future__ import annotations

import concurrent.futures
import json
import sys
import threading
import time
import types
from pathlib import Path

import pytest

from coordinator_core import _engine_landing
from coordinator_core.warm import hook_http, server, telemetry

_OP = "hooks.preuse_bash_dispatch"
_DOOR_FIRST_READ_SECS = 0.5
_CALLS = 8


def _direct(n: int, session: str = "s-busy") -> dict:
    return {"jsonrpc": "2.0", "id": n, "method": _OP, "params": {"payload": {"hook_event_name": "PostToolUse", "session_id": session}}}


def _from_door(n: int, session: str = "s-door") -> dict:
    stdin = json.dumps({"hook_event_name": "PostToolUse", "session_id": session})
    return {"jsonrpc": "2.0", "id": n, "method": "invoke.from_argv",
            "params": {"entrypoint": "hook-run", "argv": [_OP], "stdin": stdin}}


@pytest.fixture
def lane(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    ran: list = []

    def _body(msg, _caller):
        ran.append(msg["id"])
        return {"jsonrpc": "2.0", "id": msg["id"], "result": {"ran": True}}

    monkeypatch.setattr(server, "_pool_dispatch_worker_body", _body)
    monkeypatch.setattr(_engine_landing, "_import_identity", None, raising=False)
    monkeypatch.setattr(server, "_journal_landed", lambda *_a, **_k: None)
    monkeypatch.setattr(telemetry, "flush_requests", lambda *_a, **_k: None)
    ctx = server._ServerContext(name="p", sid="s", version_state=None, engine_root=tmp_path)
    ctx._claim_dir = tmp_path / "claims"
    ctx._claim_dir.mkdir()
    ctx._guard_pool = concurrent.futures.ThreadPoolExecutor(max_workers=server._guard_pool_workers())
    monkeypatch.setattr(ctx, "_start_guard_standby", lambda *_a, **_k: None)
    ctx._pool_dispatch(_direct(-1))  # the first call of a process pays its imports; a real worker prewarms them
    ran.clear()
    try:
        yield ctx, ran, home / "state" / "door-fail-open.log"
    finally:
        ctx._guard_pool.shutdown(wait=True, cancel_futures=True)


def _hold_every_worker(ctx, secs: float, count: "int | None" = None) -> None:
    """Occupy the guard workers the way running hook ops do: a gate slot and a tracked future each."""
    gate = ctx._guard_gate()
    for i in range(server._guard_pool_workers() if count is None else count):
        assert gate.acquire(False, 0.0, False, True) is not None
        future = ctx._guard_pool.submit(time.sleep, secs)
        future.add_done_callback(lambda _f: gate.release(False, True))
        ctx._track_pool_task(future, _OP, f"k{i}", guard=True)


def _together(ctx, frames: list) -> list:
    start = threading.Barrier(len(frames))

    def one(frame: dict) -> tuple:
        start.wait(10)
        began = time.monotonic()
        return ctx._pool_dispatch(frame), time.monotonic() - began

    with concurrent.futures.ThreadPoolExecutor(len(frames)) as callers:
        return list(callers.map(one, frames))


def _log_lines(log: Path, count: int) -> list:
    end = time.monotonic() + 10
    while time.monotonic() < end:
        lines = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
        if len(lines) >= count:
            return lines
        time.sleep(0.02)
    raise AssertionError(f"fewer than {count} lines in {log}")


@pytest.mark.parametrize("frame", [_direct, _from_door])
def test_five_workers_busy_for_60_ms_still_answer_eight_calls_at_once(lane, frame) -> None:
    ctx, ran, log = lane
    assert server._guard_pool_workers() == 5
    _hold_every_worker(ctx, 0.06)
    answers = _together(ctx, [frame(n) for n in range(_CALLS)])
    assert [reply["result"] for reply, _took in answers] == [{"ran": True}] * _CALLS
    assert max(took for _reply, took in answers) < _DOOR_FIRST_READ_SECS
    assert sorted(ran) == list(range(_CALLS))
    assert not log.exists()


@pytest.mark.parametrize("frame, session, leg", [(_direct, "s-busy", "hook-http"), (_from_door, "s-door", "guard-wait")])
def test_workers_held_past_the_deadline_answer_as_before_within_it_and_leave_a_line_each(lane, frame, session, leg) -> None:
    ctx, ran, log = lane
    _hold_every_worker(ctx, 1.5)
    answers = _together(ctx, [frame(n) for n in range(_CALLS)])
    for reply, took in answers:
        assert "every guard worker is held" in json.dumps(reply)
        assert "allowed, not evaluated" in json.dumps(reply)
        assert took < _DOOR_FIRST_READ_SECS, took
    assert ran == [], "a refused call took a worker"
    lines = _log_lines(log, _CALLS)
    assert len(lines) == _CALLS
    for line in lines:
        assert f" op={_OP} " in line and f" leg={leg} " in line and f"session={session} " in line
        assert f"({_OP} (" in line and " ms, 5 workers" in line
        assert int(line.split("waited ")[1].split(" ms")[0]) >= 150


def test_a_holder_that_came_through_the_door_is_named_by_its_op(lane, monkeypatch) -> None:
    ctx, _ran, _log = lane
    seen: list = []

    def _body(msg, _caller):
        seen.append([op for op, _age in ctx._guard_current_holders()])
        return {"jsonrpc": "2.0", "id": msg["id"], "result": {"ran": True}}

    monkeypatch.setattr(server, "_pool_dispatch_worker_body", _body)
    monkeypatch.setattr(server, "_pool_dispatch_worker", lambda *args: (time.sleep(0.1), _body(args[0], None))[1])
    ctx._pool_dispatch(_from_door(1))
    assert seen == [[_OP]]


def test_a_refused_call_never_runs_later(lane) -> None:
    ctx, ran, _log = lane
    _hold_every_worker(ctx, 0.7)
    assert "every guard worker is held" in json.dumps(ctx._pool_dispatch(_direct(1)))
    time.sleep(0.6)
    assert ctx._pool_dispatch(_direct(2))["result"] == {"ran": True}
    assert ran == [2] and ctx._guard_gate()._free == server._guard_pool_workers()


def test_time_spent_on_the_connection_queue_counts_against_the_wait(lane) -> None:
    ctx, _ran, _log = lane
    _hold_every_worker(ctx, 1.0)
    server._REQUEST_STAMP.value = (time.time() - 0.3, time.time(), 0)
    try:
        began = time.monotonic()
        reply = ctx._pool_dispatch(_direct(1))
        took = time.monotonic() - began
    finally:
        server._REQUEST_STAMP.value = None
    assert "every guard worker is held" in json.dumps(reply) and took < 0.25, took


def test_a_caller_that_left_while_waiting_takes_no_worker(lane, monkeypatch) -> None:
    ctx, ran, log = lane
    monkeypatch.setattr(server, "_caller_gone", lambda _io: True)
    _hold_every_worker(ctx, 0.1)
    ctx._pool_dispatch(_direct(1))
    end = time.monotonic() + 10
    while ctx._guard_gate()._free < server._guard_pool_workers() and time.monotonic() < end:
        time.sleep(0.02)
    assert ran == [] and ctx._guard_gate()._free == server._guard_pool_workers()
    line = _log_lines(log, 1)[0]
    assert "its caller left after" in line and "every guard worker is held" not in line


def _overdue(ctx, release: threading.Event) -> None:
    """One worker held past its op's deadline: its gate slot is free again while the worker still runs."""
    future = ctx._guard_pool.submit(release.wait, 30)
    ctx._track_pool_task(future, _OP, None, guard=True)


def test_one_freed_worker_goes_to_one_waiter(lane, monkeypatch) -> None:
    ctx, ran, _log = lane
    release, freed, running = threading.Event(), threading.Event(), threading.Event()
    for _ in range(server._guard_pool_workers() - 1):
        _overdue(ctx, release)
    _overdue(ctx, freed)

    def _body(msg, _caller):
        ran.append(msg["id"])
        running.set()
        release.wait(30)
        return {"jsonrpc": "2.0", "id": msg["id"], "result": {"ran": True}}

    monkeypatch.setattr(server, "_pool_dispatch_worker_body", _body)
    submitted: list = []
    real = ctx._guard_pool.submit

    def _slow_submit(*args, **named):  # long enough for every waiter to look before the first is counted as running
        submitted.append(args)
        time.sleep(0.2)
        return real(*args, **named)

    monkeypatch.setattr(ctx._guard_pool, "submit", _slow_submit)
    monkeypatch.setattr(server, "_GUARD_HOOK_SLOT_WAIT_SECS", 1.0)
    timer = threading.Timer(0.2, freed.set)
    timer.start()
    try:
        with concurrent.futures.ThreadPoolExecutor(4) as callers:
            began = time.monotonic()
            calls = [callers.submit(ctx._pool_dispatch, _direct(n)) for n in range(4)]
            assert running.wait(10)
            done, _left = concurrent.futures.wait(calls, timeout=10, return_when=concurrent.futures.FIRST_COMPLETED)
            while len(done) < 3 and time.monotonic() - began < 10:
                done, _left = concurrent.futures.wait(calls, timeout=0.05)
            took = time.monotonic() - began
            assert len(submitted) == 1 and len(ran) == 1
            assert len(done) == 3 and took < 2.0, took
            assert all("every guard worker is held" in json.dumps(call.result()) for call in done)
            release.set()
            assert [call.result(10)["result"] for call in calls if call not in done] == [{"ran": True}]
    finally:
        timer.cancel()
        freed.set()
        release.set()
    assert not ctx._guard_reserved


def test_a_reservation_whose_thread_never_returns_runs_out(lane) -> None:
    ctx, _ran, _log = lane
    now = time.monotonic()
    for _ in range(server._guard_pool_workers()):
        assert ctx._reserve_idle_guard_worker(now, 0.05) is not None
    assert ctx._reserve_idle_guard_worker(now, 0.05) is None
    time.sleep(0.06)
    assert ctx._reserve_idle_guard_worker(now, 0.05) is not None


def test_the_wait_and_a_usual_guard_run_fit_the_doors_first_read() -> None:
    assert 0 < server._GUARD_HOOK_SLOT_WAIT_SECS <= _DOOR_FIRST_READ_SECS - server._GUARD_USUAL_RUN_SECS


def test_the_probe_sees_the_connection_being_served(lane, monkeypatch) -> None:
    ctx, _ran, _log = lane
    io, seen = object(), []
    ctx.version_state = types.SimpleNamespace(server_sha="x")
    monkeypatch.setattr(server, "_handle_connection", lambda _io, **_k: seen.append(server._REQUEST_IO.value))
    ctx._serve_queued(io, (time.time(), 0), lane="guard")
    assert seen == [io] and server._REQUEST_IO.value is None


def test_a_line_break_in_the_event_name_or_op_forges_no_log_line(lane) -> None:
    _ctx, _ran, log = lane
    hook_http.record_failure("Stop\nts=1 session=forged", hook_http.CAUSE_SATURATED, "d", "s", "op\r\nts=2 x", "guard-wait")
    lines = _log_lines(log, 1)
    assert len(lines) == 1 and " session=forged" not in lines[0] and " event=Stopts=1session=forged " in lines[0]


def test_a_free_worker_is_used_without_asking_for_the_caller(lane, monkeypatch) -> None:
    ctx, _ran, _log = lane
    monkeypatch.setattr(server, "_caller_gone", lambda _io: pytest.fail("probed"))
    _hold_every_worker(ctx, 0.5, count=server._guard_pool_workers() - 1)
    assert ctx._pool_dispatch(_direct(1))["result"] == {"ran": True}


@pytest.mark.skipif(sys.platform != "win32", reason="named pipes")
def test_a_closed_pipe_reads_as_gone_and_an_open_or_unknown_one_does_not() -> None:
    import _winapi

    class IO:
        pass

    read, write = _winapi.CreatePipe(None, 0)
    io = IO()
    io._pipe_handle = read
    assert not server._caller_gone(io) and not server._caller_gone(object()) and not server._caller_gone(None)
    _winapi.CloseHandle(write)
    assert server._caller_gone(io)
    _winapi.CloseHandle(read)


@pytest.mark.skipif(sys.platform == "win32", reason="unix sockets")
def test_a_closed_socket_reads_as_gone_and_a_half_closed_one_does_not() -> None:
    import socket

    class IO:
        pass

    here, there = socket.socketpair()
    io = IO()
    io._select_fd = here.fileno()
    there.shutdown(socket.SHUT_WR)
    assert not server._caller_gone(io)
    there.close()
    assert server._caller_gone(io)
    here.close()
