"""Advice and rewrites for an unmodeled agent() name the EM-family model, never an off-family pin."""

from __future__ import annotations

import pytest

from coordinator_core.hooks import block_workflow_unmodeled_agent as guard
from coordinator_core.ops.dispatch_emit import agent_route, em_family as ef

_UNPINNED = "x:unpinned-agent"


class _Defs:
    def get(self, agent_type: str):
        return {"name": "unpinned-agent"} if agent_type == _UNPINNED else None


def _refusal(monkeypatch: pytest.MonkeyPatch, family: "str | None") -> str:
    monkeypatch.setattr(ef, "em_family", lambda root: family)
    with pytest.raises(agent_route.RouteAdmissionError) as err:
        agent_route._model_of(_UNPINNED, _Defs())
    return str(err.value)


def test_route_refusal_names_a_claude_model_for_a_claude_em(monkeypatch: pytest.MonkeyPatch) -> None:
    text = _refusal(monkeypatch, "claude")
    assert "add model:" in text
    assert any(f"add model: {m} " in text for m in ef.CLAUDE_EMITTABLE)
    assert "zai-glm" not in text


def test_route_refusal_names_the_resolved_family_model_for_another_family(monkeypatch: pytest.MonkeyPatch) -> None:
    text = _refusal(monkeypatch, "grok")
    assert f"add model: {ef.family_model('grok', _UNPINNED)} " in text
    assert text.count("add model: ") == 1


def test_route_refusal_falls_back_to_claude_without_an_em(monkeypatch: pytest.MonkeyPatch) -> None:
    text = _refusal(monkeypatch, None)
    assert f"add model: {ef.family_model('claude', _UNPINNED)} " in text


def test_guard_rewrite_for_an_unmodeled_agent_carries_only_claude_models() -> None:
    script = "await agent('do it', { label: 'a', agentType: 'general-purpose', model: 'zai-glm-5-3' })"
    new_script, wrapped = guard.pin_agent_tiers(script, guard.agent_tier_table())
    assert wrapped == 1
    assert "__agentTier(" in new_script
    table = guard.agent_tier_table()
    assert all(row["model"] in ef.CLAUDE_EMITTABLE for row in table.values())
    appended = new_script[len(script):]
    assert "zai-glm" not in appended
    assert guard.DEFAULT_AGENT_MODEL in ef.CLAUDE_EMITTABLE
