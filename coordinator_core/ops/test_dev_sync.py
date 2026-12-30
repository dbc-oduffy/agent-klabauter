"""Characterization + parity tests for coordinator_core.ops.dev_sync.

Port source: coordinator/dist/publish-repo-setup/dev-sync.sh (coordinator-content-repo, ~115 lines).
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from coordinator_core.install.plugin_cache_sessions import BoundSession
from coordinator_core.ops import dev_sync
from coordinator_core.ops.dev_sync import main


def _make_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    plugin_dir = repo / "plugins" / "coordinator" / ".claude-plugin"
    plugin_dir.mkdir(parents=True)
    (plugin_dir / "plugin.json").write_text(json.dumps({"name": "coordinator", "version": "1.2.3"}))
    skills = repo / "plugins" / "coordinator" / "skills"
    skills.mkdir(parents=True)
    (skills / "foo.md").write_text("test\n")

    no_version = repo / "plugins" / "other-noversion"
    no_version.mkdir(parents=True)
    (no_version / "readme.md").write_text("x\n")

    return repo


_MARKET = "agent-coordinator"


def _register_marketplace(home: Path, name: str) -> None:
    plugins = home / ".claude" / "plugins"
    location = plugins / "marketplaces" / name
    (location / ".claude-plugin").mkdir(parents=True)
    (location / ".claude-plugin" / "marketplace.json").write_text(
        json.dumps({"name": name, "plugins": [{"name": "coordinator"}]}), encoding="utf-8"
    )
    (plugins / "known_marketplaces.json").write_text(
        json.dumps({name: {"installLocation": str(location)}}), encoding="utf-8"
    )


@pytest.fixture
def bare_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: home)
    return home


@pytest.fixture
def fake_home(bare_home):
    _register_marketplace(bare_home, _MARKET)
    return bare_home


@pytest.fixture(autouse=True)
def _no_bound_sessions(monkeypatch):
    monkeypatch.setattr(dev_sync, "sessions_bound_to", lambda *a, **k: [])
    monkeypatch.setattr(dev_sync, "prune_dead_bindings", lambda *a, **k: 0)


def _stale_cache(repo: Path, home: Path) -> Path:
    cache_target = home / ".claude" / "plugins" / "cache" / _MARKET / "coordinator" / "1.2.3"
    cache_target.mkdir(parents=True)
    (cache_target / "stale.txt").write_text("old\n")
    return cache_target


def test_live_session_holds_prune_and_reports(tmp_path, fake_home, monkeypatch, capsys):
    repo = _make_repo(tmp_path)
    monkeypatch.setenv("DEV_SYNC_REPO_ROOT", str(repo))
    cache_target = _stale_cache(repo, fake_home)
    session = BoundSession("sid-1", "proj-a", 4242, 1.0, str(cache_target), "bound")
    monkeypatch.setattr(dev_sync, "sessions_bound_to", lambda *a, **k: [session])

    assert main(["coordinator"]) == 0

    out = capsys.readouterr().out
    assert (cache_target / "stale.txt").is_file()
    assert not (cache_target / "skills" / "foo.md").exists()
    assert "HELD: coordinator (1.2.3) — cache untouched, 1 bound session(s)" in out
    assert "SYNC" not in out
    assert "sid-1" in out
    assert "relaunch these sessions, then re-run dev-sync" in out


def test_no_live_session_prunes_stale_and_prunes_bindings(tmp_path, fake_home, monkeypatch, capsys):
    repo = _make_repo(tmp_path)
    monkeypatch.setenv("DEV_SYNC_REPO_ROOT", str(repo))
    cache_target = _stale_cache(repo, fake_home)
    calls = []
    monkeypatch.setattr(dev_sync, "prune_dead_bindings", lambda *a, **k: calls.append(1) or 0)

    assert main(["coordinator"]) == 0

    assert not (cache_target / "stale.txt").exists()
    assert "HELD" not in capsys.readouterr().out
    assert calls == [1]


def test_sync_all_creates_cache_and_skips_no_version(tmp_path, fake_home, monkeypatch, capsys):
    repo = _make_repo(tmp_path)
    monkeypatch.setenv("DEV_SYNC_REPO_ROOT", str(repo))

    rc = main([])

    assert rc == 0
    out = capsys.readouterr().out
    assert "NEW:  coordinator (1.2.3)" in out
    assert "SYNC: coordinator (1.2.3) — 2 files" in out
    assert "SKIP: other-noversion (no .claude-plugin/plugin.json)" in out

    cache_target = fake_home / ".claude" / "plugins" / "cache" / _MARKET / "coordinator" / "1.2.3"
    assert (cache_target / "skills" / "foo.md").read_text() == "test\n"
    assert (cache_target / ".claude-plugin" / "plugin.json").is_file()


def test_sync_lands_in_the_registered_marketplace_cache(tmp_path, fake_home, monkeypatch, capsys):
    repo = _make_repo(tmp_path)
    monkeypatch.setenv("DEV_SYNC_REPO_ROOT", str(repo))

    assert main(["coordinator"]) == 0

    cache = fake_home / ".claude" / "plugins" / "cache"
    assert (cache / _MARKET / "coordinator" / "1.2.3" / "skills" / "foo.md").is_file()
    assert sorted(p.name for p in cache.iterdir()) == [_MARKET]


def test_no_registered_marketplace_fails_without_writing(tmp_path, bare_home, monkeypatch, capsys):
    repo = _make_repo(tmp_path)
    monkeypatch.setenv("DEV_SYNC_REPO_ROOT", str(repo))

    assert main([]) == 1

    captured = capsys.readouterr()
    assert "ERROR: no registered marketplace ships the coordinator plugin" in captured.err
    assert "SYNC" not in captured.out
    assert not (bare_home / ".claude" / "plugins" / "cache").exists()


def test_sync_specific_target_missing_source_dir_skips(tmp_path, fake_home, monkeypatch, capsys):
    repo = _make_repo(tmp_path)
    monkeypatch.setenv("DEV_SYNC_REPO_ROOT", str(repo))

    rc = main(["nonexistent-plugin"])

    assert rc == 0
    out = capsys.readouterr().out
    assert "SKIP: nonexistent-plugin (source dir not found)" in out


def test_orphaned_at_marker_preserved_across_resync(tmp_path, fake_home, monkeypatch, capsys):
    repo = _make_repo(tmp_path)
    monkeypatch.setenv("DEV_SYNC_REPO_ROOT", str(repo))

    assert main(["coordinator"]) == 0
    cache_target = fake_home / ".claude" / "plugins" / "cache" / _MARKET / "coordinator" / "1.2.3"
    (cache_target / ".orphaned_at").write_text("2026-01-01T00:00:00Z")

    (repo / "plugins" / "coordinator" / "skills" / "foo.md").write_text("test\nnew-content\n")

    rc = main(["coordinator"])
    assert rc == 0

    assert (cache_target / ".orphaned_at").read_text() == "2026-01-01T00:00:00Z"
    assert (cache_target / "skills" / "foo.md").read_text() == "test\nnew-content\n"


def test_no_plugins_dir_at_all_no_op(tmp_path, fake_home, monkeypatch, capsys):
    repo = tmp_path / "repo2"
    repo.mkdir()
    monkeypatch.setenv("DEV_SYNC_REPO_ROOT", str(repo))

    rc = main([])

    assert rc == 0
    out = capsys.readouterr().out
    assert "Done." in out


def test_cache_target_safety_guard_rejects_outside_expected_prefix(tmp_path, fake_home, monkeypatch):
    """Mirrors the bash oracle's issue-#13 safety guard: refuse to wipe a
    cache_target that isn't under $HOME/.claude/plugins/cache."""
    repo = _make_repo(tmp_path)
    monkeypatch.setenv("DEV_SYNC_REPO_ROOT", str(repo))

    from coordinator_core.ops.dev_sync import _sync_plugin

    foreign_cache_dir = tmp_path / "not-under-home"
    foreign_cache_dir.mkdir()

    with pytest.raises(SystemExit) as exc_info:
        _sync_plugin("coordinator", repo / "plugins", foreign_cache_dir)

    assert exc_info.value.code == 1
