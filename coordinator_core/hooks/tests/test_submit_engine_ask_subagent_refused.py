"""A Workflow engine-ask submission carrying agent_id is refused with engine-fire-refused before any emit, and the deny survives the guard-level policy point."""

from __future__ import annotations

import pytest

from coordinator_core import deny_registry, machine_profile
from coordinator_core.hooks import submit_engine_ask as mod


def _payload(tmp_path, agent_id=None) -> dict:
    payload = {
        "tool_name": "Workflow",
        "cwd": str(tmp_path),
        "session_id": "s1",
        "tool_input": {"name": mod.SUBMIT_WORKFLOW_NAME, "args": {"ask": "do the thing"}},
    }
    if agent_id:
        payload["agent_id"] = agent_id
    return payload


def _boom(*_a, **_k):
    raise AssertionError("the engine must not be reached")


def _decision(env) -> str:
    return env["hookSpecificOutput"]["permissionDecision"]


def test_evaluate_denies_a_subagent_before_any_emit(tmp_path):
    env = mod.evaluate(_payload(tmp_path, "a0123456789abcdef"), emit=_boom, fanout=_boom, launch=_boom)
    assert _decision(env) == "deny"
    assert "engine-fire-refused" in env["hookSpecificOutput"]["permissionDecisionReason"]


def test_registered_under_subagent_deny_class_and_not_advisory():
    assert deny_registry.SUBAGENT_DENY_CLASS["submit-engine-ask"] == deny_registry.BOX_DEGRADING
    assert "submit-engine-ask" not in deny_registry.ADVISORY_BY_RULING
    assert deny_registry.registry_problems() == []


def test_handler_deny_survives_apply_guard_level(tmp_path):
    env = mod._handler(_payload(tmp_path, "a0123456789abcdef"))
    assert _decision(env) == "deny"
    assert "engine-fire-refused" in env["hookSpecificOutput"]["permissionDecisionReason"]


@pytest.mark.parametrize("subagent,expected", [(True, "deny"), (False, "allow")])
def test_apply_guard_level_keeps_the_deny_only_for_a_subagent_caller(subagent, expected):
    deny = {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": "BLOCKED: engine-fire-refused: x",
        }
    }
    resolved = machine_profile.apply_guard_level(mod.GUARD_NAME, deny, subagent=subagent)
    assert resolved["hookSpecificOutput"]["permissionDecision"] == expected


def test_the_same_submission_without_agent_id_is_not_refused_as_a_fire(tmp_path):
    (tmp_path / ".git").mkdir()
    env = mod.evaluate(_payload(tmp_path), emit=lambda *a, **k: {"refusal": "stop here"}, fanout=_boom)
    reason = (env.get("hookSpecificOutput") or {}).get("permissionDecisionReason", "")
    assert "engine-fire-refused" not in reason
