"""A presized ask above XS authors its falsifier on a leg of its own, before any plan leg."""

from __future__ import annotations

import json

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose, emit
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose import (
    _JUDGE_KW, _RUN_ID, _agent_prompt, _expand_body_blocks, _presized,
)


@pytest.fixture(autouse=True)
def _literal_script_text(monkeypatch):
    """This module's name reads as a size pin to the suite's cap lift, so it lifts the caps itself."""
    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9)
    monkeypatch.setattr(ask_compose, "_OVERFLOW_TEXT_BYTES", 10**9)


@pytest.mark.parametrize("arm", ["s", "m_plus"])
def test_the_falsifier_leg_precedes_every_plan_leg(monkeypatch, arm):
    script = _expand_body_blocks(_presized(monkeypatch, arm=arm, **_JUDGE_KW))
    leg_at = script.index("label: 'falsifier'")
    plan_labels = [label for label in ("plan", "plan-review", "ledger-replan") if f"label: '{label}'" in script]
    assert plan_labels, "no plan leg composed; the ordering is unguarded"
    for label in plan_labels:
        assert leg_at < script.index(f"label: '{label}'"), label


@pytest.mark.parametrize("arm", ["s", "m_plus"])
def test_no_plan_leg_prompt_asks_for_a_falsifier(monkeypatch, arm):
    script = _presized(monkeypatch, arm=arm, **_JUDGE_KW)
    for label in ("plan", "plan-review"):
        if f"label: '{label}'" not in script:
            continue
        prompt = _agent_prompt(script, label)
        assert "author the baseline falsifier" not in prompt and "Return it as `falsifier`" not in prompt, label
    assert "_planFalsifier" not in script


def test_the_leg_records_with_the_engine_and_states_the_pass_contract(monkeypatch):
    leg = _agent_prompt(_presized(monkeypatch, arm="s", **_JUDGE_KW), "falsifier")
    assert "dispatch.record_falsifier" in leg and _RUN_ID in leg
    assert "0 only when the criterion holds" in leg and "under 15 seconds" in leg


def test_a_run_that_already_has_a_record_skips_the_leg(monkeypatch):
    recorded = {"how": "`x`", "baseline_output": "b", "expected_when_true": "e", "authored_by": "sizing-scout"}
    monkeypatch.setattr(ask_compose, "_recorded_falsifier", lambda *_: recorded)
    script = _presized(monkeypatch, arm="s", **_JUDGE_KW)
    assert "label: 'falsifier'" not in script
    assert f"let _legFalsifier = {json.dumps(recorded)};" in script
    assert "_falsifierSpec = _legFalsifier;" in script


def test_a_recorded_criterion_falsifier_is_read_from_the_run_record_dir(tmp_path):
    record_dir = tmp_path / "state" / "warp" / "run1"
    record_dir.mkdir(parents=True)
    assert ask_compose._recorded_falsifier(str(tmp_path), "run1") is None
    (record_dir / "falsifier.json").write_text(json.dumps({
        "kind": "criterion", "how": "`x`", "expected_when_true": "e", "authored_by": "sizing-scout",
        "observed": {"exit_code": 1, "output": "b"},
    }), encoding="utf-8")
    assert ask_compose._recorded_falsifier(str(tmp_path), "run1") == {
        "how": "`x`", "baseline_output": "b", "expected_when_true": "e", "authored_by": "sizing-scout",
    }


def test_a_roster_without_a_judge_composes_no_falsifier_leg(monkeypatch):
    assert "label: 'falsifier'" not in _presized(monkeypatch, arm="s")
