"""agent-klabauter.registry.content_root_stale: probe verdicts, toml registration, and the CLI printing the fix line."""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
_BIN_PROBE = _REPO_ROOT / "bin" / "agent-klabauter-doctor-probe.py"
OLD = "doe" + "_claude"
OLD_ENV = "REPO_" + OLD.upper()


def _load():
    key = "agent_klabauter_doctor_probe_content_root_stale_unit"
    spec = importlib.util.spec_from_file_location(key, _BIN_PROBE)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[key] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def box(tmp_path, monkeypatch):
    reg = tmp_path / "machine-local"
    reg.mkdir()
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    monkeypatch.delenv(OLD_ENV, raising=False)
    return reg


def test_old_key_only_is_degraded_with_the_exact_command(box):
    (box / "registry.toml").write_text(f'[repos]\n{OLD} = "/x/content"\n', encoding="utf-8")
    mod = _load()
    result = mod._run_probe_content_root_stale(None)
    assert result.status == mod._DEGRADED
    assert result.required is False
    assert 'machine-local set repos.content_root "/x/content"' in result.detail


def test_old_env_var_is_degraded_with_the_unset_line_and_value_unused(box, monkeypatch):
    (box / "registry.toml").write_text("", encoding="utf-8")
    monkeypatch.setenv(OLD_ENV, "/ignored")
    mod = _load()
    result = mod._run_probe_content_root_stale(None)
    assert result.status == mod._DEGRADED
    assert f"unset {OLD_ENV}" in result.detail
    assert "/ignored" not in json.dumps(result.data) + result.detail


def test_clean_box_passes(box):
    (box / "registry.toml").write_text('[repos]\ncontent_root = "/n"\n', encoding="utf-8")
    mod = _load()
    assert mod._run_probe_content_root_stale(None).status == mod._PASS


def test_probe_is_registered_in_toml_and_run_probes():
    toml_text = (_REPO_ROOT / "bin" / "doctor-probes.toml").read_text(encoding="utf-8")
    assert 'id = "agent-klabauter.registry.content_root_stale"' in toml_text
    src = _BIN_PROBE.read_text(encoding="utf-8")
    assert "_add(_CONTENT_ROOT_STALE_PROBE, _run_probe_content_root_stale, agent_klabauter_root)" in src


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_cli_prints_the_set_command_for_an_old_key_only_registry(box):
    (box / "registry.toml").write_text(f'[repos]\n{OLD} = "/x/content"\n', encoding="utf-8")
    import os

    env = dict(os.environ)
    env["MACHINE_LOCAL_REGISTRY_DIR"] = str(box)
    env["COORDINATOR_SETTINGS_HOME"] = str(box.parent)
    env["COORDINATOR_ENGINE_ROOT"] = str(_REPO_ROOT)
    env["REPO_PROJECT_MAKIMA"] = str(_REPO_ROOT)
    env.pop(OLD_ENV, None)
    proc = subprocess.run(
        [sys.executable, str(_BIN_PROBE)],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    probes = {p["probe"]: p for p in json.loads(proc.stdout)["probes"]}
    stale = probes["agent-klabauter.registry.content_root_stale"]
    assert stale["status"] == "DEGRADED", proc.stdout + proc.stderr
    assert 'machine-local set repos.content_root "/x/content"' in stale["detail"]
