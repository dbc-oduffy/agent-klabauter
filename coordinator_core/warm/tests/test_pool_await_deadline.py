"""Every pool await carries a deadline and a typed outcome.

The pool stand-in is a worker that never answers (a process whose pipe the feeder cannot drain
is the same observable: its future never resolves). The accept thread must come back inside the
caller's deadline with a typed envelope, never hold past it.
"""

from __future__ import annotations

import concurrent.futures
import threading
import time

import pytest

from coordinator_core.warm import server

_DEADLINE_SECS = 0.2
_HOOK_BUDGET_SECS = 0.2
_JOIN_CEILING_SECS = 5.0


class _NeverReadsPool:
    """`submit` returns a RUNNING future no one resolves: a worker that never reads its pipe."""

    def __init__(self) -> None:
        self.futures: list = []

    def submit(self, *_a, **_k):
        fut: concurrent.futures.Future = concurrent.futures.Future()
        fut.set_running_or_notify_cancel()
        self.futures.append(fut)
        return fut

    def shutdown(self, *_a, **_k) -> None:
        pass


def _ctx(monkeypatch: pytest.MonkeyPatch, pool: _NeverReadsPool, *, guard: bool):
    ctx = server._ServerContext.__new__(server._ServerContext)
    ctx._dispatch_pool_lock = threading.Lock()
    ctx._pool_outstanding = server.InFlightCounter()
    monkeypatch.setattr(ctx, "_ensure_dispatch_pool", lambda: pool, raising=False)
    if guard:
        ctx._guard_pool_lock = threading.Lock()
        ctx._guard_pool = pool
        monkeypatch.setattr(ctx, "_ensure_guard_pool", lambda: pool, raising=False)
    monkeypatch.setattr(server, "_POOL_RESULT_DEADLINE_SECS", _DEADLINE_SECS)
    monkeypatch.setattr(server, "_HOOK_LANE_BUDGET_SECS", _HOOK_BUDGET_SECS)
    return ctx


def _dispatch_on_thread(ctx, msg: dict):
    box: dict = {}

    def _run() -> None:
        t0 = time.monotonic()
        try:
            box["out"] = ctx._pool_dispatch(msg)
        except BaseException as exc:  # noqa: BLE001 -- the test reports it
            box["exc"] = exc
        box["elapsed"] = time.monotonic() - t0

    thread = threading.Thread(target=_run, daemon=True)
    thread.start()
    thread.join(_JOIN_CEILING_SECS)
    return thread, box


def _hook_frame() -> dict:
    return {
        "jsonrpc": "2.0",
        "id": 11,
        "method": "hooks.preuse_bash_dispatch",
        "params": {},
    }


def _commit_frame() -> dict:
    return {"jsonrpc": "2.0", "id": 12, "method": "ceremony.commit_v2", "params": {}}


@pytest.mark.parametrize(
    ("frame", "guard"),
    [(_hook_frame(), True), (_commit_frame(), False)],
    ids=["guard", "commit_v2"],
)
def test_a_never_reading_worker_gets_a_typed_outcome_inside_the_deadline(
    monkeypatch: pytest.MonkeyPatch, frame: dict, guard: bool
) -> None:
    pool = _NeverReadsPool()
    thread, box = _dispatch_on_thread(_ctx(monkeypatch, pool, guard=guard), frame)

    assert not thread.is_alive(), "the accept thread stayed blocked past the deadline"
    assert "exc" not in box, box.get("exc")
    out = box["out"]
    assert out["id"] == frame["id"]
    assert box["elapsed"] < _DEADLINE_SECS + 2.0
    assert "error" in out or "result" in out
    assert pool.futures, "premise: the call reached the pool"


def test_commit_v2_deadline_is_indeterminate_not_a_retry_safe_claim(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.warm.client import WARM_DISPATCH_INDETERMINATE

    pool = _NeverReadsPool()
    thread, box = _dispatch_on_thread(_ctx(monkeypatch, pool, guard=False), _commit_frame())

    assert not thread.is_alive()
    assert box["out"]["error"]["code"] == WARM_DISPATCH_INDETERMINATE


@pytest.mark.deliberate_wall_clock(reason="the worker hangs; the deadline must end the wait")
def test_pool_dispatch_untimed_returns_the_typed_indeterminate_outcome_for_a_mutating_op(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from coordinator_core.warm.client import WARM_DISPATCH_INDETERMINATE

    ctx = _ctx(monkeypatch, _NeverReadsPool(), guard=False)
    box: dict = {}

    def _run() -> None:
        box["out"] = ctx._pool_dispatch_untimed(_commit_frame())

    thread = threading.Thread(target=_run, daemon=True)
    t0 = time.monotonic()
    thread.start()
    thread.join(_JOIN_CEILING_SECS)

    assert not thread.is_alive()
    assert time.monotonic() - t0 < _DEADLINE_SECS + 2.0
    assert box["out"]["error"]["code"] == WARM_DISPATCH_INDETERMINATE


@pytest.mark.deliberate_wall_clock(reason="the result never comes; the ceiling must end the wait")
@pytest.mark.parametrize("bad", [None, float("inf"), float("nan"), 10_000.0])
def test_await_pool_result_clamps_an_untimed_wait_to_the_ceiling(
    monkeypatch: pytest.MonkeyPatch, bad
) -> None:
    monkeypatch.setattr(server, "_POOL_RESULT_DEADLINE_SECS", 0.1)
    fut: concurrent.futures.Future = concurrent.futures.Future()
    t0 = time.monotonic()
    with pytest.raises(concurrent.futures.TimeoutError):
        server._await_pool_result(fut, bad, None)  # type: ignore[arg-type]
    assert time.monotonic() - t0 < 2.0


@pytest.mark.deliberate_wall_clock(reason="the result never comes; the wait must end")
def test_await_pool_result_expiry_is_bounded_with_and_without_a_drive_root(tmp_path) -> None:
    for root in (None, tmp_path):
        fut: concurrent.futures.Future = concurrent.futures.Future()
        t0 = time.monotonic()
        with pytest.raises(concurrent.futures.TimeoutError):
            server._await_pool_result(fut, 0.1, root)
        assert time.monotonic() - t0 < 2.0


def test_await_pool_result_returns_a_resolved_result() -> None:
    fut: concurrent.futures.Future = concurrent.futures.Future()
    fut.set_result({"ok": True})
    assert server._await_pool_result(fut, 1.0, None) == {"ok": True}
