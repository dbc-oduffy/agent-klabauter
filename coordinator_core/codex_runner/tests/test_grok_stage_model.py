"""Workflow tiers select Grok catalogue ids and pass reasoning effort through."""
from pathlib import Path

import pytest

from coordinator_core.agent_pipe.model_tiers import resolve
from coordinator_core.codex_runner import workflow


def test_sonnet_stage_selects_the_execute_model_and_keeps_effort(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(workflow, "resolve_grok", lambda: ["/bin/grok-x"])
    argv = workflow._family_argv(
        "grok", tmp_path, model=workflow._grok_model({"model": "sonnet"}),
        effort=workflow._grok_effort({"effort": "low"}),
    )
    assert argv[argv.index("--model") + 1] == resolve("grok", 2)[1]
    assert argv[argv.index("--reasoning-effort") + 1] == "low"
    assert "--no-subagents" in argv


def test_opus_stage_selects_the_plan_model(monkeypatch: pytest.MonkeyPatch) -> None:
    assert workflow._grok_model({"model": "opus"}) == resolve("grok", 3)[1]
    assert workflow._grok_model({}) == resolve("grok", 2)[1]
    assert workflow._grok_model({"tier": 3}) == resolve("grok", 3)[1]
    assert workflow._grok_model({"tier": 3, "model": "haiku"}) == resolve("grok", 3)[1]
    assert workflow._grok_effort({}) is None
    assert workflow._grok_effort({"model": "opus"}) is None
    assert workflow._grok_effort({"model": "sonnet"}) is None
    assert workflow._grok_effort({"model": "haiku"}) is None
    assert workflow._grok_effort({"grokModel": "grok-4.6"}) is None
    assert workflow._grok_effort({"model": "sonnet", "effort": "xhigh"}) == "xhigh"


def test_null_cell_resolves_down_and_unknown_alias_and_effort_fail() -> None:
    assert workflow._grok_model({"model": "fable"}) == resolve("grok", 3)[1]
    assert workflow._grok_model({"tier": 9}) == resolve("grok", 2)[1]
    with pytest.raises(workflow.AgentFailed, match="known Workflow tier"):
        workflow._grok_model({"model": "gpt"})
    with pytest.raises(workflow.AgentFailed, match="integer tier"):
        workflow._grok_model({"tier": "3"})
    with pytest.raises(workflow.AgentFailed, match="reasoning effort"):
        workflow._grok_effort({"effort": "ultra"})


def test_explicit_grok_model_wins() -> None:
    assert workflow._grok_model({"grokModel": "grok-4.6", "model": "sonnet"}) == "grok-4.6"
