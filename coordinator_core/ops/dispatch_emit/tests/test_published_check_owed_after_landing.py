"""The published_check post-commit act: a not_met item remaining only on it reads post_commit, is
not close-dischargeable, and is listed by post_commit_owed."""

from __future__ import annotations

from coordinator_core.ops.dispatch_emit import requirements_ledger as rl


def _verdict(remaining):
    return {"items": [{"id": "R1", "status": "not_met", "remaining": remaining}]}


def test_act_normalizes_to_post_commit():
    item = rl.normalize_verdict(_verdict(["published_check"]))["items"][0]
    assert item["status"] == "post_commit"
    assert item["post_commit_acts"] == ["published_check"]


def test_act_is_not_close_dischargeable():
    item = rl.normalize_verdict(_verdict(["published_check"]))["items"][0]
    assert rl.PUBLISHED_CHECK_ACT in rl.POST_COMMIT_ACTS
    assert rl.PUBLISHED_CHECK_ACT not in rl.CLOSE_DISCHARGED_ACTS
    assert rl.close_dischargeable(item) is False


def test_act_is_owed_with_sha():
    owed = rl.post_commit_owed(_verdict(["published_check"]), "abc123")
    assert owed == [{"id": "R1", "acts": ["published_check"], "sha": "abc123"}]


def test_act_owed_even_when_lifecycle_discharged():
    owed = rl.post_commit_owed(
        _verdict(["plan_implemented", "published_check"]), "abc123", discharged=["plan_implemented"]
    )
    assert owed == [{"id": "R1", "acts": ["published_check"], "sha": "abc123"}]


def test_unknown_act_still_refused():
    item = rl.normalize_verdict(_verdict(["bogus_act"]))["items"][0]
    assert item["status"] == "not_met"


def test_record_published_checks_writes_one_owed_row_per_act_item(tmp_path):
    from coordinator_core.ops.dispatch_emit import land_run, owed_leg_queue

    verdict = {"items": [
        {"id": "R1", "status": "not_met", "remaining": ["published_check"], "evidence": "ev"},
        {"id": "R2", "status": "met", "evidence": "x"},
    ]}
    paths = land_run.record_published_checks(tmp_path, "run-1", "docs/plans/p.md", verdict)
    assert [p.name for p in paths] == ["run-1--R1-published-check.yaml"]
    (row,) = owed_leg_queue.open_owed_legs(tmp_path)
    assert (row["id"], row["reason"], row["detail"]) == ("R1-published-check", "published-entry-check", "ev")


def test_record_published_checks_never_raises_on_a_shapeless_verdict(tmp_path):
    from coordinator_core.ops.dispatch_emit import land_run

    assert land_run.record_published_checks(tmp_path, "run-1", None, None) == []
    assert land_run.record_published_checks(tmp_path, "run-1", None, {"items": "x"}) == []
