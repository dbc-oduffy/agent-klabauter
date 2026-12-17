"""The pool intent journals a dispatch.test_leg subject (plan_path, run_base_sha); other ops write none."""

from __future__ import annotations

from coordinator_core.warm import dispatch_ack, server


def _journal_for(tmp_path):
    claims = tmp_path / "svc" / "claims"
    claims.mkdir(parents=True)
    return claims, dispatch_ack.journal_dir_beside(claims)


def test_test_leg_intent_carries_plan_path_and_run_base_sha(tmp_path):
    claims, journal = _journal_for(tmp_path)
    msg = {"id": 7, "params": {"plan_path": "docs/plans/x.md", "run_base_sha": "a" * 40, "other": 1}}

    server._record_pool_intent(str(claims), "key-test-leg", "dispatch.test_leg", str(tmp_path), msg, None)

    intent = dispatch_ack.read_pool_intent(journal, "key-test-leg")
    assert intent is not None
    assert intent["subject"] == {"plan_path": "docs/plans/x.md", "run_base_sha": "a" * 40}


def test_other_op_intent_carries_no_subject(tmp_path):
    claims, journal = _journal_for(tmp_path)
    msg = {"id": 8, "params": {"plan_path": "docs/plans/x.md", "run_base_sha": "a" * 40}}

    server._record_pool_intent(str(claims), "key-other", "dispatch.land", str(tmp_path), msg, None)

    intent = dispatch_ack.read_pool_intent(journal, "key-other")
    assert intent is not None
    assert "subject" not in intent


def test_intent_without_subject_stays_readable_and_non_dict_subject_is_dropped(tmp_path):
    _, journal = _journal_for(tmp_path)

    assert dispatch_ack.record_pool_intent(journal, "k1", "dispatch.land") is True
    assert "subject" not in dispatch_ack.read_pool_intent(journal, "k1")
    assert dispatch_ack.record_pool_intent(journal, "k2", "dispatch.test_leg", subject="nope") is True
    assert "subject" not in dispatch_ack.read_pool_intent(journal, "k2")
    assert dispatch_ack.record_pool_intent(journal, "k3", "dispatch.test_leg", subject={"plan_path": "p"}) is True
    assert dispatch_ack.read_pool_intent(journal, "k3")["subject"] == {"plan_path": "p"}
