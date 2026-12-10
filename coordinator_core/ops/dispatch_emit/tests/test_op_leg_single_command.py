"""The prep-gate and dispatch.emit leg prompts tell the child to issue the op as one single command."""
from __future__ import annotations

from coordinator_core.ops.dispatch_emit import ask_compose

_RULE = ask_compose._SINGLE_COMMAND


def _text(parts) -> str:
    return "".join(parts)


def test_the_rule_names_every_forbidden_chain():
    for token in ("`;`", "`&&`", "`|`", "`cd`", "`Set-Location`", "single command"):
        assert token in _RULE


def test_prep_gate_leg_carries_the_single_command_rule():
    text = _text(ask_compose._prep_gate_act("/repo", "{}"))
    assert _RULE in text and "plan.prep_gate" in text


def test_chain_emit_and_abandon_agent_prompts_carry_the_single_command_rule():
    call = ask_compose._chain_emit_agent_call(
        sizing_js="sizing", head="h", anchor="a", run_id="r")
    assert _RULE in call
