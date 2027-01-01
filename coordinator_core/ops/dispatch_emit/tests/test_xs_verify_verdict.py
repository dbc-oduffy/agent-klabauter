"""dispatch.xs_verify_verdict: the waiver and verify verdicts the composed XS script asks of Python."""
from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import xs_verify_verdict as op

_PASS = {"tests_run": 1, "status": "pass", "xs_diff_lines": 3}


def _waiver(**over):
    params = {
        "mode": "waiver",
        "arm": "xs",
        "xs_tail": False,
        "leg": dict(_PASS),
        "declares_falsifier": False,
        "test_targets": ["t.py"],
        "review_code_paths": ["a.py"],
    }
    params.update(over)
    return op._handler(params)


def test_waiver_never_waives_a_small_passing_xs_diff() -> None:
    assert _waiver() == {"waived": False, "xs_diff_lines": 3, "falsifier_ran": True}


@pytest.mark.parametrize(
    "over",
    [
        {"arm": "s"},
        {"xs_tail": True},
        {"leg": None},
        {"leg": {**_PASS, "xs_diff_lines": 41}},
        {"leg": {**_PASS, "xs_diff_lines": None}},
        {"leg": {**_PASS, "status": "fail"}},
        {"leg": {**_PASS, "tests_run": 0}},
        {"declares_falsifier": True},
        {"test_targets": []},
        {"review_code_paths": ["coordinator_core/hooks/x.py"]},
    ],
)
def test_waiver_refuses_each_unmet_condition(over) -> None:
    assert _waiver(**over)["waived"] is False


def test_waiver_stays_closed_at_the_old_diff_edge_with_a_falsifier() -> None:
    leg = {**_PASS, "xs_diff_lines": 40, "red_without_change": True}
    assert _waiver(leg=leg, declares_falsifier=True)["waived"] is False


def test_waiver_rejects_bad_lists() -> None:
    assert "error" in _waiver(test_targets="t.py")


def test_unknown_mode_is_an_error() -> None:
    assert "error" in op._handler({"mode": "x"})
    assert "error" in op._handler({})


def _verify(**over):
    params = {
        "mode": "verify",
        "is_xs_zero_doc": True,
        "missing": "",
        "fh_deferred": False,
        "test_wanted": True,
        "tests": {"status": "pass", "tests_run": 2, "tests_failed": 0, "command": "pytest t.py", "summary": "2 passed"},
        "reverify_clean": True,
        "owed_ids": ["a", "b"],
        "judged": False,
    }
    params.update(over)
    return op._handler(params)


def test_verify_fast_met_verdict() -> None:
    reply = _verify()
    assert reply["fast"] is True
    v = reply["verify"]
    assert v["all_of_pm_ask"] is True and v["conflicts"] == [] and v["late_rows"] == []
    assert v["test"]["status"] == "pass"
    assert v["items"][0] == {
        "id": "a", "status": "met", "wired": True, "command": "pytest t.py", "observed": "2 passed", "evidence": "2 passed",
    }
    assert "judge" not in v


def test_verify_met_judge_only_when_judged() -> None:
    judge = _verify(judged=True)["verify"]["judge"]
    assert judge["status"] == "met" and judge["reason"] == "XS host test leg and review passed"
    assert judge["falsifier"]["ran"] is True and judge["observed"][0]["ref"] == "pytest t.py"


@pytest.mark.parametrize(
    "over,why",
    [
        ({"missing": "x.json"}, "verify artifact missing: x.json"),
        ({"test_wanted": False}, "the XS run names no scoped test target (set test_targets in the run sizing)"),
        ({"tests": None}, "the scoped test leg returned no result"),
        ({"tests": {"status": "fail"}}, "scoped tests fail"),
        ({"tests": {"status": "pass", "tests_run": 0}}, "scoped tests ran zero tests"),
        ({"tests": {"status": "pass", "tests_run": 2, "tests_failed": 1}}, "scoped tests failed: 1"),
        ({"reverify_clean": False}, "review left unapplied or failing findings"),
    ],
)
def test_verify_not_met_ladder(over, why) -> None:
    reply = _verify(judged=True, **over)
    assert reply["fast"] is True
    item = reply["verify"]["items"][0]
    assert item["status"] == "not_met" and item["wired"] is False
    assert item["observed"] == why and item["evidence"] == why
    assert item["remaining"] == [why]
    judge = reply["verify"]["judge"]
    assert judge["status"] == "not_met" and judge["reason"] == why and judge["differs_from_baseline"] is None
    assert "test" not in reply["verify"]


def test_verify_pass_with_skips_is_met() -> None:
    tests = {"status": "pass-with-skips", "tests_run": 137, "tests_failed": 0, "summary": "137 passed 1 skipped"}
    item = _verify(tests=tests)["verify"]["items"][0]
    assert item["status"] == "met" and "remaining" not in item


def test_verify_pass_with_skips_with_zero_run_is_not_met() -> None:
    tests = {"status": "pass-with-skips", "tests_run": 0}
    item = _verify(tests=tests)["verify"]["items"][0]
    assert item["status"] == "not_met" and item["remaining"] == ["scoped tests ran zero tests"]


def test_verify_not_met_default_command() -> None:
    reply = _verify(tests=None)
    assert reply["verify"]["items"][0]["command"] == "verify.host_test_leg"


@pytest.mark.parametrize("over", [{"is_xs_zero_doc": False}, {"fh_deferred": True}])
def test_verify_agent_path_when_not_xs_zero_doc_or_deferred(over) -> None:
    assert _verify(**over) == {"fast": False}


@pytest.mark.parametrize(
    "value,expected",
    [(None, 0.0), (True, 1.0), (False, 0.0), (3, 3.0), ("2", 2.0), (" ", 0.0)],
)
def test_num_mirrors_js_number_for_reply_shapes(value, expected) -> None:
    assert op._num(value) == expected


def test_num_is_nan_for_non_numeric_shapes() -> None:
    assert op._num("x") != op._num("x")
    assert op._num([1]) != op._num([1])


def test_verify_string_tests_run_counts_as_ran() -> None:
    tests = {"status": "pass", "tests_run": "2", "tests_failed": "0"}
    assert _verify(tests=tests)["verify"]["items"][0]["status"] == "met"


def test_verify_non_code_run_meets_owed_rows_with_recorded_na_reason() -> None:
    reply = _verify(judged=True, test_wanted=False, tests=None, review_code_paths=[])
    assert reply["fast"] is True
    v = reply["verify"]
    assert all(i["status"] == "met" and i["evidence"] == op.NO_CODE_NA for i in v["items"])
    assert v["judge"]["status"] == "met" and v["judge"]["reason"] == op.NO_CODE_NA
    assert v["judge"]["falsifier"]["verdict"] == "not_present" and v["judge"]["falsifier"]["output_anchor"]


@pytest.mark.parametrize(
    "over",
    [
        {"review_code_paths": ["coordinator_core/x.py"]},
        {"review_code_paths": None},
        {"reverify_clean": False},
        {"missing": "x.json"},
    ],
)
def test_verify_code_run_without_target_stays_not_met(over) -> None:
    reply = _verify(test_wanted=False, tests=None, **over)
    item = reply["verify"]["items"][0]
    assert item["status"] == "not_met"
    if "missing" not in over and over.get("reverify_clean", True):
        assert item["evidence"] == op.NO_TARGET_WHY
