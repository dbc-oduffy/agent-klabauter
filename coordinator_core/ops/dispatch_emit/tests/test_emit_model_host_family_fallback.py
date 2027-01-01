"""resolve_agent_model holds a pin to the host family when no EM family resolves."""

from __future__ import annotations

import pytest

from coordinator_core.agent_pipe import model_tiers
from coordinator_core.ops.dispatch_emit import emit
from coordinator_core.ops.dispatch_emit.em_family import CLAUDE_EMITTABLE
from coordinator_core.ops.dispatch_emit.small_ask_lane import bind_s_plan_author_selection

REVIEW_TYPES = (
    "coordinator:code-reviewer",
    "coordinator:test-runner",
    "coordinator:verify",
    "coordinator:exit-criterion-judge",
)


def _env(monkeypatch: pytest.MonkeyPatch, env: dict) -> None:
    monkeypatch.setattr("coordinator_core.session.caller_env.effective_caller_env", lambda: dict(env))
    monkeypatch.setattr(emit._em_family, "em_family", lambda repo_root: None)


@pytest.mark.parametrize("agent_type", REVIEW_TYPES)
def test_claude_host_without_em_family_emits_a_claude_model(monkeypatch, agent_type):
    _env(monkeypatch, {"CLAUDECODE": "1"})
    monkeypatch.setitem(emit._AGENT_MODELS, agent_type, "gpt-6-luna")
    assert emit.resolve_agent_model(agent_type) in CLAUDE_EMITTABLE


def test_claude_session_id_marker_alone_selects_the_claude_host(monkeypatch):
    _env(monkeypatch, {"CLAUDE_CODE_SESSION_ID": "abc"})
    monkeypatch.setitem(emit._AGENT_MODELS, "coordinator:verify", "gpt-6-luna")
    assert emit.resolve_agent_model("coordinator:verify") in CLAUDE_EMITTABLE


def test_a_resolved_em_family_still_governs(monkeypatch):
    _env(monkeypatch, {"CLAUDECODE": "1"})
    monkeypatch.setattr(emit._em_family, "em_family", lambda repo_root: "codex")
    monkeypatch.setitem(emit._AGENT_MODELS, "coordinator:verify", "zai-glm-5-3")
    assert emit.resolve_agent_model("coordinator:verify") not in CLAUDE_EMITTABLE


def test_no_host_keeps_the_pin_and_reports_it(monkeypatch, capsys):
    _env(monkeypatch, {})
    monkeypatch.setattr(emit, "_UNCHECKED_FAMILY_REPORTED", [])
    monkeypatch.setitem(emit._AGENT_MODELS, "coordinator:verify", "zai-glm-5-3")
    monkeypatch.setitem(emit._AGENT_MODELS, "coordinator:review", "zai-glm-5-3")
    assert emit.resolve_agent_model("coordinator:verify") == "zai-glm-5-3"
    assert emit.resolve_agent_model("coordinator:review") == "zai-glm-5-3"
    assert capsys.readouterr().err.count("no EM family and no single host family") == 1


def test_mixed_markers_resolve_no_host_family(monkeypatch):
    _env(monkeypatch, {"CLAUDECODE": "1", "CODEX_THREAD_ID": "t"})
    assert emit._em_family.host_family() is None


def test_real_resolution_path_emits_only_claude_models_for_every_pinned_type(monkeypatch):
    for key in ("CODEX_THREAD_ID", "CODEX_SESSION_ID", "CLAUDE_CODE_SESSION_ID"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("CLAUDECODE", "1")
    assert emit._em_family.em_family(emit._REPO_ROOT) is None
    for agent_type in emit._AGENT_MODELS:
        assert emit.resolve_agent_model(agent_type) in CLAUDE_EMITTABLE, agent_type


def test_claude_host_fallback_leaves_a_model_no_family_names_untouched(monkeypatch):
    _env(monkeypatch, {"CLAUDECODE": "1"})
    assert emit.resolve_agent_model("coordinator:workflow-maker", "opus-model") == "opus-model"


@pytest.mark.parametrize("family,mid,top", [("agy", "gemini-helium", "gemini-4-carbon"), ("grok", "grok-4.7-build-fast", "grok-4.7")])
def test_approved_plan_alias_is_scoped_and_still_requires_cheaper_admission(monkeypatch, family, mid, top):
    _env(monkeypatch, {})
    monkeypatch.setattr(model_tiers, "agent_tiers", lambda: {"plan-author": 3})
    monkeypatch.setattr(emit._em_family, "em_family", lambda repo_root: family)
    role = "coordinator:plan-author"
    assert emit.resolve_agent_model(role, "sonnet", cheaper_ok=True) == top
    with bind_s_plan_author_selection(True):
        assert emit.resolve_agent_model(role, "sonnet", cheaper_ok=True) == mid
        assert emit.resolve_agent_model(role) == top
        with pytest.raises(emit.MalformedAgentOverrideError):
            emit.resolve_agent_model(role, "sonnet")
    assert emit.resolve_agent_model(role, "sonnet", cheaper_ok=True) == top
