"""codex_runner workflow `_environment` carries the drift-aware settings root."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core import _settings_home
from coordinator_core.codex_runner import workflow


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    (tmp_path / _settings_home.SETTINGS_DIR_NAME).mkdir()
    return tmp_path


def test_legacy_value_maps_to_canonical(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    legacy = home / _settings_home.LEGACY_SETTINGS_DIR_NAME
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(legacy))
    env = workflow._environment()
    assert env["COORDINATOR_SETTINGS_HOME"] == str(home / _settings_home.SETTINGS_DIR_NAME)


def test_explicit_override_is_kept(home: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    other = tmp_path / "isolated-home"
    other.mkdir()
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(other))
    assert workflow._environment()["COORDINATOR_SETTINGS_HOME"] == str(other)
