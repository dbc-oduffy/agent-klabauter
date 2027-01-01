"""SessionStart retirement of superseded rules files by the global-doctrine deriver."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.hooks import derive_global_doctrine_live_copy as mod
from coordinator_core.testing import git_setup

RETIRED = ("context7.md", "fleet-friction-reporting.md")


@pytest.fixture(autouse=True)
def _isolated_hosts(tmp_path: Path, monkeypatch):
    for var in ("CODEX_HOME", "GROK_HOME", "VIBE_HOME", "XDG_CONFIG_HOME", "CLAUDE_HOME",
                "COORDINATOR_DISABLE_MACHINE_MUTATION"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "hosthome"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "hosthome"))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))


@pytest.fixture
def env(tmp_path: Path, monkeypatch):
    repo = tmp_path / "repo"
    (repo / "global-doctrine" / "rules").mkdir(parents=True)
    (repo / ".coordinator-dev-repo").write_text("", encoding="utf-8")
    (repo / "global-doctrine" / "AGENTS.md").write_text("doctrine", encoding="utf-8")
    (repo / "global-doctrine" / "rules" / "rules.md").write_text("r", encoding="utf-8")
    live_rules = tmp_path / "home" / "rules"
    live_rules.mkdir(parents=True)
    published = repo / "coordinator" / "templates" / "global-doctrine" / "rules"
    published.mkdir(parents=True)
    import subprocess

    def git(*args: str) -> None:
        git_setup.run(["git", *args], cwd=repo, check=True, capture_output=True,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))

    git("init", "-q")
    for name in ("rules.md", "context7.md"):
        (published / name).write_text("placeholder", encoding="utf-8")
        git("add", "-f", "--", f"coordinator/templates/global-doctrine/rules/{name}")
    (published / "context7.md").unlink()
    monkeypatch.setattr(mod, "_resolve_doctrine_repo_root", lambda: repo)
    monkeypatch.setattr(mod, "_live_rules_dir", lambda: live_rules)
    monkeypatch.setattr(mod, "_live_path", lambda: tmp_path / "home" / "CLAUDE.md")
    return repo, live_rules, published


def _session_start():
    return mod.evaluate({"hook_event_name": "SessionStart"})


def test_retires_from_live_and_published_when_untracked(env):
    repo, live, published = env
    for d in (live, published):
        for name in RETIRED:
            (d / name).write_text("old", encoding="utf-8")
    (live / "operator-own.md").write_text("keep", encoding="utf-8")

    _session_start()

    for d in (live, published):
        for name in RETIRED:
            assert not (d / name).exists()
    assert (live / "operator-own.md").exists()
    assert (live / "rules.md").exists()
    assert (published / "rules.md").exists()


def test_tracked_name_is_not_retired(env):
    repo, live, published = env
    (repo / "global-doctrine" / "rules" / "context7.md").write_text("tracked", encoding="utf-8")
    (live / "fleet-friction-reporting.md").write_text("old", encoding="utf-8")
    (published / "context7.md").write_text("stale", encoding="utf-8")

    _session_start()

    assert (live / "context7.md").read_text(encoding="utf-8") == "tracked"
    assert (published / "context7.md").read_text(encoding="utf-8") == "tracked"
    assert not (live / "fleet-friction-reporting.md").exists()


def test_installer_retired_names_pruned_from_live(env):
    repo, live, published = env
    for name in mod.RETIRED_RULE_NAMES:
        (live / name).write_text("old", encoding="utf-8")

    _session_start()

    for name in mod.RETIRED_RULE_NAMES:
        assert not (live / name).exists()


def test_non_dev_repo_retires_nothing(env, tmp_path):
    repo, live, published = env
    (repo / ".coordinator-dev-repo").unlink()
    (live / "context7.md").write_text("old", encoding="utf-8")

    assert _session_start() is None
    assert (live / "context7.md").exists()
