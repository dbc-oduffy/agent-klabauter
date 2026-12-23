"""Unnamed high-tier muse assignments reroute to the normal worker tier (2); named sanctioned definitions keep their pin.

Launch-seam only: C1 proved the Muse PreToolUse hook cannot rewrite a
subagent_spawn model field (no such field in tool_input), so this file pins
``_resolve_launch('muse', ...)`` and states that scope rather than asserting
any hook-level rewrite.
"""

from __future__ import annotations

import pytest

from coordinator_core.codex_runner import workflow


@pytest.fixture
def sanctioned(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(workflow, "agent_tiers", lambda: {"executor": 1, "staff-engineer": 3})


@pytest.mark.parametrize("options", [{"tier": 3}, {"tier": 5}, {"model": "opus"}, {"model": "fable"}])
def test_unnamed_high_tier_muse_reroutes_to_fallback_tier(options) -> None:
    tier, model = workflow._resolve_launch("muse", options)
    assert tier == 2
    assert model == "muse-wonder-1.0"


@pytest.mark.parametrize(
    "options,expected", [({}, 2), ({"tier": 1}, 1), ({"tier": 2}, 2), ({"model": "sonnet"}, 2)]
)
def test_unnamed_at_or_below_fallback_is_unchanged(options, expected) -> None:
    assert workflow._resolve_launch("muse", options)[0] == expected


def test_unknown_agent_type_is_not_sanctioned(sanctioned) -> None:
    assert workflow._resolve_launch("muse", {"tier": 3, "agentType": "no-such-agent"})[0] == 2
    assert workflow._resolve_launch("muse", {"tier": 3, "agentType": "general-purpose"})[0] == 2
    assert workflow._resolve_launch("muse", {"tier": 3, "agentType": None})[0] == 2


def test_named_sanctioned_agent_type_keeps_pinned_tier(sanctioned) -> None:
    # Pin governs over the caller's requested tier/model, in both directions.
    assert workflow._resolve_launch("muse", {"tier": 3, "agentType": "coordinator:executor"})[0] == 1
    assert workflow._resolve_launch("muse", {"tier": 2, "model": "sonnet", "agentType": "staff-engineer"})[0] == 3
    assert workflow._resolve_launch("muse", {"agentType": "executor"})[0] == 1


def test_native_muse_model_id_runs_unnamed_at_the_worker_tier(sanctioned) -> None:
    assert workflow._resolve_launch("muse", {"model": "muse-wonder-1.0"}) == (2, "muse-wonder-1.0")
    with pytest.raises(workflow.AgentFailed):
        workflow._resolve_launch("muse", {"model": "muse-no-such-model"})


def test_mapped_model_and_stamp_agree_on_reroute(sanctioned) -> None:
    options = {"tier": 4}
    assert workflow._mapped_model("muse", options) == workflow._resolve_launch("muse", options)[1]
    assert workflow._resolved_stamp("muse", options)[0] == 2


def test_other_families_unchanged(sanctioned) -> None:
    # No reroute predicate leaks into other families; existing explicit bypasses keep working.
    assert workflow._resolve_launch("claude", {"tier": 3})[0] == 3
    assert workflow._resolve_launch("codex", {"codexModel": "gpt-explicit"}) == (None, "gpt-explicit")
    assert workflow._resolve_launch("grok", {"grokModel": "grok-explicit"}) == (None, "grok-explicit")
