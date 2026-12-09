"""Inherited legacy COORDINATOR_SETTINGS_HOME is drift (canonical wins); an explicit override is kept and never rewritten."""
from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core import _settings_home as sh


@pytest.fixture
def base(tmp_path, monkeypatch) -> Path:
    home = tmp_path / "home"
    (home / sh.SETTINGS_DIR_NAME).mkdir(parents=True)
    (home / sh.LEGACY_SETTINGS_DIR_NAME).mkdir()
    monkeypatch.setenv("CLAUDE_HOME", str(home))
    monkeypatch.delenv("COORDINATOR_SETTINGS_HOME", raising=False)
    return home


def test_inherited_legacy_env_resolves_canonical_with_a_drift_note_naming_the_env_value(base, monkeypatch):
    legacy = str(base / sh.LEGACY_SETTINGS_DIR_NAME)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", legacy)
    sel = sh.settings_home_selection()
    assert sel.root == base / sh.SETTINGS_DIR_NAME
    assert sel.reason == "drift" and sel.drift
    assert legacy in sel.note and "drift" in sel.note
    assert sh.settings_home() == base / sh.SETTINGS_DIR_NAME


def test_explicit_isolated_override_is_kept_reported_as_override_with_no_drift(base, monkeypatch):
    private = base.parent / "private-settings"
    private.mkdir()
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(private))
    sel = sh.settings_home_selection()
    assert sel.root == private
    assert sel.reason == "override" and not sel.drift
    assert str(private) in sel.note and "drift:" not in sel.note
    assert sh.settings_home() == private


def test_override_named_like_a_canonical_sibling_is_not_rewritten(base, monkeypatch):
    other = base.parent / "elsewhere" / sh.SETTINGS_DIR_NAME
    other.mkdir(parents=True)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(other))
    sel = sh.settings_home_selection()
    assert (sel.root, sel.reason) == (other, "override")


def test_legacy_override_without_a_canonical_home_is_the_fallback_not_drift(tmp_path, monkeypatch):
    home = tmp_path / "legacy-only"
    (home / sh.LEGACY_SETTINGS_DIR_NAME).mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_HOME", str(home))
    legacy = home / sh.LEGACY_SETTINGS_DIR_NAME
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(legacy))
    sel = sh.settings_home_selection()
    assert sel.root == legacy and not sel.drift


def test_child_env_replaces_an_inherited_legacy_raw_value_with_the_canonical_home(base, monkeypatch):
    legacy = str(base / sh.LEGACY_SETTINGS_DIR_NAME)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", legacy)
    env = sh.settings_home_child_env({"COORDINATOR_SETTINGS_HOME": legacy})
    assert env["COORDINATOR_SETTINGS_HOME"] == str(base / sh.SETTINGS_DIR_NAME)
    assert env["COORDINATOR_SETTINGS_HOME"] == str(sh.settings_home())


def test_child_env_keeps_an_explicit_isolated_override_as_is(base, monkeypatch):
    private = base.parent / "private-settings"
    private.mkdir()
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(private))
    env = sh.settings_home_child_env({"COORDINATOR_SETTINGS_HOME": str(private)})
    assert env["COORDINATOR_SETTINGS_HOME"] == str(private)
