"""A request whose caller withdrew (timeout branch, task started) reads executing with the withdrawn flag, never
`unknowable/abandoned` at once; a late stamp or the handler's end settles it, an overdue one still reads abandoned."""

from __future__ import annotations

import concurrent.futures
import threading

import pytest

from coordinator_core.warm import dispatch_ack, server
from coordinator_core.warm.dispatch_ack import AckStore

pytestmark = [pytest.mark.cadence]

_WITHDRAWN_EXECUTING = {"state": dispatch_ack.STATE_EXECUTING, "withdrawn": True}


def test_withdrawn_record_reads_executing_before_any_bound_elapses() -> None:
    store = AckStore(boot_ns=0, executing_bound=lambda _m: 30.0)
    key = dispatch_ack.mint_key()
    store.admit(key, "ceremony.commit_v2")
    assert store.status(key) == {"state": dispatch_ack.STATE_EXECUTING}
    store.mark_withdrawn(key)
    assert store.status(key) == _WITHDRAWN_EXECUTING


def test_withdrawn_record_past_the_overdue_ceiling_still_reads_abandoned() -> None:
    store = AckStore(boot_ns=0, executing_bound=lambda _m: 0.0)
    key = dispatch_ack.mint_key()
    store.admit(key, "ceremony.commit_v2")
    store.mark_withdrawn(key)
    answer = store.status(key)
    assert answer["state"] == dispatch_ack.STATE_UNKNOWABLE
    assert answer["reason"] == dispatch_ack.OUTCOME_ABANDONED
    assert answer["withdrawn"] is True


def test_withdrawn_commit_whose_handler_stamps_late_reads_committed_with_sha() -> None:
    store = AckStore(boot_ns=0, executing_bound=lambda _m: 30.0)
    key = dispatch_ack.mint_key()
    store.admit(key, "ceremony.commit_v2")
    store.mark_withdrawn(key)
    assert store.status(key)["state"] == dispatch_ack.STATE_EXECUTING
    store.stamp(key, dispatch_ack.OUTCOME_RESULT, result={"sha": "abc123"})
    answer = store.status(key)
    assert answer["state"] == dispatch_ack.STATE_FINISHED
    assert answer["result"] == {"sha": "abc123"}


def test_late_result_and_late_error_still_land_on_a_withdrawn_record() -> None:
    store = AckStore(boot_ns=0)
    ok, bad = dispatch_ack.mint_key(), dispatch_ack.mint_key()
    for key in (ok, bad):
        store.admit(key, "m")
        store.mark_withdrawn(key)
    store.stamp(ok, dispatch_ack.OUTCOME_RESULT, result={"sha": "abc"})
    store.stamp(bad, dispatch_ack.OUTCOME_ERROR, error_code=-32000)
    assert store.status(ok)["state"] == dispatch_ack.STATE_FINISHED
    assert store.status(ok)["result"] == {"sha": "abc"}
    assert store.status(bad)["state"] == dispatch_ack.STATE_FINISHED


def test_unwithdrawn_record_and_non_admitted_keys_are_unaffected() -> None:
    store = AckStore(boot_ns=0)
    live = dispatch_ack.mint_key()
    store.admit(live, "m")
    store.mark_withdrawn(dispatch_ack.mint_key())  # unknown key: no-op, no raise
    assert store.status(live) == {"state": dispatch_ack.STATE_EXECUTING}
    done = dispatch_ack.mint_key()
    store.admit(done, "m")
    store.stamp(done, dispatch_ack.OUTCOME_RESULT, result={"a": 1})
    store.mark_withdrawn(done)
    assert store.status(done)["state"] == dispatch_ack.STATE_FINISHED


def test_wait_returns_at_once_when_the_record_is_withdrawn() -> None:
    store = AckStore(boot_ns=0)
    key = dispatch_ack.mint_key()
    store.admit(key, "m")
    store.mark_withdrawn(key)
    assert store.wait(key, 30.0) == _WITHDRAWN_EXECUTING


_COMMIT_KEY = "1-0-1000100"
_COMMIT_LAND = {
    "kind": "safe_commit",
    "phase": "committing",
    "base": "b" * 40,
    "attempt_id": "att-1",
    "retry_params": {"paths": ["a.py"], "message": "m"},
}


def _withdrawn_commit_store(tmp_path, resolver) -> AckStore:
    dispatch_ack.record_land_intent(tmp_path, _COMMIT_KEY, {**_COMMIT_LAND, "repo_root": str(tmp_path)})
    store = AckStore(boot_ns=1_000_000, journal_dir=str(tmp_path))
    store.set_land_resolver(resolver)
    store.admit(_COMMIT_KEY, "ceremony.commit_v2")
    store.mark_withdrawn(_COMMIT_KEY)
    return store


def test_withdrawn_commit_with_live_handler_reads_executing_inconclusive(tmp_path) -> None:
    calls: list = []
    store = _withdrawn_commit_store(tmp_path, lambda rec: calls.append(rec))
    answer = store.status(_COMMIT_KEY)
    assert answer["state"] == dispatch_ack.STATE_EXECUTING
    assert answer["withdrawn"] is True
    assert answer["land_record"]["verdict"] == "inconclusive"
    assert answer["land_record"]["retry"]["eligible"] is False
    assert calls == []


def test_withdrawn_commit_settles_committed_with_sha_once_the_handler_ends(tmp_path) -> None:
    store = _withdrawn_commit_store(tmp_path, lambda rec: {"verdict": "committed", "sha": "cafe"})
    store.stamp_killing(_COMMIT_KEY, None, lambda: False, writers_ended=lambda: True)
    answer = store.status(_COMMIT_KEY)
    assert answer["state"] == dispatch_ack.STATE_FINISHED
    assert answer["land_record"]["verdict"] == "committed"
    assert answer["land_record"]["sha"] == "cafe"


def test_withdrawn_commit_settles_not_committed_with_retry_once_the_handler_ends(tmp_path) -> None:
    store = _withdrawn_commit_store(tmp_path, lambda rec: {"verdict": "not_committed", "base": "b" * 40})
    store.stamp_killing(_COMMIT_KEY, None, lambda: False, writers_ended=lambda: True)
    land = store.status(_COMMIT_KEY)["land_record"]
    assert land["verdict"] == "not_committed"
    assert land["retry"]["eligible"] is True
    assert land["retry"]["command"].startswith("coordinator-invoke ceremony.commit_v2 ")


def test_withdrawn_commit_never_reads_committed_without_a_sha(tmp_path) -> None:
    store = _withdrawn_commit_store(tmp_path, lambda rec: {"verdict": "committed"})
    store.stamp_killing(_COMMIT_KEY, None, lambda: False, writers_ended=lambda: True)
    assert store.status(_COMMIT_KEY)["land_record"]["verdict"] != "committed"


class _RunningFuture:
    def result(self, timeout=None):
        raise concurrent.futures.TimeoutError()

    def cancel(self) -> bool:
        return False

    def add_done_callback(self, fn):
        pass

    def cancelled(self) -> bool:
        return False


class _Pool:
    def submit(self, *_a, **_k) -> _RunningFuture:
        return _RunningFuture()


def test_server_timeout_branch_withdraws_the_request_and_status_reads_withdrawn_executing(monkeypatch: pytest.MonkeyPatch) -> None:
    store = AckStore(boot_ns=0, executing_bound=lambda _m: 30.0)
    monkeypatch.setattr(server, "_ack_store", store)
    key = dispatch_ack.mint_key()
    store.admit(key, "ceremony.commit_v2")

    ctx = server._ServerContext.__new__(server._ServerContext)
    ctx._dispatch_pool_lock = threading.Lock()
    ctx._pool_outstanding = server.InFlightCounter()
    monkeypatch.setattr(ctx, "_ensure_dispatch_pool", lambda: _Pool(), raising=False)

    out = ctx._pool_dispatch({"jsonrpc": "2.0", "id": 1, "method": "ceremony.commit_v2"}, dispatch_key=key)

    assert "error" in out
    assert store.status(key) == _WITHDRAWN_EXECUTING
    store.stamp(key, dispatch_ack.OUTCOME_RESULT, result={"landed": True})
    assert store.status(key)["state"] == dispatch_ack.STATE_FINISHED


def test_cancel_won_still_reads_not_dispatched(monkeypatch: pytest.MonkeyPatch) -> None:
    store = AckStore(boot_ns=0)
    monkeypatch.setattr(server, "_ack_store", store)
    key = dispatch_ack.mint_key()
    store.admit(key, "ceremony.commit_v2")

    class _Cancellable(_RunningFuture):
        def cancel(self) -> bool:
            return True

    class _P:
        def submit(self, *_a, **_k):
            return _Cancellable()

    ctx = server._ServerContext.__new__(server._ServerContext)
    ctx._dispatch_pool_lock = threading.Lock()
    ctx._pool_outstanding = server.InFlightCounter()
    monkeypatch.setattr(ctx, "_ensure_dispatch_pool", lambda: _P(), raising=False)
    ctx._pool_dispatch({"jsonrpc": "2.0", "id": 1, "method": "ceremony.commit_v2"}, dispatch_key=key)
    assert store.status(key) == {
        "state": dispatch_ack.STATE_NOT_RECEIVED,
        "outcome": dispatch_ack.OUTCOME_NOT_DISPATCHED,
    }
