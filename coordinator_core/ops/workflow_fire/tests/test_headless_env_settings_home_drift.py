"""The headless worker env carries the drift-aware settings root, never a raw stale legacy value."""
from __future__ import annotations

from coordinator_core import _settings_home as sh
from coordinator_core.ops.workflow_fire import headless_agents


def _home(tmp_path, monkeypatch):
    base = tmp_path / "home"
    (base / sh.SETTINGS_DIR_NAME).mkdir(parents=True)
    (base / sh.LEGACY_SETTINGS_DIR_NAME).mkdir()
    monkeypatch.setenv("CLAUDE_HOME", str(base))
    return base


def test_legacy_value_with_canonical_present_becomes_canonical(tmp_path, monkeypatch):
    base = _home(tmp_path, monkeypatch)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(base / sh.LEGACY_SETTINGS_DIR_NAME))
    env = headless_agents._environment()
    assert env["COORDINATOR_SETTINGS_HOME"] == str(base / sh.SETTINGS_DIR_NAME)


def test_explicit_non_legacy_override_is_kept(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch)
    private = tmp_path / "private-home"
    private.mkdir()
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(private))
    env = headless_agents._environment()
    assert env["COORDINATOR_SETTINGS_HOME"] == str(private)


def test_absent_value_stays_absent(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch)
    monkeypatch.delenv("COORDINATOR_SETTINGS_HOME", raising=False)
    assert "COORDINATOR_SETTINGS_HOME" not in headless_agents._environment()
