"""Overdue guard questions alone never restart the engine; a server that can neither replace its held guard
workers nor answer itself still does.

The guard pool is a stand-in whose workers take every question and never answer. Commands are question text;
nothing runs them.
"""

from __future__ import annotations

import concurrent.futures
import json
import threading
import time
from pathlib import Path

import pytest

from coordinator_core.warm import dispatch_ack, hang_restart, server

_BUDGET_SECS = 1.0
_WAIT_SECS = 60.0


class _HeldPool(concurrent.futures.ProcessPoolExecutor):
    """Its workers boot at once, then hold every question for good. No process is started."""

    def __init__(self) -> None:
        self._processes: dict = {}

    def submit(self, fn, *_args, **_kwargs) -> concurrent.futures.Future:
        future: concurrent.futures.Future = concurrent.futures.Future()
        future.set_running_or_notify_cancel()
        if fn is server._prewarm_noop:
            future.set_result(None)
        return future

    def shutdown(self, *_args, **_kwargs) -> None:
        pass


def _question() -> dict:
    payload = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "ls"},
               "session_id": "overdue", "cwd": str(Path.cwd())}
    params = {"entrypoint": "hook-run", "argv": ["hooks.dispatch_event"], "stdin": json.dumps(payload), "cwd": str(Path.cwd())}
    return {"jsonrpc": "2.0", "id": 1, "method": "invoke.from_argv", "params": params}


@pytest.fixture
def engine(tmp_path, monkeypatch):
    """A server context whose guard workers never answer; `exits` holds each restart it asked for."""
    exits: list = []
    monkeypatch.setattr(hang_restart, "exit_server", exits.append)
    monkeypatch.setattr(hang_restart, "progressed_within", lambda *_a: False)
    monkeypatch.setattr(hang_restart, "_warming", lambda *_a: False)
    monkeypatch.setattr(hang_restart, "_box_io_saturated", lambda *_a: False)
    monkeypatch.setattr(hang_restart, "_stall_marks", {})
    monkeypatch.setattr(server, "_is_io_wait", lambda *_a: False)
    monkeypatch.setattr(server.breadcrumb, "svc_dir", lambda _root: tmp_path / "svc")
    monkeypatch.setattr(server, "_HOOK_LANE_BUDGET_SECS", _BUDGET_SECS)
    monkeypatch.setattr(server, "_ANSWER_HERE_SECS", 5.0)
    if hasattr(server, "_StartMarks"):
        monkeypatch.setattr(server._StartMarks, "withdraw", lambda *_a: False)
    ctx = server._ServerContext.__new__(server._ServerContext)
    ctx.engine_root = tmp_path
    ctx._dispatch_pool, ctx._guard_pool = None, _HeldPool()
    ctx._dispatch_pool_lock, ctx._guard_pool_lock = threading.Lock(), threading.Lock()
    ctx._pool_outstanding = server.InFlightCounter()
    ctx._stall_dir = tmp_path / "svc" / "stall-dumps"
    ctx._stall_dir.mkdir(parents=True)
    monkeypatch.setattr(ctx, "_build_guard_pool", lambda standby=False: _HeldPool())
    ctx.exits = exits
    return ctx


def _ask_together(ctx, count: int) -> list:
    replies: list = []
    threads = [threading.Thread(target=lambda: replies.append(ctx._pool_dispatch(_question(), dispatch_key=dispatch_ack.mint_key()))) for _ in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(_WAIT_SECS)
    return replies


def _overdue_records(ctx) -> int:
    return len(list(Path(ctx._stall_dir).glob("*overdue-*.txt")))


def _answers(msg, **_kwargs) -> dict:
    return {"jsonrpc": "2.0", "id": msg.get("id"), "result": {"here": True}}


def _cannot(_msg, **_kwargs) -> dict:
    raise RuntimeError("no answer here")


def test_eight_overdue_questions_with_a_working_replacement_do_not_restart(engine, monkeypatch) -> None:
    monkeypatch.setattr(server, "_run_dispatch", _answers)
    for _ in range(2):
        _ask_together(engine, server._guard_pool_workers())
        assert engine._guard_standby_ready.wait(_WAIT_SECS), "the replacement never booted"

    assert _overdue_records(engine) >= hang_restart.HANG_DUMP_THRESHOLD
    assert engine.exits == []


@pytest.mark.parametrize("answers_itself", [False, True])
def test_without_a_replacement_only_an_unanswered_question_restarts(engine, monkeypatch, answers_itself) -> None:
    def _no_pool(standby=False):
        raise OSError("no process to be had")

    monkeypatch.setattr(server, "_run_dispatch", _answers if answers_itself else _cannot)
    monkeypatch.setattr(engine, "_build_guard_pool", _no_pool)
    _ask_together(engine, server._guard_pool_workers())
    assert engine.exits == [], "the held workers alone restarted it"

    _ask_together(engine, hang_restart.HANG_DUMP_THRESHOLD)

    assert bool(engine.exits) is not answers_itself


def test_a_worker_names_its_overdue_question_in_the_record(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(server, "_WORKER_STALL_DIR", tmp_path)
    monkeypatch.setattr(server, "_is_io_wait", lambda *_a: False)
    monkeypatch.setattr(server, "_op_blocked_on_read", lambda *_a: False)

    def _until_recorded(*_a) -> dict:
        deadline = time.monotonic() + _WAIT_SECS
        while not list(tmp_path.glob("*.txt")) and time.monotonic() < deadline:
            time.sleep(0.02)
        return {}

    monkeypatch.setattr(server, "_pool_dispatch_worker_body", _until_recorded)
    server._pool_dispatch_worker(_question(), None, None, None, 0.05)

    [record] = tmp_path.glob("*.txt")
    assert record.read_text(encoding="utf-8").startswith("stall-class: guard-question\n")


def test_an_unanswered_question_counts_only_while_nothing_else_is_answered(engine) -> None:
    noted: list = []
    engine._guard_boot_failed = True
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(server, "_note_stall_in_memory", noted.append)
        engine._answered_here_at = 5.0
        engine._note_question_unanswered(4.0)
        assert not noted
        engine._note_question_unanswered(6.0)
        engine._guard_boot_failed = False
        engine._note_question_unanswered(6.0)
    assert len(noted) == 1


def test_other_overdue_records_still_restart(tmp_path) -> None:
    stall = tmp_path / "svc" / "stall-dumps"
    stall.mkdir(parents=True)
    now, exits = time.time(), []
    stamp = time.strftime(hang_restart._STAMP_FMT, time.gmtime(now))
    for i in range(hang_restart.HANG_DUMP_THRESHOLD):
        (stall / f"{stamp}-q{i}.txt").write_text(f"{hang_restart.GUARD_QUESTION_HEADER}\n", encoding="utf-8")
    assert hang_restart.maybe_restart(stall, server_pid=7, now=now, exit_fn=exits.append) is None
    for i in range(hang_restart.HANG_DUMP_THRESHOLD):
        (stall / f"{stamp}-o{i}.txt").write_text("stub\n", encoding="utf-8")
    assert hang_restart.maybe_restart(stall, server_pid=7, now=now, exit_fn=exits.append) == "restart"
    assert exits == [7]
