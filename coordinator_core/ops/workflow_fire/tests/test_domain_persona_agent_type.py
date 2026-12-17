"""A review's domain dispatch names a plugin persona (game-dev:staff-game-dev); both headless runners must load it
(ue-56 W4 fire 6411d58c: AgentFailed unsupported agentType at review)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.codex_runner import workflow
from coordinator_core.hooks import block_unenumerated_agent_type as roster
from coordinator_core.ops.workflow_fire import headless_agents

RUNNERS = (headless_agents, workflow)


@pytest.mark.parametrize("mod", RUNNERS)
def test_installed_plugin_persona_loads(mod, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    found = tmp_path / "staff-game-dev.md"
    found.write_text("You are the Game Dev Reviewer.", encoding="utf-8")
    monkeypatch.setattr(roster, "plugin_agent_model", lambda t: (None, found) if t == "game-dev:staff-game-dev" else (None, None))
    assert mod._persona("game-dev:staff-game-dev") == "You are the Game Dev Reviewer."


def test_headless_persona_uses_body_without_frontmatter(tmp_path, monkeypatch):
    found = tmp_path / "staff-game-dev.md"
    found.write_text("---\nname: staff-game-dev\nmodel: sonnet\n---\nYou are the Game Dev Reviewer.\n---\nBody continues.\n",
                     encoding="utf-8")
    monkeypatch.setattr(roster, "plugin_agent_model", lambda _: ("sonnet", found))
    assert headless_agents._persona("game-dev:staff-game-dev") == "You are the Game Dev Reviewer.\n---\nBody continues.\n"


@pytest.mark.parametrize("mod", RUNNERS)
def test_absent_plugin_persona_is_missing_not_unsupported(mod, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(roster, "plugin_agent_model", lambda t: (None, tmp_path / "absent.md"))
    with pytest.raises(mod.AgentFailed, match="agent definition missing"):
        mod._persona("game-dev:staff-game-dev")


@pytest.mark.parametrize("mod", RUNNERS)
@pytest.mark.parametrize("bad", ["../../escape", "game-dev:../x", "Game:Dev", "a:b:c"])
def test_path_shaped_types_stay_unsupported(mod, bad) -> None:
    with pytest.raises(mod.AgentFailed, match="unsupported agentType"):
        mod._persona(bad)


def _stale_cache_and_marketplace_source(home: Path) -> Path:
    plugins = home / ".claude" / "plugins"
    cache = plugins / "cache" / "mkt" / "rag-ue" / "0.1.0" / "agents"
    cache.mkdir(parents=True)
    (cache / "belt.md").write_text("---\nmodel: sonnet\n---\nSTALE CACHE TEXT\n", encoding="utf-8")
    source_root = plugins / "marketplaces" / "mkt" / "plugins" / "rag-ue"
    (source_root / "agents").mkdir(parents=True)
    source = source_root / "agents" / "belt.md"
    source.write_text("---\nmodel: opus\n---\nCURRENT SOURCE TEXT\n", encoding="utf-8")
    (source_root / ".claude-plugin").mkdir()
    (source_root / ".claude-plugin" / "plugin.json").write_text('{"name": "rag-ue", "version": "0.2.0"}', encoding="utf-8")
    (plugins / "installed_plugins.json").write_text(
        json.dumps({"version": 2, "plugins": {"rag-ue@mkt": [{"installPath": str(cache.parent), "version": "0.1.0"}]}}),
        encoding="utf-8",
    )
    return source


@pytest.mark.parametrize("mod", RUNNERS)
def test_stale_cache_persona_composes_the_newer_source_and_records_path_and_version(
    mod, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _stale_cache_and_marketplace_source(tmp_path)
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    persona = mod._persona("rag-ue:belt")
    assert "CURRENT SOURCE TEXT" in persona
    assert "STALE CACHE TEXT" not in persona
    label = mod._persona_source("rag-ue:belt")
    assert source.as_posix() in label
    assert "version 0.2.0" in label
    assert "claude plugin update rag-ue" in label


@pytest.mark.parametrize("mod", RUNNERS)
def test_refire_rereads_a_definition_changed_since_compose(mod, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    definition = tmp_path / "belt.md"
    definition.write_text("OLD DEFINITION: write only envelopes.json", encoding="utf-8")
    monkeypatch.setattr(roster, "plugin_agent_model", lambda t: (None, definition) if t == "rag-ue:belt" else (None, None))
    composed = mod._persona("rag-ue:belt")
    assert "OLD DEFINITION" in composed

    definition.write_text("NEW DEFINITION: may write corpus-basis.md", encoding="utf-8")
    refired = mod._persona("rag-ue:belt")
    assert "NEW DEFINITION" in refired
    assert "OLD DEFINITION" not in refired


@pytest.mark.parametrize("mod", RUNNERS)
def test_refire_prompt_carries_the_current_definition_not_the_composed_copy(
    mod, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    definition = tmp_path / "belt.md"
    monkeypatch.setattr(roster, "plugin_agent_model", lambda t: (None, definition) if t == "rag-ue:belt" else (None, None))

    class _Stop(Exception):
        pass

    def _stop(*args, **kwargs):
        raise _Stop

    monkeypatch.setattr(mod, "preflight_auth", _stop)
    if hasattr(mod, "_host_os_name"):
        monkeypatch.setattr(mod, "_host_os_name", lambda: "posix")
    repo = tmp_path / "repo"
    repo.mkdir()
    options = {"agentType": "rag-ue:belt"}

    definition.write_text("OLD DEFINITION", encoding="utf-8")
    first = tmp_path / "first"
    with pytest.raises(_Stop):
        mod.run_agent("do the thing", options, repo_root=repo, artifact_dir=first, backend="codex")
    assert "OLD DEFINITION" in (first / "prompt.txt").read_text(encoding="utf-8")

    definition.write_text("NEW DEFINITION", encoding="utf-8")
    second = tmp_path / "second"
    with pytest.raises(_Stop):
        mod.run_agent("do the thing", options, repo_root=repo, artifact_dir=second, backend="codex")
    prompt = (second / "prompt.txt").read_text(encoding="utf-8")
    assert "NEW DEFINITION" in prompt
    assert "OLD DEFINITION" not in prompt


@pytest.mark.parametrize("mod", RUNNERS)
def test_content_root_persona_has_no_plugin_source_label(mod) -> None:
    assert mod._persona_source("coordinator:executor") == ""
    assert mod._persona_source(None) == ""


@pytest.mark.parametrize("mod", RUNNERS)
def test_run_agent_prompt_header_carries_source_path_and_version(
    mod, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _stale_cache_and_marketplace_source(tmp_path)
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))

    class _Stop(Exception):
        pass

    def _stop(*args, **kwargs):
        raise _Stop

    monkeypatch.setattr(mod, "preflight_auth", _stop)
    if hasattr(mod, "_host_os_name"):
        monkeypatch.setattr(mod, "_host_os_name", lambda: "posix")
    artifact = tmp_path / "art"
    repo = tmp_path / "repo"
    repo.mkdir()
    with pytest.raises(_Stop):
        mod.run_agent("do the thing", {"agentType": "rag-ue:belt"}, repo_root=repo, artifact_dir=artifact, backend="codex")
    prompt = (artifact / "prompt.txt").read_text(encoding="utf-8")
    assert "Agent definition (rag-ue:belt; source " in prompt
    assert source.as_posix() in prompt
    assert "version 0.2.0" in prompt
    assert "CURRENT SOURCE TEXT" in prompt and "STALE CACHE TEXT" not in prompt
