"""settings_home_child_env hands children the home settings_home() selects, keeping explicit overrides."""

from pathlib import Path

from coordinator_core._settings_home import (
    LEGACY_SETTINGS_DIR_NAME,
    SETTINGS_DIR_NAME,
    settings_home,
    settings_home_child_env,
    settings_home_child_env_with_selection,
)


def _box(monkeypatch, tmp_path):
    home = tmp_path / "home"
    (home / SETTINGS_DIR_NAME).mkdir(parents=True)
    (home / LEGACY_SETTINGS_DIR_NAME).mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("CLAUDE_HOME", raising=False)
    return home


def test_inherited_legacy_raw_value_becomes_canonical_with_drift_note(monkeypatch, tmp_path):
    home = _box(monkeypatch, tmp_path)
    legacy = str(home / LEGACY_SETTINGS_DIR_NAME)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", legacy)

    env, sel = settings_home_child_env_with_selection({"COORDINATOR_SETTINGS_HOME": legacy})

    assert env["COORDINATOR_SETTINGS_HOME"] == str(home / SETTINGS_DIR_NAME)
    assert env["COORDINATOR_SETTINGS_HOME"] == str(settings_home())
    assert sel.drift and sel.env_value == legacy and legacy in sel.note


def test_explicit_isolated_override_is_kept_as_is(monkeypatch, tmp_path):
    _box(monkeypatch, tmp_path)
    private = str(tmp_path / "private-home")
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", private)

    env, sel = settings_home_child_env_with_selection({"COORDINATOR_SETTINGS_HOME": private})

    assert env["COORDINATOR_SETTINGS_HOME"] == private
    assert sel.reason == "override" and not sel.drift
    assert settings_home_child_env({"COORDINATOR_SETTINGS_HOME": private})["COORDINATOR_SETTINGS_HOME"] == private


def test_absent_value_is_filled_with_the_parents_effective_home(monkeypatch, tmp_path):
    home = _box(monkeypatch, tmp_path)
    monkeypatch.delenv("COORDINATOR_SETTINGS_HOME", raising=False)

    env, sel = settings_home_child_env_with_selection({})

    assert env["COORDINATOR_SETTINGS_HOME"] == str(home / SETTINGS_DIR_NAME)
    assert sel.reason == "canonical" and not sel.drift
