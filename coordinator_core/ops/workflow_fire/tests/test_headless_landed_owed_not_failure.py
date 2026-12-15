"""A wake digest whose commit landed with only EM-owed rows open is not a failed fire."""
from __future__ import annotations

from coordinator_core.ops.workflow_fire import headless

RUN = "ask-20261215T062032-9a4cff"


def _digest(**over):
    base = {
        "run_id": RUN,
        "commit": {"committed": True, "sha": "a9dfd715a17c"},
        "owed": [{"id": "C1", "reason": "em-performed"}],
        "incomplete": ["C1"],
        "blocked": [],
        "withheld": [],
        "next_action": {"kind": "revise_and_refire"},
    }
    base.update(over)
    return base


def test_a_landed_digest_with_only_em_owed_rows_is_not_a_failure():
    assert headless._result_failure(_digest()) is None


def test_no_commit_still_fails():
    assert "requires revise_and_refire" in headless._result_failure(_digest(commit={"committed": False}))


def test_a_non_owed_incomplete_row_still_fails():
    assert "requires" in headless._result_failure(_digest(incomplete=["C1", "C2"]))


def test_blocked_or_withheld_still_fails():
    assert "requires" in headless._result_failure(_digest(blocked=["C3"]))
    assert "requires" in headless._result_failure(_digest(withheld=["x.py"]))
