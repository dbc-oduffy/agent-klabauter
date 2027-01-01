"""A DoE doctrine edit refreshes the live copy and every host slot that already carries our block or link."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from coordinator_core.hooks import derive_global_doctrine_live_copy as mod
from coordinator_core.testing import git_setup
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


def _edit(repo: Path, claude: str, rules: str = "rules v1", name: str = "AGENTS.md") -> None:
    (repo / "global-doctrine" / name).write_text(claude, encoding="utf-8")
    (repo / "global-doctrine" / "rules" / "rules.md").write_text(rules, encoding="utf-8")


def _git(repo: Path, *args: str) -> None:
    import subprocess

    git_setup.run(["git", *args], cwd=repo, check=True, capture_output=True,
                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def _track(repo: Path, *rels: str) -> None:
    """Make the repo index track each published path (placeholder content)."""
    if not (repo / ".git").exists():
        _git(repo, "init", "-q")
    for rel in rels:
        target = repo / "coordinator" / "templates" / "global-doctrine" / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("placeholder", encoding="utf-8")
        _git(repo, "add", "-f", "--", target.relative_to(repo).as_posix())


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
    assert "doctrine two" in (settings / "global-doctrine" / "AGENTS.md").read_text(encoding="utf-8")


def _published(repo: Path, name: str) -> Path:
    return repo / "coordinator" / "templates" / "global-doctrine" / name


def test_session_start_publishes_agents_md_and_never_the_retired_template(world, tmp_path):
    repo, home, settings = world
    _edit(repo, "doctrine one")
    _track(repo, "AGENTS.md")
    assert not _published(repo, "CLAUDE.md").exists()

    _session_start()

    source = (repo / "global-doctrine" / "AGENTS.md").read_bytes()
    assert not _published(repo, "CLAUDE.md").exists()
    assert _published(repo, "AGENTS.md").read_bytes() == source
    assert (tmp_path / "claude-CLAUDE.md").read_bytes() == source


def test_untracked_published_path_is_never_written_or_recreated(world, tmp_path):
    repo, home, settings = world
    _edit(repo, "doctrine one")

    result = _session_start()
    assert not _published(repo, "AGENTS.md").exists()
    assert not _published(repo, "rules/rules.md").exists()
    assert result is None or "templates/global-doctrine" not in result.prose
    assert (tmp_path / "claude-CLAUDE.md").read_text(encoding="utf-8") == "doctrine one"

    _track(repo, "AGENTS.md")
    _session_start()
    assert _published(repo, "AGENTS.md").read_text(encoding="utf-8") == "doctrine one"
    _published(repo, "AGENTS.md").unlink()
    _git(repo, "rm", "-q", "--cached", "--", "coordinator/templates/global-doctrine/AGENTS.md")
    _session_start()
    assert not _published(repo, "AGENTS.md").exists()


def test_session_start_leaves_a_tracked_retired_template_untouched(world):
    repo, home, settings = world
    _edit(repo, "doctrine one")
    _track(repo, "AGENTS.md")
    retired = _published(repo, "CLAUDE.md")
    retired.parent.mkdir(parents=True, exist_ok=True)
    retired.write_text("old template", encoding="utf-8")

    _session_start()

    assert retired.read_text(encoding="utf-8") == "old template"
    assert _published(repo, "AGENTS.md").read_text(encoding="utf-8") == "doctrine one"


def test_legacy_claude_md_source_still_publishes_under_its_own_name(world, tmp_path):
    repo, home, settings = world
    _edit(repo, "legacy doctrine", name="CLAUDE.md")
    _track(repo, "CLAUDE.md")

    _session_start()

    assert _published(repo, "CLAUDE.md").read_text(encoding="utf-8") == "legacy doctrine"
    assert not _published(repo, "AGENTS.md").exists()
    assert (tmp_path / "claude-CLAUDE.md").read_text(encoding="utf-8") == "legacy doctrine"


def test_agents_md_wins_over_legacy_claude_md_when_both_exist(world, tmp_path):
    repo, home, settings = world
    _edit(repo, "legacy doctrine", name="CLAUDE.md")
    _edit(repo, "agents doctrine")

    _session_start()

    assert (tmp_path / "claude-CLAUDE.md").read_text(encoding="utf-8") == "agents doctrine"
    assert not _published(repo, "CLAUDE.md").exists()


def test_post_tool_use_edit_of_agents_md_triggers_the_same_derivation(world, tmp_path):
    repo, home, settings = world
    _edit(repo, "doctrine one")
    _track(repo, "AGENTS.md")

    result = mod.evaluate({"hook_event_name": "PostToolUse", "tool_name": "Edit",
                           "tool_input": {"file_path": str(repo / "global-doctrine" / "AGENTS.md")}})

    assert result is not None
    assert _published(repo, "AGENTS.md").read_text(encoding="utf-8") == "doctrine one"
    assert (tmp_path / "claude-CLAUDE.md").read_text(encoding="utf-8") == "doctrine one"
    assert not _published(repo, "CLAUDE.md").exists()


def test_post_tool_use_edit_of_an_unrelated_global_doctrine_file_derives_nothing(world, tmp_path):
    repo, home, settings = world
    _edit(repo, "doctrine one")
    (repo / "global-doctrine" / "notes.md").write_text("x", encoding="utf-8")

    result = mod.evaluate({"hook_event_name": "PostToolUse", "tool_name": "Edit",
                           "tool_input": {"file_path": str(repo / "global-doctrine" / "notes.md")}})

    assert result is None
    assert not _published(repo, "AGENTS.md").exists()
    assert not (tmp_path / "claude-CLAUDE.md").exists()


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


def _shell(command: str):
    return mod.evaluate({"hook_event_name": "PostToolUse", "tool_name": "Bash", "tool_input": {"command": command}})


def test_a_shell_read_of_the_tree_leaves_an_outdated_slot_and_a_shell_edit_refreshes_it(world):
    repo, home, settings = world
    _edit(repo, "doctrine one")
    slots.refresh_live_copy(repo / "global-doctrine", settings)
    codex = _seed_slot(home, settings, ".codex/AGENTS.md", "codex", "mine\n")
    _session_start()
    rendered = settings / "global-doctrine" / slots.DOCTRINE_FILE
    older = rendered.read_text(encoding="utf-8").replace("doctrine one", "rendered by an older engine")
    rendered.write_text(older, encoding="utf-8")
    before = (rendered.read_bytes(), codex.read_bytes())

    assert _shell("grep -rn rule global-doctrine/") is None
    assert (rendered.read_bytes(), codex.read_bytes()) == before

    _edit(repo, "doctrine two")
    assert _shell("sed -i s/one/two/ global-doctrine/AGENTS.md") is not None
    assert "doctrine two" in codex.read_text(encoding="utf-8")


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
