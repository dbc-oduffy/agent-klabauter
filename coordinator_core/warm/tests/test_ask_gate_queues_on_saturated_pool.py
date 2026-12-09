"""A saturated pool queues dispatch.ask_gate on the admission gate and, on an expired wait, replies the not-started code."""

from __future__ import annotations

import concurrent.futures
import threading
import time

import pytest

from coordinator_core import ipc
from coordinator_core.warm import server

ASK_GATE = "dispatch.ask_gate"
OTHER_HEAVY = "review.reverify"


class _ManualPool:
    def __init__(self) -> None:
        self.submitted: list = []

    def submit(self, fn, msg, *a, **k):
        fut: concurrent.futures.Future = concurrent.futures.Future()
        self.submitted.append(fut)
        return fut


def _ctx(tmp_path, pool):
    ctx = server._ServerContext.__new__(server._ServerContext)
    ctx._pool_outstanding = server.InFlightCounter()
    ctx._dispatch_pool = pool
    ctx._dispatch_pool_lock = threading.Lock()
    ctx._claim_dir = tmp_path / "claims"
    ctx._claim_dir.mkdir()
    ctx._worker_stderr_dir = tmp_path / "stderr"
    ctx._classify_stalled_holders = lambda: (["invoke.from_argv"], [])
    return ctx


def _msg(method):
    return {"jsonrpc": "2.0", "id": 7, "method": method, "params": {}}


def _phase(out):
    return ((out.get("error") or {}).get("data") or {}).get("diagnosis", {}).get("phase")


def _wait_for(pred, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.01)
    return False


def _deadlines(monkeypatch, secs):
    monkeypatch.setattr(server, "DISPATCH_PROCESS_POOL_SIZE", 1)
    monkeypatch.setattr(server, "_POOL_RESULT_DEADLINE_SECS", secs)
    monkeypatch.setattr(ipc, "mutation_read_deadline_for", lambda method, msg=None: secs)
    monkeypatch.setattr(server, "_op_may_mutate", lambda method: True)


def test_the_not_started_code_is_minus_32010() -> None:
    assert ipc.POOL_NOT_STARTED_ERROR == -32010


@pytest.mark.deliberate_wall_clock(reason="queueing is a wait bound: the request must stay parked on the gate until a slot frees")
def test_ask_gate_waits_for_a_slot_on_a_saturated_pool_and_runs_when_one_frees(tmp_path, monkeypatch):
    _deadlines(monkeypatch, 5.0)
    pool = _ManualPool()
    ctx = _ctx(tmp_path, pool)
    gate = ctx._admission_gate()
    assert gate.acquire(True, 1.0) == 0.0
    replies: list = []
    waiter = threading.Thread(target=lambda: replies.append(ctx._pool_dispatch_untimed(_msg(ASK_GATE))))
    waiter.start()
    try:
        time.sleep(0.3)
        assert waiter.is_alive(), f"ask_gate was answered without waiting: {replies}"
        assert pool.submitted == []

        gate.release()
        assert _wait_for(lambda: len(pool.submitted) == 1)
    finally:
        for fut in pool.submitted:
            if not fut.done():
                fut.set_result({})
        waiter.join(5)
    assert replies and _phase(replies[0]) != "saturated"


@pytest.mark.deliberate_wall_clock(reason="deadline bound: an unstarted wait expires inside the request's own deadline")
def test_ask_gate_whose_wait_expires_unstarted_replies_the_not_started_code(tmp_path, monkeypatch):
    _deadlines(monkeypatch, 0.3)
    pool = _ManualPool()
    ctx = _ctx(tmp_path, pool)
    gate = ctx._admission_gate()
    assert gate.acquire(True, 1.0) == 0.0
    try:
        out = ctx._pool_dispatch_untimed(_msg(ASK_GATE))
    finally:
        gate.release()

    assert out["error"]["code"] == ipc.POOL_NOT_STARTED_ERROR
    assert _phase(out) == "queued"
    assert pool.submitted == []


def test_another_heavy_op_on_a_saturated_pool_is_still_refused_without_waiting(tmp_path, monkeypatch):
    _deadlines(monkeypatch, 5.0)
    monkeypatch.setattr(server, "_op_may_mutate", lambda method: False)
    pool = _ManualPool()
    ctx = _ctx(tmp_path, pool)
    ctx._classify_stalled_holders = lambda: (["invoke.from_argv", "invoke.from_argv"], [])

    out = ctx._pool_dispatch_untimed(_msg(OTHER_HEAVY))

    assert _phase(out) == "saturated"
    assert pool.submitted == []
