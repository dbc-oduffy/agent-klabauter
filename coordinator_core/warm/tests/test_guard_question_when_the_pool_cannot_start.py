"""A guard question gets its answer when no guard pool can be built or started, and a pool that takes long to
start its processes spends the caller's budget, not time on top of it. Commands are question text; nothing runs them."""

from __future__ import annotations

import concurrent.futures
import json
import threading
import time
from pathlib import Path

import pytest

from coordinator_core.warm import server


class _Pool:
    """Stands in for a guard pool: `submit` calls `act`, then hands back a future no worker ever takes."""

    def __init__(self, act) -> None:
        self._act = act

    def submit(self, *_args, **_kwargs) -> concurrent.futures.Future:
        self._act()
        return concurrent.futures.Future()

    def shutdown(self, **_kwargs) -> None:
        pass


def _no_process() -> None:
    raise OSError("no process to be had")


def _question() -> dict:
    payload = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "git reset --hard"},
               "session_id": "no-pool", "cwd": str(Path.cwd())}
    params = {"entrypoint": "hook-run", "argv": ["hooks.dispatch_event"], "stdin": json.dumps(payload), "cwd": str(Path.cwd())}
    return {"jsonrpc": "2.0", "id": 1, "method": "invoke.from_argv", "params": params}


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    monkeypatch.setattr(server.breadcrumb, "svc_dir", lambda _root: tmp_path / "svc")
    context = server._ServerContext.__new__(server._ServerContext)
    context.engine_root = tmp_path
    context._dispatch_pool = context._guard_pool = None
    context._dispatch_pool_lock, context._guard_pool_lock = threading.Lock(), threading.Lock()
    context._pool_outstanding = server.InFlightCounter()
    monkeypatch.setattr(context, "_heal_lost_pool", lambda *_a: None)
    return context


def _answers(msg, **_kwargs) -> dict:
    return {"jsonrpc": "2.0", "id": msg.get("id"), "result": {"here": True}}


@pytest.mark.parametrize("fails_at", ["build", "submit"])
def test_a_pool_that_cannot_start_still_leaves_an_answer(ctx, monkeypatch, fails_at) -> None:
    monkeypatch.setattr(server, "_run_dispatch", _answers)
    if fails_at == "build":
        monkeypatch.setattr(ctx, "_build_guard_pool", lambda **_k: _no_process())
    else:
        ctx._guard_pool = _Pool(_no_process)

    out = ctx._pool_dispatch(_question())

    assert json.loads(out["result"]["stdout"]) == {"here": True}, out


@pytest.mark.deliberate_wall_clock(reason="the workers do not start; the caller's budget must end the wait")
def test_starting_the_workers_is_paid_from_the_callers_budget(ctx, monkeypatch) -> None:
    budget, release = server._hook_lane_budget_secs("hooks.dispatch_event"), threading.Event()
    ctx._guard_pool = _Pool(lambda: time.sleep(budget / 2))
    monkeypatch.setattr(server, "_run_dispatch", lambda *_a, **_k: release.wait(4 * budget))
    began = time.monotonic()
    try:
        ctx._pool_dispatch(_question())
        took = time.monotonic() - began
    finally:
        release.set()

    assert took < budget + 0.5, took
