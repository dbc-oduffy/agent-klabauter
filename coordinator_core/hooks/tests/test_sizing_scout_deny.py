"""sizing_scout_deny: the no-live-run reroute names the engine ask, never the sizing skill."""

from __future__ import annotations

from coordinator_core import machine_profile
from coordinator_core.hooks import sizing_scout_deny as mod


def test_no_live_run_reroutes_to_the_engine_ask(monkeypatch) -> None:
    monkeypatch.setattr(machine_profile, "guard_level", lambda _name: "strict")
    payload = {"tool_name": "Agent", "tool_input": {"subagent_type": "coordinator:sizing-scout", "prompt": "size"}}
    out = mod.sizing_scout_deny(payload, "coordinator:sizing-scout")
    assert out is not None
    reason = out["hookSpecificOutput"].get("permissionDecisionReason") or out["hookSpecificOutput"].get(
        "additionalContext", ""
    )
    assert 'Workflow({name: "coordinator:engine-ask"' in reason
    assert "coordinator:sizing)" not in reason


def test_readonly_marked_brief_still_passes() -> None:
    payload = {
        "tool_name": "Agent",
        "tool_input": {"subagent_type": "coordinator:sizing-scout", "prompt": mod.READONLY_MARKER},
    }
    assert mod.sizing_scout_deny(payload, "coordinator:sizing-scout") is None
