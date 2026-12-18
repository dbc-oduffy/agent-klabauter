"""``failed_targeted_tests`` lands a record C1's writer wrote when every red is foreign (red on pure HEAD, or
``undeclared-dirt``), and still refuses a run-caused, unmeasured or reasonless red."""
from __future__ import annotations

from coordinator_core.ops.dispatch_emit import landing_targeted_tests as ltt
from coordinator_core.ops.dispatch_emit.tests.test_retest_node_head_baseline import _base, _dual

RATCHET = "test_a.py::t0"
DIRT = "test_b.py::dirt"


def test_undeclared_dirt_foreign_red_lands(tmp_path):
    record = _dual(tmp_path, export_summary=True, baseline=_base(), live_red=[RATCHET, DIRT])
    assert record["baseline"]["foreign_reason"] == {DIRT: "undeclared-dirt"}
    assert ltt.failed_targeted_tests(record) == ([], "pre-existing-only")


def test_dirt_red_is_evidenced_clear_for_the_invariant_gate(tmp_path):
    from coordinator_core.completion_receipts.verdict import evidenced_clear_ids

    record = _dual(tmp_path, export_summary=True, baseline=_base(), live_red=[RATCHET, DIRT])
    assert DIRT in evidenced_clear_ids(record["baseline"], measured=True)


def test_carried_verdict_gets_no_dirt_credit(tmp_path):
    record = _dual(tmp_path, export_summary=True, baseline=_base(), live_red=[RATCHET, DIRT])
    assert ltt.failed_targeted_tests(record, measured=False) == ([], ltt.UNRUN_OWED)

    record["baseline"]["head_red"] = []
    findings, check = ltt.failed_targeted_tests(record, measured=False)
    assert check == "failed" and {f.path for f in findings} == {"test_a.py", "test_b.py"}

    record["baseline"]["head_red"] = [RATCHET, DIRT]
    assert ltt.failed_targeted_tests(record, measured=False) == ([], "pre-existing-only")


def test_foreign_id_without_evidence_or_dirt_reason_is_unknown_not_cleared():
    baseline = {"caused": [], "foreign": [DIRT], "evidence": [], "foreign_reason": {}}
    findings, check = ltt.failed_targeted_tests({"status": "fail", "tests_failed": 1, "baseline": baseline})
    assert (findings, check) == ([], ltt.UNKNOWN_ONLY)
    assert ltt.unevidenced_ids(baseline) == [DIRT]


def test_dirt_reason_on_a_non_foreign_id_is_not_credited():
    baseline = {"caused": [], "pre_existing": [DIRT], "foreign": [], "evidence": [],
                "foreign_reason": {DIRT: "undeclared-dirt"}}
    assert ltt.unevidenced_ids(baseline) == [DIRT]
