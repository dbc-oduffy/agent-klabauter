"""A test leg whose pytest completed no test because a git pack read passed its deadline reports `pack-read-stall`,
never a collection failure or a process error, and is run once more.

Run: python -m pytest coordinator_core/ops/tests/test_test_leg_run_pack_read_stall.py -q
"""
from __future__ import annotations

import pytest

from coordinator_core.ops import test_leg_run as tlr
from coordinator_core.ops.dispatch_emit import halt_remedy_class
from coordinator_core.ops.dispatch_emit import landing_targeted_tests as ltt

_RAISED = "E   coordinator_core.git.git_objects.PackReadDeadline: read budget spent"


def _tallied(rc: int, *lines: str) -> dict:
    result: dict = {}
    tlr._tally(result, rc, list(lines))
    return result


@pytest.mark.parametrize("rc", [1, 2, 3, 4])
def test_a_pack_read_deadline_names_the_stall(rc):
    result = _tallied(rc, "ERROR collecting t/test_a.py", _RAISED, "1 error in 0.10s")
    assert result[ltt.ZERO_RUN_CAUSE_KEY] == ltt.ZERO_RUN_PACK_READ_STALL
    assert (result["tests_run"], result["status"], result["status_after"]) == (0, "error", "fail")


def test_a_quoted_source_line_is_not_a_stall():
    result = _tallied(2, "ERROR collecting t/test_a.py", ">       raise PackReadDeadline('x')", "E   ValueError: x",
                      "1 error in 0.10s")
    assert result[ltt.ZERO_RUN_CAUSE_KEY] != ltt.ZERO_RUN_PACK_READ_STALL


def test_a_stall_after_a_completed_test_is_no_zero_run():
    assert ltt.ZERO_RUN_CAUSE_KEY not in _tallied(1, _RAISED, "1 failed, 2 passed in 0.10s")


def test_the_stall_is_retried_and_its_receipt_says_no_test_failed():
    stalled = {ltt.ZERO_RUN_CAUSE_KEY: ltt.ZERO_RUN_PACK_READ_STALL, "tests_run": 0, "pytest_phases": [{"stdout": ""}]}
    assert tlr._retry_in_place(stalled, (), False) is True
    assert "not a test failure" in ltt.zero_run_cause_note(stalled, "refire")
    assert ltt.ZERO_RUN_PACK_READ_STALL == halt_remedy_class.PACK_READ_STALL_HALT_KIND
