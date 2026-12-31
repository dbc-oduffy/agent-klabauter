"""At saturation a mutating or wrapped heavy op queues at the gate for a bounded time, then gets the
determinate refusal; one hung op never recycles the pool; a recycle spares a holder that is not hung."""

from __future__ import annotations

import concurrent.futures
import threading
import time
from concurrent.futures import Future
from types import SimpleNamespace

import pytest

from coordinator_core import ipc
from coordinator_core.warm import server

COMMIT = "ceremony.commit_v2"
READ = "review.reverify"


class _ManualPool:
    def __init__(self) -> None:
        self.submitted: list = []

    def submit(self, fn, msg, *a, **k):
        fut: concurrent.futures.Future = concurrent.futures.Future()
        self.submitted.append(fut)
        return fut


class _DonePool(_ManualPool):
    def submit(self, fn, msg, *a, **k):
        fut = super().submit(fn, msg, *a, **k)
        fut.set_result({"jsonrpc": "2.0", "id": msg.get("id"), "result": {}})
        return fut


def _ctx(tmp_path, pool, holders):
    ctx = server._ServerContext.__new__(server._ServerContext)
    ctx._pool_outstanding = server.InFlightCounter()
    ctx._dispatch_pool = pool
    ctx._dispatch_pool_lock = threading.Lock()
    ctx._claim_dir = tmp_path / "claims"
    ctx._claim_dir.mkdir()
    ctx._worker_stderr_dir = tmp_path / "stderr"
    ctx._classify_stalled_holders = lambda: (list(holders), [])
    return ctx


def _msg(method, argv=None):
    if argv is not None:
        return {"jsonrpc": "2.0", "id": 3, "method": "invoke.from_argv", "params": {"argv": argv}}
    return {"jsonrpc": "2.0", "id": 3, "method": method, "params": {}}


def _phase(out):
    return ((out.get("error") or {}).get("data") or {}).get("diagnosis", {}).get("phase")


def _setup(monkeypatch, size, secs=5.0):
    monkeypatch.setattr(server, "DISPATCH_PROCESS_POOL_SIZE", size)
    monkeypatch.setattr(server, "_POOL_RESULT_DEADLINE_SECS", secs)
    monkeypatch.setattr(ipc, "mutation_read_deadline_for", lambda method, msg=None: secs)
    monkeypatch.setattr(server, "_op_may_mutate", lambda method: method == COMMIT)


def _wait_for(pred, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.01)
    return False


@pytest.mark.deliberate_wall_clock(reason="queueing is a wait bound: the request parks on the gate until a slot frees")
@pytest.mark.parametrize("msg", [_msg(COMMIT), _msg(READ), _msg("invoke.from_argv", [READ, "x"])])
def test_one_hung_holder_at_size_one_queues_every_heavy_op_until_the_holder_ends(tmp_path, monkeypatch, msg):
    _setup(monkeypatch, 1)
    pool = _ManualPool()
    ctx = _ctx(tmp_path, pool, ["review.prep"])
    gate = ctx._admission_gate()
    assert gate.acquire(True, 1.0) == 0.0
    replies: list = []
    waiter = threading.Thread(target=lambda: replies.append(ctx._pool_dispatch_untimed(msg)))
    waiter.start()
    try:
        time.sleep(0.3)
        assert waiter.is_alive(), f"refused without waiting: {replies}"
        assert pool.submitted == []
        gate.release()
        assert _wait_for(lambda: len(pool.submitted) == 1)
    finally:
        for fut in pool.submitted:
            if not fut.done():
                fut.set_result({})
        waiter.join(5)
    assert replies and _phase(replies[0]) != "saturated"


@pytest.mark.deliberate_wall_clock(reason="bound expiry is a wait")
def test_the_queue_bound_expires_to_the_saturated_refusal_naming_the_holder(tmp_path, monkeypatch):
    _setup(monkeypatch, 1)
    monkeypatch.setattr(server, "_SATURATION_QUEUE_SECS", 0.2)
    pool = _ManualPool()
    ctx = _ctx(tmp_path, pool, ["review.prep"])
    gate = ctx._admission_gate()
    assert gate.acquire(True, 1.0) == 0.0
    t0 = time.monotonic()
    try:
        out = ctx._pool_dispatch_untimed(_msg(COMMIT))
    finally:
        gate.release()
    assert time.monotonic() - t0 < 2.0
    assert out["error"]["code"] == ipc.POOL_NOT_STARTED_ERROR
    assert _phase(out) == "saturated"
    assert "review.prep" in out["error"]["message"]
    assert pool.submitted == []


@pytest.mark.deliberate_wall_clock(reason="both slots are held; the read must be refused, not queued")
def test_two_holders_refuse_a_read_at_once_but_still_queue_a_commit(tmp_path, monkeypatch):
    _setup(monkeypatch, 2)
    monkeypatch.setattr(server, "_SATURATION_QUEUE_SECS", 0.1)
    ctx = _ctx(tmp_path, _ManualPool(), ["review.prep", "plan.match_candidates"])
    gate = ctx._admission_gate()
    assert gate.acquire(True, 1.0) == 0.0 and gate.acquire(True, 1.0) == 0.0
    t0 = time.monotonic()
    read = ctx._pool_dispatch_untimed(_msg(READ))
    assert time.monotonic() - t0 < 0.1
    assert _phase(read) == "saturated"
    commit = ctx._pool_dispatch_untimed(_msg(COMMIT))
    assert time.monotonic() - t0 >= 0.1
    assert _phase(commit) == "saturated"


def test_one_hung_holder_at_size_one_never_recycles_the_pool(tmp_path, monkeypatch):
    _setup(monkeypatch, 1)
    ctx = _ctx(tmp_path, _DonePool(), ["review.prep"])
    recycled: list = []
    ctx._recycle_stalled_pool = lambda *a, **k: recycled.append((a, k))
    for _ in range(3):
        ctx._pool_dispatch_untimed(_msg(COMMIT))
    assert recycled == []


def test_a_hung_holder_past_its_own_deadline_recycles_with_the_spare_check(tmp_path, monkeypatch):
    _setup(monkeypatch, 1)
    monkeypatch.setattr(server, "STALL_DUMP_SECS", 0.05)
    pool = _DonePool()
    ctx = _ctx(tmp_path, pool, [])
    del ctx.__dict__["_classify_stalled_holders"]
    ctx.__dict__["_pool_tasks"] = {Future(): ("review.prep", time.monotonic() - 100, None, None)}
    recycled: list = []
    ctx._recycle_stalled_pool = lambda *a, **k: recycled.append((a, k))
    for _ in range(2):
        ctx._pool_dispatch_untimed(_msg(READ))
    assert len(recycled) == 1
    assert recycled[0][1] == {"spare_unless_all_stalled": True}


def test_a_recycle_for_one_overdue_holder_spares_a_neighbour_that_is_not_hung(monkeypatch):
    pool = object()
    hung, young = Future(), Future()
    retired: list = []
    ctx = SimpleNamespace(
        _dispatch_pool=pool,
        _dispatch_pool_lock=threading.Lock(),
        _pool_tasks={hung: ("review.prep", 0, None, None), young: ("commit", time.monotonic(), None, None)},
        _admission_gate=lambda: SimpleNamespace(note_recycle=lambda: None),
        _write_recycle_line=lambda *_: None,
    )
    monkeypatch.setattr(server, "_dispatch_pool_size", lambda: 4)
    monkeypatch.setattr(server.pool_retire, "retire_pool", lambda pool, **_: retired.append(pool))

    server._ServerContext._recycle_stalled_pool(ctx, pool, ["review.prep"], spare_unless_all_stalled=True)

    assert ctx._dispatch_pool is pool
    assert not retired
