"""Plugin-qualified agentTypes in a Workflow script resolve from their own plugin's definition."""

import json
from pathlib import Path

import pytest

from coordinator_core.hooks import block_workflow_unmodeled_agent as bwua

SCRIPT = "await agent('p', {agentType: 'game-dev:staff-game-dev', label: 'x'})"


@pytest.fixture(autouse=True)
def _agents(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    agents = tmp_path / "coord-agents"
    agents.mkdir()
    (agents / "worker.md").write_text("---\nname: worker\nmodel: opus\n---\nb\n", encoding="utf-8")
    monkeypatch.setattr(bwua, "_agents_dir", lambda: agents)


def _plugin(home: Path, model: str | None, version: str = "1.2.0") -> Path:
    root = home / ".claude" / "plugins" / "cache" / "mk" / "game-dev" / version
    (root / "agents").mkdir(parents=True)
    (root / ".claude-plugin").mkdir()
    (root / ".claude-plugin" / "plugin.json").write_text(json.dumps({"version": version}), encoding="utf-8")
    pin = f"model: {model}\n" if model else ""
    definition = root / "agents" / "staff-game-dev.md"
    definition.write_text(f"---\nname: staff-game-dev\n{pin}---\nb\n", encoding="utf-8")
    return definition


def test_tmp_plugin_declaring_opus_resolves_frontier_with_source_and_version(tmp_path: Path) -> None:
    definition = _plugin(tmp_path, "opus")
    record = bwua.plugin_role_resolutions(SCRIPT, home=str(tmp_path))["game-dev:staff-game-dev"]
    assert record["outcome"] == "resolved"
    assert record["source"] == str(definition)
    assert record["version"] == "1.2.0"
    assert (record["family"], record["model"], record["tier_label"]) == ("claude", "opus", "frontier")


def test_sonnet_plugin_is_standard_not_frontier(tmp_path: Path) -> None:
    _plugin(tmp_path, "sonnet")
    record = bwua.plugin_role_resolutions(SCRIPT, home=str(tmp_path))["game-dev:staff-game-dev"]
    assert (record["model"], record["tier_label"]) == ("sonnet", "standard")


def test_missing_definition_is_unmodeled_with_no_source(tmp_path: Path) -> None:
    record = bwua.plugin_role_resolutions(SCRIPT, home=str(tmp_path))["game-dev:staff-game-dev"]
    assert record["outcome"] == "unmodeled"
    assert record["source"] is None
    assert record["model"] == bwua.DEFAULT_AGENT_MODEL


def test_definition_without_a_model_pin_is_unmodeled(tmp_path: Path) -> None:
    _plugin(tmp_path, None)
    record = bwua.plugin_role_resolutions(SCRIPT, home=str(tmp_path))["game-dev:staff-game-dev"]
    assert record["outcome"] == "unmodeled"


def test_coordinator_and_unqualified_types_are_not_plugin_roles(tmp_path: Path) -> None:
    script = "agent('a', {agentType: 'coordinator:worker'}); agent('b', {agentType: 'plain'})"
    assert bwua.plugin_role_resolutions(script, home=str(tmp_path)) == {}


def _payload(script: str) -> dict:
    return {"tool_name": "Workflow", "tool_input": {"script": script}}


def test_handler_pins_plugin_role_to_its_definition_and_reports_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _plugin(tmp_path, "opus")
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    out = bwua._handler(_payload(SCRIPT))["hookSpecificOutput"]
    assert '"game-dev:staff-game-dev": {"model": "opus", "tier": 3}' in out["updatedInput"]["script"]
    assert "game-dev:staff-game-dev: resolved" in out["additionalContext"]
    assert "version=1.2.0" in out["additionalContext"] and "(frontier)" in out["additionalContext"]


def test_handler_reports_missing_definition_unmodeled_and_pins_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    out = bwua._handler(_payload(SCRIPT))["hookSpecificOutput"]
    assert "game-dev:staff-game-dev: unmodeled" in out["additionalContext"]
    assert "game-dev:staff-game-dev" not in out["updatedInput"]["script"].split("function __agentTier")[1]


def test_coordinator_only_script_stays_silent_and_frontier_table_unchanged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    out = bwua._handler(_payload("agent('a', {agentType: 'coordinator:worker'})"))["hookSpecificOutput"]
    assert "additionalContext" not in out
    assert '"coordinator:worker": {"model": "opus", "tier": 3}' in out["updatedInput"]["script"]
