"""A DoE doctrine edit refreshes the live copy and every host slot that already carries our block or link."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from coordinator_core.hooks import derive_global_doctrine_live_copy as mod
from coordinator_core.install import host_doctrine_slots as slots

SLOTS_MODULE = "coordinator_core.install.host_doctrine_slots"


@pytest.fixture
def world(tmp_path: Path, monkeypatch):
    for var in ("CODEX_HOME", "GROK_HOME", "VIBE_HOME", "XDG_CONFIG_HOME", "CLAUDE_HOME",
                "COORDINATOR_DISABLE_MACHINE_MUTATION", "GROK_CLAUDE_AGENTS_ENABLED", "GROK_CLAUDE_RULES_ENABLED"):
        monkeypatch.delenv(var, raising=False)
    home = tmp_path / "hosthome"
    home.mkdir()
    settings = tmp_path / "settings"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings))
    repo = tmp_path / "repo"
    (repo / "global-doctrine" / "rules").mkdir(parents=True)
    (repo / "coordinator").mkdir()
    (repo / ".coordinator-dev-repo").write_text("", encoding="utf-8")
    monkeypatch.setattr(mod, "_resolve_doctrine_repo_root", lambda: repo)
    monkeypatch.setattr(mod, "_live_rules_dir", lambda: tmp_path / "claude-rules")
    monkeypatch.setattr(mod, "_live_path", lambda: tmp_path / "claude-CLAUDE.md")
    return repo, home, settings


def _edit(repo: Path, claude: str, rules: str = "rules v1") -> None:
    (repo / "global-doctrine" / "CLAUDE.md").write_text(claude, encoding="utf-8")
    (repo / "global-doctrine" / "rules" / "rules.md").write_text(rules, encoding="utf-8")


def _session_start():
    return mod.evaluate({"hook_event_name": "SessionStart"})


def _seed_slot(home: Path, settings: Path, rel: str, host: str, user_text: str) -> Path:
    path = home / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(user_text, encoding="utf-8")
    result = slots.apply_slots([host], settings, home=home)[0]
    assert result.status == "added", result
    return path


def test_edit_reaches_an_existing_block_and_keeps_user_text(world):
    repo, home, settings = world
    _edit(repo, "doctrine one")
    slots.refresh_live_copy(repo / "global-doctrine", settings)
    codex = _seed_slot(home, settings, ".codex/AGENTS.md", "codex", "my own rules\n")

    _edit(repo, "doctrine two")
    result = _session_start()

    text = codex.read_text(encoding="utf-8")
    assert "doctrine two" in text and "doctrine one" not in text
    assert text.startswith("my own rules\n")
    assert result is not None and "codex updated" in result.prose
    assert "doctrine two" in (settings / "global-doctrine" / "CLAUDE.md").read_text(encoding="utf-8")


def test_no_slot_is_created_when_none_carries_our_block(world):
    repo, home, settings = world
    _edit(repo, "doctrine one")
    (home / ".codex").mkdir()
    (home / ".gemini").mkdir()

    _session_start()

    assert not (home / ".codex" / "AGENTS.md").exists()
    assert not (home / ".gemini" / "GEMINI.md").exists()
    assert not (home / ".grok").exists()
    assert (settings / "global-doctrine" / "doctrine.md").is_file()


def test_a_user_file_without_our_block_is_left_alone(world):
    repo, home, settings = world
    _edit(repo, "doctrine one")
    agents = home / ".codex" / "AGENTS.md"
    agents.parent.mkdir()
    agents.write_text("only mine\n", encoding="utf-8")

    _session_start()

    assert agents.read_text(encoding="utf-8") == "only mine\n"


def test_no_drift_writes_nothing_and_says_nothing(world):
    repo, home, settings = world
    _edit(repo, "doctrine one")
    slots.refresh_live_copy(repo / "global-doctrine", settings)
    codex = _seed_slot(home, settings, ".codex/AGENTS.md", "codex", "mine\n")
    _session_start()
    watched = [codex, *sorted((settings / "global-doctrine").rglob("*.md"))]
    before = [(p.read_bytes(), p.stat().st_mtime_ns) for p in watched]

    assert _session_start() is None

    assert [(p.read_bytes(), p.stat().st_mtime_ns) for p in watched] == before


def test_a_grok_link_follows_the_live_copy(world):
    repo, home, settings = world
    _edit(repo, "doctrine one")
    slots.refresh_live_copy(repo / "global-doctrine", settings)
    grok = home / ".grok" / "rules" / slots.GROK_SLOT_NAME
    grok.parent.mkdir(parents=True)
    os.symlink(settings / "global-doctrine" / slots.DOCTRINE_FILE, grok)

    _edit(repo, "doctrine two")
    _session_start()

    assert os.path.islink(grok)
    assert "doctrine two" in grok.read_text(encoding="utf-8")


def test_a_failure_is_one_note_and_never_raises(world, monkeypatch):
    repo, home, settings = world
    _edit(repo, "doctrine one")

    def boom(*args, **kwargs):
        raise RuntimeError("disk on fire")

    monkeypatch.setattr(slots, "refresh_live_copy", boom)
    result = _session_start()

    assert result is not None
    assert result.prose.count("global doctrine host slots not refreshed") == 1
    assert "disk on fire" in result.prose


def test_a_half_marker_slot_is_reported_once_and_unchanged(world):
    repo, home, settings = world
    _edit(repo, "doctrine one")
    seed = slots._seed()
    codex = home / ".codex" / "AGENTS.md"
    codex.parent.mkdir()
    broken = f"mine\n{seed.DOCTRINE_BEGIN}\nstale\n"
    codex.write_text(broken, encoding="utf-8")

    result = _session_start()

    assert codex.read_text(encoding="utf-8") == broken
    assert result is not None and result.prose.count("host slots not updated") == 1
    assert "codex half-marker" in result.prose


def test_a_slot_resolving_into_the_live_copy_is_refused_not_written(world):
    repo, home, settings = world
    _edit(repo, "doctrine one")
    slots.refresh_live_copy(repo / "global-doctrine", settings)
    live_doctrine = settings / "global-doctrine" / slots.DOCTRINE_FILE
    before = live_doctrine.read_bytes()
    codex = home / ".codex" / "AGENTS.md"
    codex.parent.mkdir()
    os.symlink(live_doctrine, codex)

    result = _session_start()

    assert live_doctrine.read_bytes() == before
    assert result is not None and "codex refused" in result.prose


def test_a_non_dev_repo_changes_nothing(world):
    repo, home, settings = world
    _edit(repo, "doctrine one")
    (repo / ".coordinator-dev-repo").unlink()

    assert _session_start() is None
    assert not settings.exists()


def test_an_unrelated_edit_returns_before_importing_the_slots_module(world, monkeypatch):
    repo, home, settings = world
    _edit(repo, "doctrine one")
    monkeypatch.delitem(sys.modules, SLOTS_MODULE, raising=False)

    result = mod.evaluate({"hook_event_name": "PostToolUse", "tool_name": "Write",
                           "tool_input": {"file_path": str(repo / "elsewhere.md")}})

    assert result is None
    assert SLOTS_MODULE not in sys.modules
    assert not settings.exists()
