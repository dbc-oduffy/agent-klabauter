"""The engine test leg applies a repo's declared gate env at every pytest env site and refuses when it fails."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from coordinator_core.ops import test_leg_run as tlr

TARGET = "tests/test_pinned.py::test_sees_pin"


def _repo(tmp_path: Path, *, declare: bool, script: str | None = None) -> Path:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "pin" / "pinned_marker").mkdir(parents=True)
    (repo / "pin" / "pinned_marker" / "__init__.py").write_text("VALUE = 'pinned'\n", encoding="utf-8")
    (repo / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (repo / "coordinator.local.md").write_text(
        f'---\ntargeted_test_python: "{Path(sys.executable).as_posix()}"\n---\n', encoding="utf-8")
    (repo / "tests" / "test_pinned.py").write_text(
        "def test_sees_pin():\n    import pinned_marker\n    assert pinned_marker.VALUE == 'pinned'\n",
        encoding="utf-8")
    if declare:
        (repo / "pyproject.toml").write_text('[tool.coordinator.test_leg]\ngate_env = "gate_env.py"\n', encoding="utf-8")
        body = script if script is not None else (
            "import json, pathlib\n"
            "print(json.dumps({'pythonpath_prepend': [str(pathlib.Path(__file__).parent / 'pin')], 'env': {}}))\n")
        (repo / "gate_env.py").write_text(body, encoding="utf-8")
    return repo


def _run(repo: Path, monkeypatch) -> dict:
    monkeypatch.chdir(repo)
    monkeypatch.delenv("PYTHONPATH", raising=False)
    return tlr.run([TARGET], base_sha=None, head_sha=None, base_export_out=None, budget_s=120, cwd=str(repo))


def test_a_declared_gate_env_gives_the_leg_the_pinned_import(tmp_path, monkeypatch):
    data = _run(_repo(tmp_path, declare=True), monkeypatch)
    assert (data["tests_run"], data["status"]) == (1, "pass")


def test_without_the_key_the_same_test_does_not_see_the_pin(tmp_path, monkeypatch):
    data = _run(_repo(tmp_path, declare=False), monkeypatch)
    assert data["status"] != "pass" and data["failing"]


def test_a_failing_gate_script_refuses_and_runs_no_pytest(tmp_path, monkeypatch):
    repo = _repo(tmp_path, declare=True, script="import sys\nsys.stderr.write('pin export broke')\nsys.exit(4)\n")
    data = _run(repo, monkeypatch)
    assert data["status"] == "error" and data["leg_type"] == "test_infra"
    assert data[tlr.LEG_INFRA_FAULT_KEY].startswith("repo_gate_env_refused:")
    assert "pin export broke" in data[tlr.LEG_INFRA_FAULT_KEY]
    assert data["tests_run"] == 0


def test_gate_env_is_applied_last_ahead_of_a_mirror_pythonpath(tmp_path, monkeypatch):
    repo = _repo(tmp_path, declare=True)
    monkeypatch.setattr(tlr, "_LEG_ROOT", [repo])
    tlr.repo_gate_env.clear_cache()
    mirror_env = {"PYTHONPATH": str(tmp_path / "mirror")}
    out = tlr._gate_env(mirror_env)
    parts = out["PYTHONPATH"].split(os.pathsep)
    assert parts[0] == str(repo / "pin") and parts[1] == str(tmp_path / "mirror")


def test_undeclared_repo_env_is_unchanged(tmp_path, monkeypatch):
    repo = _repo(tmp_path, declare=False)
    monkeypatch.setattr(tlr, "_LEG_ROOT", [repo])
    tlr.repo_gate_env.clear_cache()
    env = {"PYTHONPATH": "x", "A": "1"}
    assert tlr._gate_env(env) == env


@pytest.mark.parametrize("site", ["_clone_leg", "_overlay_fallback", "_pytest"])
def test_every_env_site_calls_gate_env(site):
    import inspect

    assert "_gate_env(" in inspect.getsource(getattr(tlr, site))


def test_gate_script_timeout_is_capped_by_the_remaining_leg_budget(tmp_path, monkeypatch):
    import time

    repo = _repo(tmp_path, declare=True)
    monkeypatch.setattr(tlr, "_LEG_ROOT", [repo])
    monkeypatch.setattr(tlr, "_LEG_DEADLINE", [time.monotonic() + 5])
    tlr.repo_gate_env.clear_cache()
    seen = {}
    monkeypatch.setattr(tlr.repo_gate_env, "resolve", lambda root, py, timeout_s: seen.update(t=timeout_s))
    tlr._gate_env({})
    assert seen["t"] <= 5
