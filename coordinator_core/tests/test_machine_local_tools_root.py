"""temp_layout.tools_root resolves paths.tools_root and refuses, naming the key, when it is unset."""
from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core import temp_layout
from coordinator_core.machine_resolver import SettingsKeyMissing

_KEY = "paths.tools_root"
_CANON = ".agent-coordinator-settings"


@pytest.fixture
def registry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for var in ("MACHINE_LOCAL_REGISTRY_DIR", "MACHINE_LOCAL_PATHS_TOOLS_ROOT", "COORDINATOR_SETTINGS_HOME"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    ml = tmp_path / _CANON / "machine-local"
    ml.mkdir(parents=True)
    (ml / "registry.local.toml").write_text("schema_version = 1\n", encoding="utf-8")
    return ml / "registry.local.toml"


def _set(registry: Path, value: str) -> None:
    registry.write_text(f'schema_version = 1\n[paths]\ntools_root = "{value}"\n', encoding="utf-8")


def test_set_key_is_returned_and_not_created(registry, tmp_path):
    root = tmp_path / "tools"
    _set(registry, root.as_posix())
    assert temp_layout.tools_root() == root
    assert not root.exists()


def test_env_override_wins_over_registry(registry, tmp_path, monkeypatch):
    _set(registry, (tmp_path / "from-registry").as_posix())
    monkeypatch.setenv("MACHINE_LOCAL_PATHS_TOOLS_ROOT", str(tmp_path / "from-env"))
    assert temp_layout.tools_root() == tmp_path / "from-env"


@pytest.mark.parametrize("value", [None, ""])
def test_unset_or_empty_raises_naming_key_and_set_command(registry, tmp_path, value):
    if value is not None:
        _set(registry, value)
    before = sorted(tmp_path.rglob("*"))
    with pytest.raises(SettingsKeyMissing) as info:
        temp_layout.tools_root()
    assert info.value.key == _KEY
    assert _KEY in str(info.value)
    assert f"machine-local set {_KEY}" in str(info.value)
    assert sorted(tmp_path.rglob("*")) == before


def test_other_roots_do_not_stand_in(registry, tmp_path):
    registry.write_text(
        f'schema_version = 1\n[paths]\nbuild_root = "{tmp_path.as_posix()}/b"\n'
        f'scratch_root = "{tmp_path.as_posix()}/s"\n',
        encoding="utf-8",
    )
    with pytest.raises(SettingsKeyMissing):
        temp_layout.tools_root()
