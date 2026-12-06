"""The forbidden-real-home guard refuses the home and anything beneath it."""

import pytest

from coordinator_core._settings_home import (
    FORBID_REAL_SETTINGS_HOME_ENV,
    RealSettingsHomeLeakError,
    _check_not_the_forbidden_real_home,
)
from pathlib import Path


def test_child_path_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = tmp_path / "real" / ".coordinator-claude-settings"
    monkeypatch.setenv(FORBID_REAL_SETTINGS_HOME_ENV, str(real))
    with pytest.raises(RealSettingsHomeLeakError):
        _check_not_the_forbidden_real_home(real / "machine-local" / "engine-records")
    with pytest.raises(RealSettingsHomeLeakError):
        _check_not_the_forbidden_real_home(real)


def test_either_name_is_refused_whichever_one_is_seeded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    new = tmp_path / "real" / ".agent-coordinator-settings"
    legacy = tmp_path / "real" / ".coordinator-claude-settings"
    for seeded in (new, legacy):
        monkeypatch.setenv(FORBID_REAL_SETTINGS_HOME_ENV, str(seeded))
        for refused in (new, legacy, new / "machine-local", legacy / "machine-local"):
            with pytest.raises(RealSettingsHomeLeakError):
                _check_not_the_forbidden_real_home(refused)
        _check_not_the_forbidden_real_home(tmp_path / "other" / ".agent-coordinator-settings")
        _check_not_the_forbidden_real_home(tmp_path / "other" / ".coordinator-claude-settings")


def test_sibling_and_unset_pass(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = tmp_path / "real" / ".coordinator-claude-settings"
    monkeypatch.setenv(FORBID_REAL_SETTINGS_HOME_ENV, str(real))
    _check_not_the_forbidden_real_home(tmp_path / "other" / ".coordinator-claude-settings")
    _check_not_the_forbidden_real_home(tmp_path / "real" / ".coordinator-claude-settings-x")
    monkeypatch.delenv(FORBID_REAL_SETTINGS_HOME_ENV)
    _check_not_the_forbidden_real_home(real / "child")
