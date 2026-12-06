"""A stop-rule executor report mentioning quota halts as stop_rule; a genuine limit refusal still halts usage_limit."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit.tests.test_stop_rule_halt_records_row_return import _run_wrap, _script, _wrap

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

QUOTA_REPORT = (
    "PARTIAL: .coordinator-local/subagent-share/dispatch-reports/x/C1.md\n\n"
    'STOP-RULE-FIRED: "premise refuted". Codex has hit its weekly limit at 6% of quota; it resets 3am.'
)


def test_a_stop_rule_partial_mentioning_quota_halts_as_stop_rule(monkeypatch):
    out = _run_wrap(_wrap(_script(monkeypatch)), ["C1"], "C1", {"C1": QUOTA_REPORT})
    h = out["halted"]
    assert h["halted"] == "stop_rule"
    assert h["reason"].startswith("stop rule fired on C1: PARTIAL")


@pytest.mark.parametrize("report", ["DONE: x\nweekly limit reached", "PARTIAL: x\nresets 3am", "BLOCKED: usage limit"])
def test_a_status_led_report_is_never_limit_scanned(monkeypatch, report):
    out = _run_wrap(_wrap(_script(monkeypatch)), ["C1"], "C1", {"C1": report})
    assert out["halted"]["halted"] == "stop_rule"


@pytest.mark.parametrize(
    "refusal",
    ["You've hit your weekly limit. resets Nov 17, 3am (Europe/London)", "quota exceeded", "You have exhausted your quota"],
)
def test_a_genuine_limit_refusal_still_halts_usage_limit(monkeypatch, refusal):
    out = _run_wrap(_wrap(_script(monkeypatch)), ["C1"], "C1", {"C1": refusal})
    assert out["halted"]["halted"] == "usage_limit"


def test_a_bare_quota_mention_in_unled_text_is_not_exhaustion(monkeypatch):
    out = _run_wrap(_wrap(_script(monkeypatch)), ["C1"], "C1", {"C1": "the quota left is fine"})
    assert out["halted"]["halted"] == "stop_rule"
