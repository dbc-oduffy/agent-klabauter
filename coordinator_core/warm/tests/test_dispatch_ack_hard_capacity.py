"""`AckStore` capacity is a hard bound: a store full of unread, unjournaled records still admits
every fresh frame (contract § 5), through `POST /hook` on the warm supervisor too."""

from __future__ import annotations

import itertools
import threading
import time

import pytest

from coordinator_core.warm import dispatch_ack, server
from coordinator_core.warm.dispatch_ack import AckStore
from coordinator_core.warm.tests.test_supervisor_hook_serves_real_guard import _bind_handler, _post

_CAPACITY = 8


@pytest.fixture
def fine_clock(monkeypatch):
    """A clock that ticks on every read, as Linux and macOS do; Windows' ~15 ms tick otherwise
    hides whether the low-water mark moved past a frame still waiting to be admitted."""
    ticks = itertools.count(dispatch_ack._strict_monotonic_ns() + 1)
    monkeypatch.setattr(dispatch_ack.time, "monotonic_ns", lambda: next(ticks))


def _admit_stamp(store: AckStore, key: str | None = None) -> str:
    key = key or dispatch_ack.mint_key()
    assert store.admit(key, "ceremony.commit_v2")
    store.stamp(key, dispatch_ack.OUTCOME_RESULT, result={"ok": True})
    return key


def test_unread_unjournaled_records_never_exceed_capacity():
    store = AckStore(capacity=_CAPACITY)
    keys = []
    for _ in range(_CAPACITY * 3):
        keys.append(_admit_stamp(store))
        assert len(store._records) <= _CAPACITY
    assert list(store._records) == keys[-_CAPACITY:]
    assert set(store._pinned) <= set(store._records)
    assert set(store._results) <= set(store._records)
    assert store._results_bytes == sum(size for _, size in store._results.values())


def test_full_store_admits_a_frame_minted_before_a_later_admitted_one(fine_clock):
    store = AckStore(capacity=_CAPACITY)
    for _ in range(_CAPACITY + 1):
        _admit_stamp(store)
    slow = dispatch_ack.mint_key()
    _admit_stamp(store)
    assert store.admit(slow, "ceremony.commit_v2")


def test_replay_is_refused_resident_or_evicted_when_the_clock_does_not_tick(monkeypatch):
    frozen = time.monotonic_ns()
    monkeypatch.setattr(dispatch_ack.time, "monotonic_ns", lambda: frozen)
    store = AckStore(capacity=_CAPACITY)
    keys = [_admit_stamp(store) for _ in range(_CAPACITY * 2)]
    assert keys[0] not in store._records and keys[-1] in store._records
    for key in keys:
        assert store.admit(key, "ceremony.commit_v2") is False
    assert store.status(keys[0]) == {
        "state": dispatch_ack.STATE_UNKNOWABLE,
        "reason": dispatch_ack.REASON_EXPIRED,
    }


def test_an_unread_result_evicted_by_capacity_reads_back_from_the_journal(tmp_path):
    store = AckStore(capacity=_CAPACITY, journal_dir=tmp_path)
    keys = [_admit_stamp(store) for _ in range(_CAPACITY * 2)]
    assert keys[0] not in store._records
    status = store.status(keys[0])
    assert status["state"] == dispatch_ack.STATE_FINISHED
    assert status["result"] == {"ok": True}


def _keyed_deny_dispatch(msg, *, caller=None, isolated=False, dispatch_key=None):
    """A deny verdict, stamped as the default `server._run_dispatch` stamps: the finished,
    never-polled record is what fills the store."""
    response = {
        "jsonrpc": "2.0",
        "id": msg.get("id"),
        "result": {"permissionDecision": "deny", "permissionDecisionReason": "guard ran"},
    }
    assert dispatch_key is not None
    server._stamp_dispatch_outcome(dispatch_key, response)
    return response


def test_hook_posts_past_capacity_all_get_the_guard_verdict(tmp_path, monkeypatch, fine_clock):
    """One frame is held between its key mint and its admit while another is served."""
    store = AckStore(capacity=_CAPACITY)
    monkeypatch.setattr(server, "_ack_store", store)
    real_mint = dispatch_ack.mint_key
    minted, release, hold = threading.Event(), threading.Event(), threading.Event()

    def _mint(pid=None):
        key = real_mint(pid)
        if hold.is_set():
            hold.clear()
            minted.set()
            release.wait(10)
        return key

    monkeypatch.setattr(dispatch_ack, "mint_key", _mint)
    event = {"hook_event_name": "PreToolUse", "tool_name": "Bash"}
    bodies = []
    httpd, port = _bind_handler(tmp_path, dispatch=_keyed_deny_dispatch)

    def _send() -> None:
        bodies.append(_post(port, event, timeout=20.0)[1])

    try:
        for _ in range(_CAPACITY * 3):
            _send()
        hold.set()
        slow = threading.Thread(target=_send)
        slow.start()
        assert minted.wait(10)
        _send()
        release.set()
        slow.join(20)
    finally:
        release.set()
        httpd.shutdown()

    assert len(bodies) == _CAPACITY * 3 + 2
    assert len(store._records) == _CAPACITY
    for body in bodies:
        assert body.get("hookSpecificOutput", {}).get("permissionDecision") == "deny", body
