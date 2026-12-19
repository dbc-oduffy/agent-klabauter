"""A zero-test leg that hit its cap is re-run once with its cause recorded; a persisting collection error or process crash still ends the leg as a zero-run error."""
from __future__ import annotations

import pytest

from coordinator_core.ops import test_leg_run as tlr
from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit import landing_targeted_tests as ltt

KW = dict(base_sha=None, head_sha="HEAD", base_export_out=None, cwd=".")
CAP_HIT = "not_run_still_running_at_cap"


def _zero(cause, *, phases=True, **extra):
    out = {"tests_run": 0, "over_budget": False, "failing": [], "status": "error", "status_after": "fail",
           ltt.ZERO_RUN_CAUSE_KEY: cause, **extra}
    if phases:
        out["pytest_phases"] = [{"stdout": ""}]
    return out


def _scripted(monkeypatch, results):
    calls = []

    def fake(targets, **kw):
        calls.append(kw)
        return dict(results[min(len(calls), len(results)) - 1])

    monkeypatch.setattr(tlr, "_run_once", fake)
    return calls


def test_cause_literal_is_the_witnessed_string_and_is_described() -> None:
    assert ltt.ZERO_RUN_CAP_HIT == CAP_HIT
    assert CAP_HIT in ltt._ZERO_RUN_CAUSES
    assert ltt.ZERO_RUN_CAP_HIT in tlr._RETRY_ZERO_CAUSES


@pytest.mark.parametrize("phases", [True, False])
def test_cap_hit_zero_run_is_rerun_in_place_with_its_cause_recorded(monkeypatch, phases) -> None:
    calls = _scripted(monkeypatch, [_zero(CAP_HIT, phases=phases), {"tests_run": 4, "over_budget": False, "failing": []}])
    out = tlr.run(["t.py"], budget_s=100.0, **KW)
    assert len(calls) == 2 and calls[1]["in_place"] is True
    assert out["tests_run"] == 4
    assert out[tlr.LEG_RETRIED_KEY] == {"first_cause": CAP_HIT, "in_place": True}


def test_cap_hit_rerun_is_bounded_to_one_extra_run(monkeypatch) -> None:
    calls = _scripted(monkeypatch, [_zero(CAP_HIT), _zero(CAP_HIT)])
    out = tlr.run(["t.py"], budget_s=100.0, **KW)
    assert len(calls) == 2
    assert out[ltt.ZERO_RUN_CAUSE_KEY] == CAP_HIT and out[tlr.LEG_RETRIED_KEY]["first_cause"] == CAP_HIT


def test_cap_hit_with_no_budget_left_or_completed_tests_is_not_rerun(monkeypatch) -> None:
    assert not tlr._retry_in_place(_zero(CAP_HIT, over_budget=True), (), False)
    assert not tlr._retry_in_place(_zero(CAP_HIT, tests_run=2), (), False)
    assert not tlr._retry_in_place(_zero(CAP_HIT, failing=["a::b"]), (), False)
    assert not tlr._retry_in_place(_zero(CAP_HIT), (), True)


@pytest.mark.parametrize("cause", [ltt.ZERO_RUN_COLLECTION, ltt.ZERO_RUN_PROCESS_ERROR])
def test_persisting_collection_error_or_process_crash_still_ends_as_a_zero_run_error(monkeypatch, cause) -> None:
    calls = _scripted(monkeypatch, [_zero(cause), _zero(cause)])
    out = tlr.run(["t.py"], budget_s=100.0, **KW)
    assert len(calls) == 2
    assert out[ltt.ZERO_RUN_CAUSE_KEY] == cause and out[ltt.ZERO_RUN_CAUSE_KEY] != CAP_HIT
    assert out["status"] == "error" and out["status_after"] == "fail" and out["tests_run"] == 0
    assert out[tlr.LEG_RETRIED_KEY]["first_cause"] == cause


@pytest.mark.parametrize("cause", [ltt.ZERO_RUN_KILLED, ltt.ZERO_RUN_ENGINE_PATH_FAULT, ltt.ZERO_RUN_MISSING_PLUGIN])
def test_other_infra_causes_are_not_rerun_as_cap_hits(monkeypatch, cause) -> None:
    calls = _scripted(monkeypatch, [_zero(cause)])
    out = tlr.run(["t.py"], budget_s=100.0, **KW)
    assert len(calls) == 1 and tlr.LEG_RETRIED_KEY not in out and out[ltt.ZERO_RUN_CAUSE_KEY] == cause


def test_recovery_predicates_requeue_cap_hit_and_not_a_path_fault() -> None:
    assert CAP_HIT in ask_compose._HOST_RERUN_CAUSES
    assert CAP_HIT in ask_compose._INFRA_RECOVERABLE_JS
    assert CAP_HIT in ask_compose._INFRA_FIXABLE_JS
    assert ask_compose.ENGINE_PATH_FAULT_CAUSE not in ask_compose._HOST_RERUN_CAUSES
    for cause in (ltt.ZERO_RUN_COLLECTION, ltt.ZERO_RUN_PROCESS_ERROR):
        assert cause in ask_compose._HOST_RERUN_CAUSES
