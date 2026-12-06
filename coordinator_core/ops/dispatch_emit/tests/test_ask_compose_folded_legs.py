"""A composed ask script holds no placement leg, no late-rows read leg and no unfloored op-relay leg; `_finish_script` refuses one."""
from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose, emit, leg_register, script_minify, script_rename
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW
from coordinator_core.subagent_sandbox.provision_report import resolve_plugin_root

_REPO_ROOT = Path(__file__).resolve().parents[4]
_PLUGIN_ROOT = resolve_plugin_root()


@pytest.fixture
def source_spelling(monkeypatch):
    assert _PLUGIN_ROOT, "plugin root did not resolve at import; plan-blitz.mjs is unreachable"
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", _PLUGIN_ROOT)
    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9)
    monkeypatch.setattr(script_rename, "shorten_identifiers", lambda script, _reserved: script)
    monkeypatch.setattr(script_minify, "minify_code", lambda script, _protected: script)


def _compose() -> str:
    return ask_compose.compose_ask_script(
        repo_root=str(_REPO_ROOT), prompt="probe ask", sizing_rel=None, run_id="ask-probe-000000", session_id="probe",
        **REVIEW_KW,
    )


def test_the_default_m_ask_script_has_no_folded_leg(source_spelling):
    script = _compose()
    labels = [leg.label for leg in leg_register.emitted_legs(script)]
    assert labels
    assert not [x for x in labels if x.startswith("place-") or x in ("late-rows-read", "first-halt-changed")]
    assert leg_register.refuse_unfolded_legs("ask", script) == []


def test_the_late_read_and_first_halt_probe_ride_existing_agents(source_spelling):
    script = _compose()
    assert "const _lateViaOp =" in script and "if (!_lateViaOp) return [];" in script
    assert "_lateFoldText()" in script
    assert script.count("late_rows") >= 3
    assert "--literal-pathspecs" in script and "label: 'first-halt-changed'" not in script


@pytest.mark.parametrize(
    "agent_call, label",
    [
        ("agent('p', { label: 'place-C1:executor', agentType: 'coordinator:executor' })", "place-C1:executor"),
        ("agent('p', { label: 'late-rows-read', agentType: 'coordinator:op-relay' })", "late-rows-read"),
        ("agent('p', { label: 'brand-new-relay', agentType: 'coordinator:op-relay' })", "brand-new-relay"),
    ],
)
def test_a_composed_script_holding_a_folded_leg_is_refused_naming_its_label(source_spelling, monkeypatch, agent_call, label):
    real = ask_compose._hoist_stage
    monkeypatch.setattr(ask_compose, "_hoist_stage", lambda script: real(script) + "\n" + agent_call + ";\n")
    with pytest.raises(ask_compose.AskComposeRefused) as refused:
        _compose()
    assert label in str(refused.value)


def test_a_floored_op_relay_leg_is_not_refused(source_spelling, monkeypatch):
    real = ask_compose._hoist_stage
    monkeypatch.setattr(
        ask_compose, "_hoist_stage",
        lambda script: real(script) + "\nagent('p', { label: 'blitz-stage-read', agentType: 'coordinator:op-relay' });\n",
    )
    assert "blitz-stage-read" in _compose()
