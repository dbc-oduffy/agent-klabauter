"""A non-Claude EM's native child spawn draws an engine-route advisory and a worker-tier model, never a deny."""
import pytest

from coordinator_core.agent_pipe import model_tiers
from coordinator_core.host_hooks import tool_policy

FAMILIES = [("codex", "spawn_agent"), ("mistral", "agents.spawn"), ("muse", "spawn_agent")]


def _call(host, tool, **tool_input):
    return {"tool_name": tool, "host": host, "tool_input": {"message": "do the thing", **tool_input}}


@pytest.mark.parametrize("host,tool", FAMILIES)
def test_no_model_names_engine_route_and_worker_tier_without_deny(host, tool):
    out = tool_policy.evaluate(_call(host, tool))
    text = out["additionalContext"]
    assert "engine_ask.submit" in text
    assert model_tiers.model_for_tier(host, "sonnet") in text
    assert "permissionDecision" not in out


@pytest.mark.parametrize("host,tool", FAMILIES)
def test_explicit_model_keeps_the_engine_steer_but_names_no_model(host, tool):
    out = tool_policy.evaluate(_call(host, tool, model="chosen-model-x"))
    assert "engine_ask.submit" in out["additionalContext"]
    assert model_tiers.model_for_tier(host, "sonnet") not in out["additionalContext"]


@pytest.mark.parametrize("host", ["codex", "mistral", "muse"])
def test_worker_model_comes_from_the_tier_table(host, monkeypatch):
    monkeypatch.setitem(model_tiers.PROVIDER_TIER_MODELS, host, {**model_tiers.PROVIDER_TIER_MODELS[host], "sonnet": "tier-table-sentinel"})
    assert "tier-table-sentinel" in tool_policy.evaluate(_call(host, "spawn_agent"))["additionalContext"]


def test_unfilled_worker_slot_still_steers_without_inventing_a_model(monkeypatch):
    monkeypatch.setitem(model_tiers.PROVIDER_TIER_MODELS, "codex", {**model_tiers.PROVIDER_TIER_MODELS["codex"], "sonnet": None})
    text = tool_policy.evaluate(_call("codex", "spawn_agent"))["additionalContext"]
    assert "engine_ask.submit" in text and "worker tier" not in text


@pytest.mark.parametrize("host,tool", FAMILIES)
def test_native_spawn_draws_no_all_tools_type_advisory(host, tool):
    out = tool_policy.evaluate(_call(host, tool))
    assert "all-tools" not in out["additionalContext"]
    assert "Explore" not in out["additionalContext"]


def test_native_spawn_still_gets_the_method_lint(tmp_path):
    import json

    (tmp_path / ".claude").mkdir()
    table = {
        "schema_version": 1,
        "default_agent_type": "coordinator:executor",
        "work_classes": [{"id": "ue", "match": {"keywords": ["unreal"]}, "agent_type": "a:b", "on_mismatch": "refuse"}],
        "brief_lint": {"prescribed_method_patterns": [r"ue_\w+_job\.py"], "level": "warn"},
    }
    (tmp_path / ".claude" / "route-table.json").write_text(json.dumps(table), encoding="utf-8")
    payload = {**_call("codex", "spawn_agent"), "cwd": str(tmp_path)}
    payload["tool_input"]["message"] = "run ue_build_job.py"
    text = tool_policy.evaluate(payload)["additionalContext"]
    assert "ue_build_job.py" in text and "all-tools" not in text


def test_claude_host_and_hostless_spawn_are_not_steered():
    assert "engine_ask.submit" not in tool_policy.evaluate(_call("claude", "Agent")).get("additionalContext", "")
    assert "engine_ask.submit" not in tool_policy.evaluate({"tool_name": "spawn_agent", "tool_input": {"message": "x"}}).get("additionalContext", "")
