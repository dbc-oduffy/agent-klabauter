"""Per-key registry read in the machine-local kernel: the resolved dir, then the home default.

The retired `.coordinator-claude-settings` directory is read only when an environment variable names it.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_ENTRY = Path(__file__).resolve().parents[1] / "machine-local.py"
_KEY = "paths.scratch_root"


@pytest.fixture
def entry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("MACHINE_LOCAL_REGISTRY_DIR", raising=False)
    monkeypatch.delenv("PATHS_SCRATCH_ROOT", raising=False)
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    spec = importlib.util.spec_from_file_location("machine_local_entry_cf", _ENTRY)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _seed(root: Path, name: str, scratch: str | None) -> Path:
    ml = root / name / "machine-local"
    ml.mkdir(parents=True)
    body = "schema_version = 1\n"
    if scratch is not None:
        body += f'[paths]\nscratch_root = "{scratch}"\n'
    (ml / "registry.local.toml").write_text(body, encoding="utf-8")
    return ml


def test_legacy_home_env_resolves_key_held_only_in_canonical(entry, tmp_path, monkeypatch, capsys):
    _seed(tmp_path, ".agent-coordinator-settings", "/scratch-canonical")
    _seed(tmp_path, ".coordinator-claude-settings", None)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / ".coordinator-claude-settings"))
    assert entry.main(["get", _KEY]) == 0
    assert capsys.readouterr().out.strip() == "/scratch-canonical"


def test_key_held_only_in_retired_dir_is_unset_under_canonical_home(entry, tmp_path, monkeypatch, capsys):
    _seed(tmp_path, ".agent-coordinator-settings", None)
    _seed(tmp_path, ".coordinator-claude-settings", "/scratch-legacy")
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / ".agent-coordinator-settings"))
    assert entry.main(["get", _KEY]) == 1
    assert capsys.readouterr().out == ""


def test_canonical_value_wins_over_legacy(entry, tmp_path, monkeypatch, capsys):
    _seed(tmp_path, ".agent-coordinator-settings", "/scratch-canonical")
    _seed(tmp_path, ".coordinator-claude-settings", "/scratch-legacy")
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / ".agent-coordinator-settings"))
    assert entry.main(["get", _KEY]) == 0
    assert capsys.readouterr().out.strip() == "/scratch-canonical"


def test_override_naming_retired_dir_with_key_in_both_returns_the_override_value(entry, tmp_path, monkeypatch, capsys):
    _seed(tmp_path, ".agent-coordinator-settings", "/scratch-canonical")
    _seed(tmp_path, ".coordinator-claude-settings", "/scratch-legacy")
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / ".coordinator-claude-settings"))
    assert entry.main(["get", _KEY]) == 0
    assert capsys.readouterr().out.strip() == "/scratch-legacy"


def test_key_in_neither_names_only_the_canonical_registry(entry, tmp_path, monkeypatch, capsys):
    canonical = _seed(tmp_path, ".agent-coordinator-settings", None)
    legacy = _seed(tmp_path, ".coordinator-claude-settings", None)
    monkeypatch.delenv("COORDINATOR_SETTINGS_HOME", raising=False)
    assert entry.main(["get", _KEY]) == 1
    cap = capsys.readouterr()
    assert cap.out == ""
    assert f"machine-local: {_KEY} not set; checked {canonical}" in cap.err
    assert str(legacy) not in cap.err
    assert entry.main(["require", _KEY]) != 0
    err = capsys.readouterr().err
    assert f"settings-key-missing: {_KEY}" in err
    assert str(canonical) in err and str(legacy) not in err


def test_registry_dir_override_reads_only_that_dir(entry, tmp_path, monkeypatch, capsys):
    only = _seed(tmp_path, "only", None)
    _seed(tmp_path, ".coordinator-claude-settings", "/scratch-legacy")
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(only))
    assert entry.main(["get", _KEY]) == 1
    capsys.readouterr()


def test_build_root_held_only_in_canonical_resolves_under_legacy_home_env(entry, tmp_path, monkeypatch, capsys):
    canonical = tmp_path / ".agent-coordinator-settings" / "machine-local"
    legacy = tmp_path / ".coordinator-claude-settings" / "machine-local"
    canonical.mkdir(parents=True)
    legacy.mkdir(parents=True)
    (canonical / "registry.local.toml").write_text(
        'schema_version = 1\n[paths]\nscratch_root = "/s"\nbuild_root = "/builds"\n', encoding="utf-8"
    )
    (legacy / "registry.local.toml").write_text("schema_version = 1\n", encoding="utf-8")
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / ".coordinator-claude-settings"))
    assert entry.main(["get", "paths.build_root"]) == 0
    assert capsys.readouterr().out.strip() == "/builds"
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(legacy))
    assert entry.main(["get", "paths.build_root"]) == 1
