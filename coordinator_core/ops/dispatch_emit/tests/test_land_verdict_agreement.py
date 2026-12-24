"""The aggregate test leg and the re-verify record name one verdict, or the land refuses naming both."""

from __future__ import annotations

from coordinator_core.ops.dispatch_emit import landing_targeted_tests as ltt
from coordinator_core.ops.dispatch_emit.tests.test_terminal_commit_landing_integrity import repo  # noqa: F401

NODE = "coordinator_core/x/tests/test_a.py::test_one"
OTHER = "coordinator_core/x/tests/test_b.py::test_two"


def _params(aggregate: dict, reverify: dict) -> dict:
    return {"targeted_tests": {"status": "fail", "tests_run": 26, "tests_failed": 1, "failing": [NODE], **aggregate},
            "inline_review": {"reverify": {"status_before": "fail", "status_after": "fail", "tests_run": 26, "failing": [NODE], **reverify}}}


def test_the_26_run_pair_with_status_after_null_refuses_naming_both_verdicts_and_the_id():
    found = ltt.verdict_disagreement(_params({}, {"status_before": "pass", "status_after": None, "failing": []}))
    assert found is not None and found.reason == ltt.VERDICT_DISAGREEMENT
    for needle in ("aggregate test leg", "reverify record", "failed=1", "status_after=None", NODE):
        assert needle in found.detail


def test_agreeing_verdicts_yield_no_finding():
    assert ltt.verdict_disagreement(_params({}, {})) is None
    clean = _params({"status": "pass", "tests_failed": 0, "failing": []}, {"status_before": "pass", "status_after": None, "failing": []})
    assert ltt.verdict_disagreement(clean) is None


def test_a_failing_id_in_one_record_and_not_the_other_refuses_even_with_status_after_set():
    found = ltt.verdict_disagreement(_params({}, {"failing": [OTHER]}))
    assert found is not None and NODE in found.detail and OTHER in found.detail


def test_ids_red_at_the_run_base_do_not_count_as_a_disagreement():
    params = _params({}, {"status_before": "pass", "status_after": None, "failing": [], "pre_existing": [NODE]})
    assert ltt.verdict_disagreement(params) is None


def test_an_aggregate_id_in_a_file_the_record_edited_is_superseded():
    params = _params({}, {"failing": [], "status_after": "pass", "edited": ["coordinator_core/x/tests/test_a.py"]})
    assert ltt.verdict_disagreement(params) is None


def test_an_absent_aggregate_or_record_is_not_a_disagreement():
    assert ltt.verdict_disagreement({}) is None
    assert ltt.verdict_disagreement({"targeted_tests": {"status": "fail", "tests_failed": 1}}) is None


def test_the_disagreement_is_a_refusal_not_advisory_evidence():
    found = ltt.verdict_disagreement(_params({}, {"status_before": "pass", "status_after": None, "failing": []}))
    kept, advisory = ltt.split_test_advisory([found])
    assert kept == [found] and advisory == []


def _gate(repo, params):
    from coordinator_core.ops.dispatch_emit import terminal_commit

    (repo / "mod.py").write_text("x = 1\n", encoding="utf-8")
    return terminal_commit._landing_integrity_gate(repo, ["mod.py"], [], None, params, "run-agree")


def test_the_gate_refuses_a_disagreeing_pair_and_records_the_verdict_check(repo):
    out = _gate(repo, _params({}, {"status_before": "pass", "status_after": None, "failing": []}))
    assert out["verdict_check"] == "disagree"
    assert ltt.VERDICT_DISAGREEMENT in [f["reason"] for f in out["integrity"]]


def test_the_gate_records_no_verdict_check_for_an_agreeing_pair(repo):
    out = _gate(repo, _params({}, {}))
    assert "verdict_check" not in out
    assert ltt.VERDICT_DISAGREEMENT not in [f["reason"] for f in out.get("integrity", [])]


def test_a_zero_fail_unattributed_red_derives_its_retest_nodes_from_the_declared_set():
    params = {"targeted_test_paths": ["pkg/tests/test_a.py"], "paths": ["pkg/a.py"]}
    step = ltt.retest_step([ltt.zero_fail_finding("forced rc")], params)
    assert step["kind"] == ltt.ZERO_FAIL_UNATTRIBUTED and step["nodes"] == ["pkg/tests/test_a.py"]


def test_a_zero_fail_unattributed_red_with_nothing_to_derive_halts_typed():
    step = ltt.retest_step([ltt.zero_fail_finding("forced rc")], {})
    assert step["kind"] == "no_targeted_tests" and step["nodes"] == []


def test_a_failing_aggregate_that_names_no_id_agrees_with_a_record_that_names_one():
    unnamed = {"failing": [], "tests_failed": 1}
    assert ltt.verdict_disagreement(_params(unnamed, {"failing": [NODE]})) is None
    passed = _params(unnamed, {"status_before": "pass", "status_after": None, "failing": []})
    assert ltt.verdict_disagreement(passed) is not None
