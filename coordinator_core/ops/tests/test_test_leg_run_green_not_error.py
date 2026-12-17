"""A test leg with a green tally is never `status: error`, even when it ran past its budget.

Run: python -m pytest coordinator_core/ops/tests/test_test_leg_run_green_not_error.py -q
"""
from __future__ import annotations

import pytest

from coordinator_core.ops import test_leg_run as tlr
from coordinator_core.ops.dispatch_emit import landing_targeted_tests as ltt


def _over_budget_green(**extra) -> dict:
    return {"status": "error", "status_after": "fail", "tests_run": 691, "tests_failed": 0, "failing": [],
            "failing_detail": [], "over_budget": True, "elapsed_s": 150.0, "budget_s": 150.0, **extra}


def test_green_over_budget_leg_reads_pass_and_keeps_the_budget_facts():
    result = _over_budget_green()
    tlr._normalise_green(result)
    assert result["status"] == "pass"
    assert result["over_budget"] is True
    assert (result["elapsed_s"], result["budget_s"]) == (150.0, 150.0)


@pytest.mark.parametrize("extra", [
    {"tests_run": 0},
    {"tests_failed": 1},
    {"failing": ["a.py::t"]},
    {"new_red": ["a.py::t"]},
    {"unrun_targets": ["b.py"]},
    {"slow_targets": ["c.py"]},
    {ltt.IMPORTER_OVERRUN_KEY: True},
    {ltt.TRIPWIRES_NOT_RUN_KEY: ["t.py"]},
    {tlr.FAILED_BEFORE_DEADLINE_KEY: [{"node_id": "a.py::t", "message": "x"}]},
    {ltt.ZERO_RUN_CAUSE_KEY: ltt.ZERO_RUN_BUDGET},
])
def test_a_leg_with_anything_unproven_stays_an_error(extra):
    result = _over_budget_green(**extra)
    tlr._normalise_green(result)
    assert result["status"] == "error"


def test_a_deadline_that_cut_a_node_mid_run_stays_an_error():
    cut = {"cause": "deadline", "tests_completed": 3, "node_in_progress": "t.py::t", "budget_s": 540.0}
    result = _over_budget_green(timeout=cut)
    tlr._normalise_green(result)
    assert result["status"] == "error"
    between = _over_budget_green(timeout={**cut, "node_in_progress": ""})
    tlr._normalise_green(between)
    assert between["status"] == "pass"


def test_fail_verdict_is_never_promoted():
    result = _over_budget_green(status="fail", tests_failed=2, failing=["a.py::t"])
    tlr._normalise_green(result)
    assert result["status"] == "fail"
