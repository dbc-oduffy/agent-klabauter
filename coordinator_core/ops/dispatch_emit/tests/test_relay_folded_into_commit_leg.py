"""The ask script's chain emit is an op-relay agent call."""

from __future__ import annotations

from coordinator_core.ops.dispatch_emit import ask_compose


def test_the_ask_script_chain_emit_stays_an_op_relay_agent_call() -> None:
    call = ask_compose._chain_emit_agent_call(sizing_js="_sizingRel", head="head", anchor="anchor", run_id="run-1")
    assert call.startswith("agent(") and "label: 'chain-emit'" in call and "coordinator:op-relay" in call
