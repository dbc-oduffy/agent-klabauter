"""A review-wave slot an op-relay carried never ran a review, so its fabricated verdict is not an owed finding;
a real reviewer's unreadable sidecar still is."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit.terminal_commit_review import review_owed_findings

# The reply wf_7f82b612-1c9 / wf_fe838366-e95 journals record for a dispatch.test_leg relay that errored.
RELAY_REPLY = {
    "sidecar_path": "none", "agent_type": "op-relay", "verdict": "REQUIRES_CHANGES", "findings": 1,
    "rebuild_recommended": False, "em_may_think_differently": [],
}


def _review(*reviews):
    return {
        "wave_sidecar_paths": [r["sidecar_path"] for r in reviews if r.get("sidecar_path")],
        "wave_reviews": list(reviews),
    }


@pytest.mark.parametrize("agent_type", ["op-relay", "coordinator:op-relay", "coordinator:git-commit-agent"])
def test_relay_slot_with_no_sidecar_owes_nothing(tmp_path, agent_type) -> None:
    review = _review({**RELAY_REPLY, "agent_type": agent_type})
    assert review_owed_findings(tmp_path, review) is None


def test_relay_slot_with_no_sidecar_path_at_all_owes_nothing(tmp_path) -> None:
    reply = {k: v for k, v in RELAY_REPLY.items() if k != "sidecar_path"}
    assert review_owed_findings(tmp_path, _review(reply)) is None


def test_real_reviewer_unreadable_sidecar_still_owes(tmp_path) -> None:
    review = _review({**RELAY_REPLY, "agent_type": "coordinator:code-reviewer", "sidecar_path": "gone.md"})
    assert "gone.md:sidecar-unreadable" in review_owed_findings(tmp_path, review)


def test_real_reviewer_sidecar_named_none_still_owes(tmp_path) -> None:
    review = _review({**RELAY_REPLY, "agent_type": "coordinator:code-reviewer"})
    assert "none:sidecar-unreadable" in review_owed_findings(tmp_path, review)


def test_relay_slot_beside_a_real_unreadable_reviewer_leaves_only_the_reviewer(tmp_path) -> None:
    review = _review(RELAY_REPLY, {**RELAY_REPLY, "agent_type": "coordinator:reviewer", "sidecar_path": "gone.md"})
    owed = review_owed_findings(tmp_path, review)
    assert "gone.md:sidecar-unreadable" in owed and "none:" not in owed
