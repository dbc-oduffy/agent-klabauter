"""Pending peer deliveries: finding them, classifying a result that carries them, and settling the fire record."""
from __future__ import annotations

import json

import pytest

from coordinator_core.ops.workflow_fire import headless, intended_stop, peer_delivery

RUN = "run-20260101T000000-aaaaaa"
ENTRY = {"recipient": "machine-a", "msg_id": "24984e0ab993"}
RESULT = {"run_id": RUN, "delivery_pending": [ENTRY]}


def _record(*messages, state="exited", **extra):
    base = {"state": state, "outcome": "handed_over", "exit_code": 0, "outcome_basis": "handed over, delivery pending",
            "peer_delivery": {"state": "pending", "messages": [
                {"recipient": r, "msg_id": m, "state": s, "evidence": None, "settled_at": None} for r, m, s in messages]}}
    base.update(extra)
    return base


def _verdicts(table):
    def verdict(key):
        got = table[key]
        if isinstance(got, Exception):
            raise got
        return got, {"state": "x", "route": "codex", "evidence": f"ev-{key}", "detail": {}}
    return verdict


def test_pending_deliveries_reads_own_and_nested_children_and_drops_idless():
    result = {"delivery_pending": [ENTRY, {"recipient": "x"}, {"recipient": "y", "msg_id": "  "}],
              "runs": [{"delivery_pending": [{"recipient": "a", "msg_id": "m2"}]}],
              "launchers": [{"status": "ok", "result": {"runs": [{"result": {"delivery_pending": [{"recipient": "b", "msg_id": "m3"}]}}]}}]}
    assert [e["msg_id"] for e in peer_delivery.pending_deliveries(result)] == ["24984e0ab993", "m2", "m3"]
    assert peer_delivery.pending_deliveries({"runs": "no"}) == []
    assert peer_delivery.pending_deliveries(None) == []


def test_open_record_is_pending_per_message_and_whole_and_none_without_entries():
    record = peer_delivery.open_record(RESULT)
    assert record["state"] == "pending"
    assert record["messages"] == [{"recipient": "machine-a", "msg_id": "24984e0ab993", "state": "pending",
                                   "evidence": None, "settled_at": None}]
    assert peer_delivery.open_record({"delivery_pending": []}) is None


def test_classify_a_delivery_pending_result_is_handed_over_naming_each_id():
    result = {"delivery_pending": [ENTRY, {"recipient": "other", "msg_id": "m2"}]}
    outcome, reason, kind = intended_stop.classify(result)
    assert (outcome, kind) == ("handed_over", "delivery_pending")
    assert "machine-a (message 24984e0ab993)" in reason and "other (message m2)" in reason
    assert "unimatrix-send.py --status 24984e0ab993" in reason and "unimatrix-send.py --status m2" in reason
    assert reason.startswith("handed over, delivery pending: ")


def test_classify_halted_by_wins_over_delivery_pending():
    assert intended_stop.classify({"delivery_pending": [ENTRY],
                                   "halted_by": {"halted": "refusal", "reason": "x"}}) is None


def test_classify_a_fan_is_handed_over_only_when_every_child_is_pending():
    pending = {"runs": [{"delivery_pending": [ENTRY]}, {"result": {"delivery_pending": [{"recipient": "b", "msg_id": "m2"}]}}]}
    assert intended_stop.classify(pending)[0] == "handed_over"
    mixed = {"runs": [{"delivery_pending": [ENTRY]}, {"run_id": "r2"}]}
    assert intended_stop.classify(mixed) is None
    halted_child = {"runs": [{"delivery_pending": [ENTRY]}, {"halted_by": {"halted": "refusal"}}]}
    assert intended_stop.classify(halted_child) is None
    nested = {"launchers": [{"status": "ok", "result": {"delivery_pending": [ENTRY]}}]}
    assert intended_stop.classify(nested)[0] == "handed_over"


def test_classify_without_pending_or_halt_is_none():
    assert intended_stop.classify({"run_id": RUN}) is None
    assert intended_stop.classify({"delivery_pending": [{"recipient": "x"}]}) is None


def test_settle_delivered_stamps_and_leaves_outcome_alone():
    record = _record(("machine-a", "m1", "pending"))
    out = peer_delivery.settle(record, _verdicts({"m1": "delivered"}))
    assert out["peer_delivery"]["state"] == "delivered"
    message = out["peer_delivery"]["messages"][0]
    assert message["state"] == "delivered" and message["evidence"] == "ev-m1" and message["settled_at"]
    assert (out["outcome"], out["exit_code"], out["outcome_basis"]) == ("handed_over", 0, "handed over, delivery pending")
    assert record["peer_delivery"]["state"] == "pending"


def test_settle_lost_fails_the_fire_with_exit_one_and_names_the_message():
    out = peer_delivery.settle(_record(("machine-a", "m1", "pending")), _verdicts({"m1": "lost"}))
    assert out["peer_delivery"]["state"] == "lost"
    assert (out["outcome"], out["exit_code"]) == ("failed", 1)
    assert out["outcome_basis"].startswith("peer message m1 to machine-a was not delivered: ")


def test_settle_mixed_is_lost_and_still_pending_stays_the_same_object():
    out = peer_delivery.settle(_record(("a", "m1", "pending"), ("b", "m2", "pending")),
                               _verdicts({"m1": "delivered", "m2": "lost"}))
    assert out["peer_delivery"]["state"] == "lost" and out["outcome"] == "failed"
    pending = _record(("a", "m1", "pending"), ("b", "m2", "pending"))
    partial = peer_delivery.settle(pending, _verdicts({"m1": "delivered", "m2": "pending"}))
    assert partial["peer_delivery"]["state"] == "pending"
    assert [m["state"] for m in partial["peer_delivery"]["messages"]] == ["delivered", "pending"]
    assert partial["outcome"] == "handed_over"
    assert peer_delivery.settle(pending, _verdicts({"m1": "pending", "m2": "pending"})) is pending


def test_settle_a_raising_lookup_leaves_the_message_pending():
    record = _record(("a", "m1", "pending"))
    assert peer_delivery.settle(record, _verdicts({"m1": RuntimeError("boom")})) is record


def test_settle_does_not_recheck_a_settled_message_and_ignores_records_without_peer_delivery():
    record = _record(("a", "m1", "delivered"), ("b", "m2", "pending"))
    record["peer_delivery"]["state"] = "pending"
    out = peer_delivery.settle(record, _verdicts({"m2": "delivered"}))
    assert out["peer_delivery"]["state"] == "delivered"
    bare = {"state": "exited"}
    assert peer_delivery.settle(bare, _verdicts({})) is bare


def test_owed_is_true_only_for_an_exited_record_with_pending_delivery():
    assert peer_delivery.owed(_record(("a", "m1", "pending")))
    assert not peer_delivery.owed(_record(("a", "m1", "pending"), state="running"))
    settled = _record(("a", "m1", "delivered"))
    settled["peer_delivery"]["state"] = "delivered"
    assert not peer_delivery.owed(settled)
    assert not peer_delivery.owed({"state": "exited"})


@pytest.mark.parametrize("executor", ["headless", "claude"])
def test_refresh_persists_a_settled_record_and_skips_an_unchanged_one(tmp_path, monkeypatch, executor):
    path = tmp_path / "fire.json"
    path.write_text(json.dumps(_record(("machine-a", "m1", "pending"), executor=executor)))
    saved = []
    monkeypatch.setattr(headless, "_save_record", lambda p, r: saved.append(("headless", r)))
    from coordinator_core.ops.workflow_fire import fire
    monkeypatch.setattr(fire, "_write_record", lambda p, r: saved.append(("fire", r)) or r)
    monkeypatch.setattr(peer_delivery, "_verdict", _verdicts({"m1": "pending"}))
    peer_delivery.refresh(path)
    assert saved == []
    monkeypatch.setattr(peer_delivery, "_verdict", _verdicts({"m1": "delivered"}))
    out = peer_delivery.refresh(path)
    assert out["peer_delivery"]["state"] == "delivered"
    assert [which for which, _ in saved] == ["headless" if executor == "headless" else "fire"]
