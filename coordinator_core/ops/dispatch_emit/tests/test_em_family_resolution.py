"""family_model and em_family: a pin outside the EM family never survives, and the family comes from the session."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import em_family as ef


@pytest.mark.parametrize("pin", ["zai-glm-5-3", "mistral-large-4", "gpt-6.2-sol", None, ""])
def test_claude_family_refuses_a_foreign_or_absent_pin(pin) -> None:
    assert ef.family_model("claude", "coordinator:code-reviewer", pin) in ef.CLAUDE_EMITTABLE


@pytest.mark.parametrize("pin", ["opus", "sonnet", "haiku"])
def test_claude_family_keeps_its_own_alias_pin(pin) -> None:
    assert ef.family_model("claude", "coordinator:code-reviewer", pin) == pin


@pytest.mark.parametrize("pin", ["fable", "mythos"])
def test_claude_family_never_emits_fable_or_mythos(pin) -> None:
    assert ef.family_model("claude", "coordinator:code-reviewer", pin) in ef.CLAUDE_EMITTABLE


def test_claude_tier_above_opus_is_capped_to_opus(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("coordinator_core.agent_pipe.model_tiers.model_for_agent", lambda fam, agent: "fable")
    assert ef.family_model("claude", "x:y", None) == "opus"


def test_mistral_family_keeps_its_own_pin_and_drops_a_claude_one() -> None:
    assert ef.family_model("mistral", "coordinator:code-reviewer", "mistral-large-4") == "mistral-large-4"
    assert ef.family_model("mistral", "coordinator:code-reviewer", "opus") == "mistral-large-4"
    assert ef.family_model("mistral", "coordinator:code-reviewer", "zai-glm-5-3") == "mistral-large-4"


def test_unknown_family_is_refused() -> None:
    with pytest.raises(ValueError):
        ef.family_model("zai", "coordinator:executor", None)


def test_em_family_is_claude_for_an_interactive_claude_em(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(ef, "interactive_em_family", lambda root, sid=None: ("sid-1", "claude"))
    assert ef.em_family(tmp_path) == "claude"


def test_em_family_none_without_an_em_session(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(ef, "interactive_em_family", lambda root, sid=None: None)
    monkeypatch.setattr("coordinator_core.session.caller_env.effective_caller_env", lambda: {})
    assert ef.em_family(tmp_path) is None


def test_em_family_takes_no_override_parameter() -> None:
    with pytest.raises(TypeError):
        ef.em_family(Path("."), "mistral")  # type: ignore[call-arg]
