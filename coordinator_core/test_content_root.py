"""Tests for coordinator_core.content_root: resolution and legacy-config migration."""

from __future__ import annotations

import subprocess

import pytest

from coordinator_core import content_root as cr
from coordinator_core.machine_resolver import registry_get
from pathlib import Path

_OLD_NAME = "doe" + "_claude"
LEGACY_KEY = f"repos.{_OLD_NAME}"
LEGACY_ENGINE_KEY = f"engine.working_repos.{_OLD_NAME}"
LEGACY_POINTER = ".coordinator-content-root"  # private-name-ok: compat-fallback


@pytest.fixture
def box(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    settings = tmp_path / "settings"
    (settings / "machine-local").mkdir(parents=True)
    home.mkdir()
    for var in ("MACHINE_LOCAL_REGISTRY_DIR", "CLAUDE_PLUGIN_ROOT", "USERPROFILE"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.delenv("MACHINE_LOCAL_REPOS_CONTENT_ROOT", raising=False)
    monkeypatch.setenv("CLAUDE_HOME", str(home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cfg"))
    return settings / "machine-local"


def _registry(box, text: str) -> None:
    (box / "registry.local.toml").write_text(text, encoding="utf-8")


def test_fresh_box_writes_nothing(box) -> None:
    result = cr.migrate_legacy_config()
    assert not result.migrated
    assert cr.read_content_root() == ""
    assert sorted(p.name for p in box.iterdir()) == []


def test_legacy_pointer_only_is_migrated(box, tmp_path: Path) -> None:
    root = tmp_path / "content"
    (box / LEGACY_POINTER).write_text(str(root) + "\n", encoding="utf-8")
    before = cr.read_content_root()
    result = cr.migrate_legacy_config()
    assert before == str(root)
    assert result.migrated and result.value == str(root)
    assert registry_get(cr.CONTENT_ROOT_KEY) == str(root)
    assert (box / cr.POINTER_NAME).read_text(encoding="utf-8").strip() == str(root)
    assert (box / LEGACY_POINTER).exists()
    assert cr.read_content_root() == str(root)


def test_a_box_storing_only_the_old_registry_key_resolves_nothing(box, tmp_path: Path) -> None:
    root = tmp_path / "content"
    _registry(box, f"\"{LEGACY_KEY}\" = '{root}'\n")
    assert cr.read_content_root() == ""
    assert registry_get(cr.CONTENT_ROOT_KEY) is None
    result = cr.migrate_legacy_config()
    assert not result.migrated
    assert registry_get(cr.CONTENT_ROOT_KEY) is None
    assert not (box / cr.POINTER_NAME).exists()


def test_a_box_storing_only_the_old_engine_key_resolves_nothing(box, tmp_path: Path) -> None:
    root = tmp_path / "content"
    _registry(box, f"\"{LEGACY_ENGINE_KEY}\" = '{root}'\n")
    result = cr.migrate_legacy_config()
    assert not result.migrated
    assert registry_get(cr.ENGINE_CONTENT_ROOT_KEY) is None
    assert registry_get(cr.CONTENT_ROOT_KEY) is None


def test_empty_content_root_with_old_key_value_resolves_nothing(box, tmp_path: Path) -> None:
    root = tmp_path / "content"
    _registry(box, f"\"{cr.CONTENT_ROOT_KEY}\" = ''\n\"{LEGACY_KEY}\" = '{root}'\n")
    assert cr.read_content_root() == ""
    assert not cr.migrate_legacy_config().migrated


def test_content_root_key_wins_over_the_old_key(box, tmp_path: Path) -> None:
    mine, other = tmp_path / "mine", tmp_path / "other"
    _registry(box, f"\"{cr.CONTENT_ROOT_KEY}\" = '{mine}'\n\"{LEGACY_KEY}\" = '{other}'\n")
    assert cr.read_content_root() == str(mine)


def test_second_run_is_noop(box, tmp_path: Path) -> None:
    (box / LEGACY_POINTER).write_text(str(tmp_path / "content"), encoding="utf-8")
    assert cr.migrate_legacy_config().migrated
    snapshot = {p.name: p.read_bytes() for p in box.iterdir()}
    second = cr.migrate_legacy_config()
    assert not second.migrated and second.written == ()
    assert {p.name: p.read_bytes() for p in box.iterdir()} == snapshot


def test_migration_spawns_only_the_durable_registry_writer(box, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (box / LEGACY_POINTER).write_text(str(tmp_path / "content"), encoding="utf-8")
    spawned: list[list[str]] = []

    class _Recorded(subprocess.Popen):
        def __init__(self, args, *rest, **kwargs):
            spawned.append([str(a) for a in args])
            super().__init__(args, *rest, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", _Recorded)
    assert cr.migrate_legacy_config().migrated
    assert len(spawned) == 1 and "replace" in spawned[0] and "--expect-sha256" in spawned[0], spawned
