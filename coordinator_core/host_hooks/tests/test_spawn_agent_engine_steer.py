"""An EM's first code-writing native spawn draws an engine-route advisory; every model-less one draws a worker-tier model; never a deny."""
import uuid

import pytest

from coordinator_core.agent_pipe import model_tiers
from coordinator_core.hooks import _engine_first_once
from coordinator_core.host_hooks import tool_policy

FAMILIES = [("codex", "spawn_agent"), ("mistral", "agents.spawn"), ("muse", "spawn_agent")]


@pytest.fixture(autouse=True)
def _isolated_claims(tmp_path, monkeypatch):
    monkeypatch.setattr(_engine_first_once, "_sentinel_root", lambda: str(tmp_path / "claims"))


def _call(host, tool, **tool_input):
    """A code-writing spawn in a session of its own, so it is that session's first."""
    return {"tool_name": tool, "host": host, "session_id": f"steer-{uuid.uuid4().hex}",
            "tool_input": {"message": "implement the fix in foo.py", **tool_input}}


@pytest.mark.parametrize("host,tool", FAMILIES)
def test_no_model_names_engine_route_and_worker_tier_without_deny(host, tool):
    out = tool_policy.evaluate(_call(host, tool))
    text = out["additionalContext"]
    assert "engine_ask.submit" in text
    assert model_tiers.model_for_agent(host, "coordinator:executor") in text
    assert "permissionDecision" not in out


@pytest.mark.parametrize("host,tool", FAMILIES)
def test_explicit_model_keeps_the_engine_steer_but_names_no_model(host, tool):
    out = tool_policy.evaluate(_call(host, tool, model="chosen-model-x"))
    assert "engine_ask.submit" in out["additionalContext"]
    assert model_tiers.model_for_agent(host, "coordinator:executor") not in out["additionalContext"]


@pytest.mark.parametrize("host", ["codex", "mistral", "muse"])
def test_worker_model_comes_from_the_tier_table(host, monkeypatch):
    monkeypatch.setitem(model_tiers._TABLE["tiers"]["2"], host, "tier-table-sentinel")
    door_silent = {"tool_name": "spawn_agent", "host": host, "tool_input": {"message": "do the thing"}}
    text = tool_policy.evaluate(door_silent)["additionalContext"]
    assert "tier-table-sentinel" in text and "engine_ask.submit" not in text


def test_unfilled_worker_slot_still_steers_without_inventing_a_model(monkeypatch):
    for tier in ("1", "2"):
        monkeypatch.setitem(model_tiers._TABLE["tiers"][tier], "codex", None)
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


def test_hostless_spawn_is_not_steered():
    payload = _call("codex", "spawn_agent")
    del payload["host"]
    text = tool_policy.evaluate(payload).get("additionalContext", "")
    assert "engine_ask.submit" not in text and "worker tier" not in text


@pytest.mark.parametrize("host,tool", FAMILIES)
def test_a_pm_directed_spawn_draws_only_the_model(host, tool, monkeypatch):
    from coordinator_core.hooks import nudge_em_agent_dispatch

    monkeypatch.setattr(nudge_em_agent_dispatch, "_pm_requested_direct_agents", lambda params, repo_root: True)
    text = tool_policy.evaluate(_call(host, tool))["additionalContext"]
    assert "worker tier" in text and "engine_ask.submit" not in text


@pytest.mark.parametrize("host,tool", FAMILIES)
def test_a_read_only_spawn_draws_only_the_model_and_does_not_spend_the_session_steer(host, tool):
    payload = _call(host, tool)
    read_only = {**payload, "tool_input": {"message": "read only: list the callers of foo"}}
    text = tool_policy.evaluate(read_only)["additionalContext"]
    assert "worker tier" in text and "engine_ask.submit" not in text
    assert "engine_ask.submit" in tool_policy.evaluate(payload)["additionalContext"]


@pytest.mark.parametrize("host,tool", FAMILIES)
def test_the_engine_route_speaks_once_per_session_and_the_model_line_every_time(host, tool):
    payload = _call(host, tool)
    assert "engine_ask.submit" in tool_policy.evaluate(payload)["additionalContext"]
    second = tool_policy.evaluate(payload)["additionalContext"]
    assert "worker tier" in second and "engine_ask.submit" not in second
    with_model = {**payload, "tool_input": {**payload["tool_input"], "model": "chosen-model-x"}}
    assert tool_policy.evaluate(with_model) == {}


@pytest.mark.parametrize("host,tool", FAMILIES)
def test_a_spawn_with_no_write_intent_is_not_steered(host, tool):
    out = tool_policy.evaluate(_call(host, tool, message="summarise the logs"))
    assert "engine_ask.submit" not in out.get("additionalContext", "")


@pytest.mark.parametrize("host,tool", [("agy", "invoke_subagent"), ("grok", "spawn_subagent"), ("claude", "Agent"),
                                       ("muse", "spawn_subagent"), ("codex", "Task")])
def test_every_host_native_spawn_name_draws_the_engine_steer(host, tool):
    assert tool in tool_policy.NATIVE_SPAWN_TOOLS
    assert "engine_ask.submit" in tool_policy.evaluate(_call(host, tool))["additionalContext"]


@pytest.mark.parametrize("host,tool", FAMILIES)
@pytest.mark.parametrize("worker_env", [{"COORDINATOR_AGENT_WORKER": "1"}, {"COORDINATOR_AGENT_ROLE": "workflow-agent"}])
def test_an_inside_engine_worker_spawn_is_never_steered(host, tool, worker_env):
    out = tool_policy.evaluate({**_call(host, tool), "env": worker_env})
    assert "engine_ask.submit" not in out.get("additionalContext", "")
    assert "worker tier" not in out.get("additionalContext", "")


@pytest.mark.parametrize("host,tool", FAMILIES)
def test_a_native_subagent_spawn_is_never_steered(host, tool):
    out = tool_policy.evaluate({**_call(host, tool), "agent_id": "child-1"})
    assert "engine_ask.submit" not in out.get("additionalContext", "")
    assert "worker tier" not in out.get("additionalContext", "")


@pytest.mark.parametrize("key", ["message", "prompt", "Prompt", "task", "brief"])
def test_the_brief_is_read_from_any_host_key(tmp_path, key):
    import json

    (tmp_path / ".claude").mkdir()
    table = {"schema_version": 1, "default_agent_type": "coordinator:executor",
             "work_classes": [{"id": "ue", "match": {"keywords": ["unreal"]}, "agent_type": "a:b", "on_mismatch": "refuse"}],
             "brief_lint": {"prescribed_method_patterns": [r"ue_\w+_job\.py"], "level": "warn"}}
    (tmp_path / ".claude" / "route-table.json").write_text(json.dumps(table), encoding="utf-8")
    payload = {"tool_name": "spawn_agent", "host": "codex", "cwd": str(tmp_path), "tool_input": {key: "run ue_build_job.py"}}
    assert "ue_build_job.py" in tool_policy.evaluate(payload)["additionalContext"]


def test_muse_adapter_projects_subagent_identity_so_the_worker_gate_holds_warm_and_cold():
    from coordinator_core.host_hooks.muse_adapter import MuseAdapter
    from coordinator_core.session.engine_route_state import is_non_em_worker_payload

    adapter = MuseAdapter()
    payload = {"hook_event_name": "PreToolUse", "session_id": "child-sid", "cwd": "/r", "subagentType": "worker",
               "tool_name": "spawn_agent", "tool_input": {"message": "x"}}
    engine_event = adapter.engine_event(adapter.adapt_event(payload))
    assert engine_event["agent_id"] == "child-sid" and engine_event["agent_type"] == "worker"
    assert is_non_em_worker_payload(engine_event)
    em = adapter.engine_event(adapter.adapt_event({**payload, "subagentType": None}))
    assert not is_non_em_worker_payload(em)


def test_a_grok_spawn_subagent_routes_through_the_policy_not_the_claude_chain():
    from coordinator_core.ops import warm_guard_evaluate

    assert {"spawn_subagent", "Agent", "Task", "Subagent"} <= set(warm_guard_evaluate._GROK_POLICY_TOOLS)
