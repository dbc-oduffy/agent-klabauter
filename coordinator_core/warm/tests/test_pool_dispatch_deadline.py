
from __future__ import annotations

import concurrent.futures
import threading

import pytest

from coordinator_core.warm import server


class _Future:

    def __init__(self, *, cancellable: bool) -> None:
        self._cancellable = cancellable
        self.cancel_called = False
        self.result_timeout = "not called"

    def result(self, timeout=None):
        self.result_timeout = timeout
        raise concurrent.futures.TimeoutError()

    def cancel(self) -> bool:
        self.cancel_called = True
        return self._cancellable

    def add_done_callback(self, fn):
        pass


class _Pool:
    def __init__(self, future) -> None:
        self.future = future

    def submit(self, *_a, **_k):
        return self.future


def _ctx_with(future, monkeypatch):
    ctx = server._ServerContext.__new__(server._ServerContext)
    ctx._dispatch_pool_lock = threading.Lock()
    ctx._pool_outstanding = server.InFlightCounter()
    monkeypatch.setattr(ctx, "_ensure_dispatch_pool", lambda: _Pool(future), raising=False)
    return ctx


def _msg(method):
    return {"jsonrpc": "2.0", "id": 7, "method": method, "params": {}}


def test_the_wait_is_bounded_at_the_clients_mutation_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.warm.client import MUTATION_READ_DEADLINE_SECS

    fut = _Future(cancellable=True)
    _ctx_with(fut, monkeypatch)._pool_dispatch(_msg("ping"))

    assert 0 < fut.result_timeout < MUTATION_READ_DEADLINE_SECS
    assert fut.result_timeout <= server._POOL_RESULT_DEADLINE_SECS
    assert server._POOL_RESULT_DEADLINE_SECS == MUTATION_READ_DEADLINE_SECS


def test_a_task_that_never_started_is_a_determinate_safe_to_rerun(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.warm.client import WARM_DISPATCH_INDETERMINATE

    fut = _Future(cancellable=True)
    out = _ctx_with(fut, monkeypatch)._pool_dispatch(_msg("ceremony.commit_v2"))

    assert fut.cancel_called
    assert out["id"] == 7
    assert out["error"]["code"] != WARM_DISPATCH_INDETERMINATE
    assert out["error"]["code"] == server.POOL_NOT_STARTED_ERROR
    assert "safe to re-run" in out["error"]["message"]
    assert "not started" in out["error"]["message"]


def test_a_compute_only_task_that_never_started_is_the_same_determinate(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.warm.client import WARM_DISPATCH_INDETERMINATE, _op_may_mutate

    assert not _op_may_mutate("ping")
    out = _ctx_with(_Future(cancellable=True), monkeypatch)._pool_dispatch(_msg("ping"))

    assert out["error"]["code"] == server.POOL_NOT_STARTED_ERROR
    assert out["error"]["code"] != WARM_DISPATCH_INDETERMINATE
    assert "safe to re-run" in out["error"]["message"]


def test_a_started_mutation_is_indeterminate(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.warm.client import WARM_DISPATCH_INDETERMINATE

    fut = _Future(cancellable=False)
    out = _ctx_with(fut, monkeypatch)._pool_dispatch(_msg("ceremony.commit_v2"))

    assert fut.cancel_called
    assert out["error"]["code"] == WARM_DISPATCH_INDETERMINATE
    assert "safe to re-run" not in out["error"]["message"]


def test_a_started_read_is_a_plain_error_not_an_indeterminate(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.warm.client import WARM_DISPATCH_INDETERMINATE, _op_may_mutate

    assert not _op_may_mutate("ping"), "premise: ping must classify as compute-only"

    fut = _Future(cancellable=False)
    out = _ctx_with(fut, monkeypatch)._pool_dispatch(_msg("ping"))

    assert out["error"]["code"] != WARM_DISPATCH_INDETERMINATE


def test_the_started_split_is_the_engines_own_not_a_copy(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = {}

    def _spy(method, op_timeout, id_, *, dispatch_key=None):
        seen.update(method=method, op_timeout=op_timeout, id_=id_)
        return {"jsonrpc": "2.0", "id": id_, "error": {"code": -1, "message": "spy"}}

    monkeypatch.setattr(server, "_timeout_error_envelope", _spy)

    fut = _Future(cancellable=False)
    out = _ctx_with(fut, monkeypatch)._pool_dispatch(_msg("queue.append"))

    assert out["error"]["message"] == "spy"
    assert seen == {
        "method": "queue.append",
        "op_timeout": server._POOL_RESULT_DEADLINE_SECS,
        "id_": 7,
    }


@pytest.mark.parametrize("method", ["ceremony.commit_v2", "queue.append", "ping"])
def test_a_started_task_is_never_rerun_in_process(monkeypatch: pytest.MonkeyPatch, method) -> None:

    def _must_not_run(*_a, **_k):  # pragma: no cover -- the assertion is that it never runs
        raise AssertionError("_run_dispatch reached on a deadline expiry")

    monkeypatch.setattr(server, "_run_dispatch", _must_not_run)

    fut = _Future(cancellable=False)
    _ctx_with(fut, monkeypatch)._pool_dispatch(_msg(method))


def test_a_result_inside_the_deadline_is_returned_untouched(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Fast:
        def result(self, timeout=None):
            return {"jsonrpc": "2.0", "id": 7, "result": {"pong": True}}

        def cancel(self):  # pragma: no cover -- must not be reached on a hit
            raise AssertionError("cancel() called on a future that answered")

        def add_done_callback(self, fn):
            pass

    out = _ctx_with(_Fast(), monkeypatch)._pool_dispatch(_msg("ping"))
    assert out == {"jsonrpc": "2.0", "id": 7, "result": {"pong": True}}


def _real_pool_ctx(monkeypatch, pool):
    ctx = server._ServerContext.__new__(server._ServerContext)
    ctx._dispatch_pool_lock = threading.Lock()
    ctx._pool_outstanding = server.InFlightCounter()
    monkeypatch.setattr(ctx, "_ensure_dispatch_pool", lambda: pool, raising=False)
    monkeypatch.setattr(server, "_POOL_RESULT_DEADLINE_SECS", 0.05)
    return ctx


def test_real_future_queued_behind_a_busy_worker_is_not_started(monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    release = threading.Event()
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    try:
        pool.submit(release.wait)
        monkeypatch.setattr(server, "_pool_dispatch_worker", lambda *_a: {"result": "ran"})
        out = _real_pool_ctx(monkeypatch, pool)._pool_dispatch(_msg("ceremony.commit_v2"))
    finally:
        release.set()
        pool.shutdown(wait=True)

    assert "not started" in out["error"]["message"]


def test_real_future_already_running_is_indeterminate_for_a_mutation(monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    from coordinator_core.warm.client import WARM_DISPATCH_INDETERMINATE

    started, release = threading.Event(), threading.Event()

    def _slow_worker(*_a) -> dict[str, str]:
        started.set()
        release.wait()
        return {"result": "ran"}

    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    try:
        monkeypatch.setattr(server, "_pool_dispatch_worker", _slow_worker)
        ctx = _real_pool_ctx(monkeypatch, pool)
        out = ctx._pool_dispatch(_msg("ceremony.commit_v2"))
        assert started.is_set(), "premise: the worker had picked the task up"
    finally:
        release.set()
        pool.shutdown(wait=True)

    assert out["error"]["code"] == WARM_DISPATCH_INDETERMINATE


def test_an_over_budget_handler_finishes_inside_its_callers_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio.constants
    import os
    import time

    from coordinator_core import ipc
    from coordinator_core.warm.caller_context import CallerContext

    caller = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "11111111-1111-4111-8111-111111111111")
    monkeypatch.setattr(ipc, "_engine_stamped_verdict", True)
    monkeypatch.setattr(ipc, "_timeout_for", lambda method, msg=None: 0.05)
    monkeypatch.setattr(asyncio.constants, "THREAD_JOIN_TIMEOUT", 0.01, raising=False)

    seen = []

    def _over_budget(params, repo_root=None):
        time.sleep(0.3)
        seen.append(os.environ.get("COORDINATOR_SESSION_ID"))
        return {}

    monkeypatch.setitem(ipc._REGISTRY, "test.over_budget", _over_budget)
    ctx = CallerContext(
        plugin_root=None, cwd=os.getcwd(), session_id=caller, agent_id=None,
        pid="1", env={"COORDINATOR_SESSION_ID": caller},
    )

    server._pool_dispatch_worker(_msg("test.over_budget"), ctx)

    assert seen == [caller]
