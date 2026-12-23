"""paths.build_root through run_scratch.configured (canonical-first, per-key legacy fallback) and
through the machine-local CLI (retired legacy directory read only when an override names it)."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core import run_scratch

_KEY = "paths.build_root"
_CLI = Path(__file__).resolve().parents[2] / "coordinator" / "bin" / "machine-local.py"
_CANON = ".agent-coordinator-settings"
_LEGACY = ".coordinator-claude-settings"


def _seed(root: Path, name: str, build_root: str | None) -> Path:
    ml = root / name / "machine-local"
    ml.mkdir(parents=True)
    body = "schema_version = 1\n"
    if build_root is not None:
        body += f'[paths]\nbuild_root = "{build_root}"\n'
    (ml / "registry.local.toml").write_text(body, encoding="utf-8")
    return ml


@pytest.fixture
def homes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for var in ("MACHINE_LOCAL_REGISTRY_DIR", "MACHINE_LOCAL_PATHS_BUILD_ROOT", "COORDINATOR_SETTINGS_HOME"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    return tmp_path


def _legacy_env(monkeypatch: pytest.MonkeyPatch, root: Path) -> None:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(root / _LEGACY))


def _cli_get(root: Path, active: str, extra: dict | None = None) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.startswith("MACHINE_LOCAL_")}
    env["CLAUDE_HOME"] = str(root)
    env["COORDINATOR_SETTINGS_HOME"] = str(root / active)
    env.update(extra or {})
    return subprocess.run(
        [sys.executable, str(_CLI), "get", _KEY],
        env=env, capture_output=True, text=True, timeout=60,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def test_resolver_path_is_the_one_configured_takes(homes):
    assert run_scratch._machine_resolver() is not None


def test_legacy_home_env_build_root_only_in_canonical_resolves(homes, monkeypatch):
    _seed(homes, _CANON, "/builds-canonical")
    _seed(homes, _LEGACY, None)
    _legacy_env(monkeypatch, homes)
    assert run_scratch.configured(_KEY) == "/builds-canonical"


def test_legacy_home_env_build_root_only_in_canonical_cli(homes):
    _seed(homes, _CANON, "/builds-canonical")
    _seed(homes, _LEGACY, None)
    result = _cli_get(homes, _LEGACY)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "/builds-canonical"


def test_legacy_only_key_resolves_through_run_scratch_but_not_the_cli(homes, monkeypatch):
    _seed(homes, _CANON, None)
    _seed(homes, _LEGACY, "/builds-legacy")
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(homes / _CANON))
    assert run_scratch.configured(_KEY) == "/builds-legacy"
    result = _cli_get(homes, _CANON)
    assert result.returncode == 1, result.stderr
    assert result.stdout.strip() == ""


def test_both_homes_hold_the_key_run_scratch_takes_canonical_cli_takes_the_override(homes, monkeypatch):
    _seed(homes, _CANON, "/builds-canonical")
    _seed(homes, _LEGACY, "/builds-legacy")
    _legacy_env(monkeypatch, homes)
    assert run_scratch.configured(_KEY) == "/builds-canonical"
    result = _cli_get(homes, _LEGACY)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "/builds-legacy"


def test_registry_dir_override_wins_over_both_homes(homes, monkeypatch):
    _seed(homes, _CANON, "/builds-canonical")
    _seed(homes, _LEGACY, "/builds-legacy")
    override = _seed(homes, "private", "/builds-private")
    _legacy_env(monkeypatch, homes)
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(override))
    assert run_scratch.configured(_KEY) == "/builds-private"
    result = _cli_get(homes, _LEGACY, {"MACHINE_LOCAL_REGISTRY_DIR": str(override)})
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "/builds-private"


def test_registry_dir_override_does_not_fall_back_to_homes(homes, monkeypatch):
    _seed(homes, _CANON, "/builds-canonical")
    _seed(homes, _LEGACY, "/builds-legacy")
    override = _seed(homes, "private", None)
    _legacy_env(monkeypatch, homes)
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(override))
    assert run_scratch.configured(_KEY) is None
    result = _cli_get(homes, _LEGACY, {"MACHINE_LOCAL_REGISTRY_DIR": str(override)})
    assert result.returncode == 1
    assert "/builds-canonical" not in result.stdout


def test_key_in_neither_registry_is_unset(homes, monkeypatch):
    _seed(homes, _CANON, None)
    _seed(homes, _LEGACY, None)
    _legacy_env(monkeypatch, homes)
    assert run_scratch.configured(_KEY) is None
    assert _cli_get(homes, _LEGACY).returncode == 1
