"""A late result of a timed-out mutation stays readable, and a poll naming another
engine never reads `not_received` (contract § 3a pinned retention, § 9 `expect_engine`)."""

from __future__ import annotations

import os

import pytest

from coordinator_core.warm import dispatch_ack
from coordinator_core.warm.dispatch_ack import AckStore


def _admit_stamp(store: AckStore, result: dict) -> str:
    key = dispatch_ack.mint_key()
    assert store.admit(key, "ceremony.scoped_git_commit")
    store.stamp(key, dispatch_ack.OUTCOME_RESULT, result=result)
    return key


@pytest.mark.parametrize(
    "further, journaled, state",
    [
        (dispatch_ack.DEFAULT_CAPACITY - 1, False, dispatch_ack.STATE_FINISHED),
        (dispatch_ack.DEFAULT_CAPACITY + 10, True, dispatch_ack.STATE_FINISHED),
        (dispatch_ack.DEFAULT_CAPACITY + 10, False, dispatch_ack.STATE_UNKNOWABLE),
    ],
    ids=["within-capacity", "beyond-with-journal", "beyond-without-journal"],
)
def test_an_unread_result_is_kept_within_capacity_or_by_the_journal(tmp_path, further, journaled, state):
    store = AckStore(journal_dir=tmp_path if journaled else None)
    key = _admit_stamp(store, {"committed": True, "sha": "abc"})
    for _ in range(further):
        assert store.admit(dispatch_ack.mint_key(), "m")
    status = store.status(key)
    assert status["state"] == state
    if state == dispatch_ack.STATE_FINISHED:
        assert status["result"] == {"committed": True, "sha": "abc"}
    else:
        assert status["reason"] == dispatch_ack.REASON_EXPIRED


def test_read_result_is_evictable_again():
    store = AckStore(capacity=3)
    key = _admit_stamp(store, {"a": 1})
    assert store.status(key)["state"] == dispatch_ack.STATE_FINISHED
    for _ in range(5):
        store.admit(dispatch_ack.mint_key(), "m")
    assert key not in store._records


# Within capacity an unjournaled unread result stays resident past RESULT_RETAIN_COUNT, so the oldest
# still reads its result with no result_dropped (contract § 3 "Pinned until read").
def test_unjournaled_unread_results_stay_resident_past_the_retain_count():
    store = AckStore()
    keys = [_admit_stamp(store, {"n": i}) for i in range(dispatch_ack.RESULT_RETAIN_COUNT + 1)]
    oldest = store.status(keys[0])
    assert oldest["state"] == dispatch_ack.STATE_FINISHED
    assert oldest["result"] == {"n": 0}
    assert "result_dropped" not in oldest
    assert store.status(keys[-1])["result"] == {"n": dispatch_ack.RESULT_RETAIN_COUNT}


def test_result_lru_evicts_a_read_result_before_an_unread_one():
    store = AckStore()
    read_key = _admit_stamp(store, {"r": 0})
    store.status(read_key)
    unread = [_admit_stamp(store, {"u": i}) for i in range(dispatch_ack.RESULT_RETAIN_COUNT)]
    assert "result" in store.status(unread[0])


def test_foreign_engine_poll_is_unknowable_and_leaves_no_tombstone():
    store = AckStore()
    key = dispatch_ack.mint_key()
    status = store.status(key, {"pid": os.getpid() + 1})
    assert status == {"state": dispatch_ack.STATE_UNKNOWABLE, "reason": dispatch_ack.REASON_FOREIGN_ENGINE}
    assert key not in store._records
    assert store.status(key)["state"] == dispatch_ack.STATE_NOT_RECEIVED


def test_foreign_boot_ns_is_foreign_and_wait_agrees():
    store = AckStore()
    key = dispatch_ack.mint_key()
    claim = {"pid": os.getpid(), "boot_ns": store.boot_ns + 1}
    assert store.wait(key, 0, claim)["reason"] == dispatch_ack.REASON_FOREIGN_ENGINE


def test_matching_or_absent_expect_engine_keeps_not_received():
    store = AckStore()
    assert store.status(dispatch_ack.mint_key(), {"pid": os.getpid(), "boot_ns": store.boot_ns})[
        "state"
    ] == dispatch_ack.STATE_NOT_RECEIVED
    assert store.status(dispatch_ack.mint_key(), {})["state"] == dispatch_ack.STATE_NOT_RECEIVED
    assert store.status(dispatch_ack.mint_key(), "junk")["state"] == dispatch_ack.STATE_NOT_RECEIVED


def test_server_poll_passes_expect_engine_and_reconcile_route_names_this_engine():
    from coordinator_core.warm import server

    key = dispatch_ack.mint_key()
    foreign = server._store_poll({"key": key, "expect_engine": {"pid": os.getpid() + 1}})
    assert foreign["reason"] == dispatch_ack.REASON_FOREIGN_ENGINE
    assert server._store_poll({"key": key})["state"] == dispatch_ack.STATE_NOT_RECEIVED

    envelope = server._with_reconcile_route({"error": {"code": -32004}}, "123-456")
    data = envelope["error"]["data"]
    assert data["engine_pid"] == os.getpid()
    assert f'"expect_engine":{{"pid":{os.getpid()},' in data["reconcile_command"]


_LATE_OPS = ["dispatch.land_run", "research.close"]


@pytest.mark.parametrize("op", _LATE_OPS)
def test_a_late_result_of_a_budget_overrun_op_is_journaled_and_survives_a_restart(tmp_path, op):
    from coordinator_core.warm import server

    claims = str(tmp_path / "claims")
    journal = dispatch_ack.journal_dir_beside(claims)
    key = dispatch_ack.mint_key()
    server._journal_landed({"method": op}, claims, key, {"result": {"landed": True, "sha": "abc123"}})

    journaled = dispatch_ack.read_outcome(journal, key)
    assert journaled["state"] == dispatch_ack.STATE_FINISHED
    assert journaled["result"] == {"landed": True, "sha": "abc123"}

    fresh = AckStore(journal_dir=journal)
    status = fresh.status(key)
    assert status["state"] == dispatch_ack.STATE_FINISHED
    assert status["result"] == {"landed": True, "sha": "abc123"}


@pytest.mark.parametrize("op", _LATE_OPS)
def test_a_late_error_is_journaled_as_error_and_an_unjournaled_key_never_reads_finished(tmp_path, op):
    from coordinator_core.warm import server

    claims = str(tmp_path / "claims")
    journal = dispatch_ack.journal_dir_beside(claims)
    key = dispatch_ack.mint_key()
    server._journal_landed({"method": op}, claims, key, {"error": {"code": -32000, "message": "boom"}})
    journaled = dispatch_ack.read_outcome(journal, key)
    assert journaled["outcome"] == dispatch_ack.OUTCOME_ERROR
    assert journaled["failure_text"] == "boom"

    other = dispatch_ack.mint_key()
    assert dispatch_ack.read_outcome(journal, other) is None
    assert AckStore(journal_dir=journal).status(other)["state"] != dispatch_ack.STATE_FINISHED


@pytest.mark.parametrize("op", _LATE_OPS)
def test_the_budget_timeout_message_names_the_key_and_the_poll(op):
    from coordinator_core import ipc
    from coordinator_core.warm import client

    key = dispatch_ack.mint_key()
    message = ipc._timeout_error_envelope(op, 30.0, 1, dispatch_key=key)["error"]["message"]
    assert client._poll_command_for(key) in message
    assert "may have COMPLETED" in message
    assert "warm.request_status" not in ipc._timeout_error_envelope(op, 30.0, 1)["error"]["message"]


@pytest.mark.parametrize("op", _LATE_OPS)
def test_a_server_minted_timeout_reply_gains_the_poll_for_the_clients_key(op):
    from coordinator_core import ipc
    from coordinator_core.warm import client

    key = dispatch_ack.mint_key()
    server_reply = ipc._timeout_error_envelope(op, 30.0, 1)
    out = client._with_reconcile_poll(server_reply, key)
    assert client._poll_command_for(key) in out["error"]["message"]
    assert out["error"]["data"]["dispatch_key"] == key
    assert client._with_reconcile_poll(out, key) == out
    assert "warm.request_status" not in server_reply["error"]["message"]


def test_a_non_indeterminate_reply_gains_no_poll():
    from coordinator_core.warm import client

    key = dispatch_ack.mint_key()
    ok = {"jsonrpc": "2.0", "id": 1, "result": {"x": 1}}
    err = {"jsonrpc": "2.0", "id": 1, "error": {"code": -32603, "message": "boom"}}
    assert client._with_reconcile_poll(ok, key) == ok
    assert client._with_reconcile_poll(err, key) == err
    assert client._with_reconcile_poll(client._indeterminate_envelope({"id": 1, "method": "x"}, "d"), None)["error"]["code"] == client.WARM_DISPATCH_INDETERMINATE


@pytest.mark.parametrize("op", _LATE_OPS)
def test_a_journaled_late_outcome_op_gets_the_poll_not_the_rerun_text(op):
    from coordinator_core.warm import client

    assert client._indeterminate_text_for(op) is client._LATE_OUTCOME_INDETERMINATE_MESSAGE
    assert client._indeterminate_text_for("some.unknown_op") is client._MUTATION_INDETERMINATE_MESSAGE


def test_foreign_claim_does_not_hide_a_key_this_engine_holds():
    store = AckStore()
    key = _admit_stamp(store, {"ok": True})
    status = store.status(key, {"pid": os.getpid() + 1})
    assert status["state"] == dispatch_ack.STATE_FINISHED
