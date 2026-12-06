"""Tests for the deadline-free turn liveness wait."""
import asyncio
import inspect
import os
import sys
from pathlib import Path

BIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BIN))

from _unimatrix import turn_liveness  # noqa: E402
from _unimatrix.turn_liveness import await_until_dead  # noqa: E402


def run(coro):
    return asyncio.run(coro)


def test_returns_reply_while_alive():
    replies = iter([None, None, "hi"])
    assert run(await_until_dead(lambda: next(replies), lambda: True, interval=0)) == "hi"


def test_reply_written_just_before_exit_is_not_lost():
    state = {"dead": False}
    calls = {"n": 0}

    def check():
        calls["n"] += 1
        return "late" if state["dead"] else None

    def alive():
        state["dead"] = True
        return False

    assert run(await_until_dead(check, alive, interval=0)) == "late"
    assert calls["n"] == 2


def test_dead_without_reply_returns_none():
    assert run(await_until_dead(lambda: None, lambda: False, interval=0)) is None
    assert run(await_until_dead(lambda: "", lambda: False, interval=0)) is None


def test_keeps_waiting_while_alive_past_any_fixed_deadline():
    n = {"i": 0}

    def alive():
        n["i"] += 1
        return n["i"] < 50

    assert run(await_until_dead(lambda: None, alive, interval=0)) is None
    assert n["i"] == 50


def test_no_timeout_parameter():
    assert list(inspect.signature(await_until_dead).parameters) == ["check_ready", "is_alive", "interval"]


def test_pid_probe_is_proc_pid_alive():
    from _unimatrix import proc
    assert turn_liveness.pid_alive is proc.pid_alive
    assert run(await_until_dead(lambda: None, lambda: turn_liveness.pid_alive(os.getpid()) and False, interval=0)) is None
    assert turn_liveness.pid_alive(os.getpid()) is True
