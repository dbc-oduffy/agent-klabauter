"""The engine test leg applies a repo's declared gate env at every pytest env site and refuses when it fails."""

from __future__ import annotations

import os
import subprocess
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


@pytest.mark.parametrize("site", ["_clone_leg", "_pytest"])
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


@pytest.mark.parametrize("mirror", [False, True])
def test_probe_and_pytest_have_identical_launch_inputs(tmp_path, monkeypatch, mirror):
    from coordinator_core.ops.dispatch_emit import interpreter_pin as ip

    repo = _repo(tmp_path, declare=False)
    cwd = tmp_path / "mirror" if mirror else repo
    cwd.mkdir(exist_ok=True)
    monkeypatch.setattr(tlr, "_LEG_ROOT", [repo])
    monkeypatch.setattr(tlr, "_RAN_PY", [])
    monkeypatch.setattr(tlr, "_LEG_DEADLINE", [])
    monkeypatch.setattr(tlr, "_timeout_flags", lambda _: [])
    monkeypatch.setattr(ip, "_capability_cache_path", lambda: tmp_path / "probe.json")
    ip._imports_pytest.cache_clear()
    tlr.repo_gate_env.clear_cache()
    monkeypatch.setattr(tlr.repo_gate_env, "resolve", lambda *_a, **_kw: {
        "pythonpath_prepend": [str(repo / "pin")], "env": {"PYTHONNOUSERSITE": "1", "MARK": "gate"},
    })
    calls = []

    def launch(argv, *args, **kw):
        if argv[1:3] == ["-c", "import pytest"]:
            calls.append((argv[0], kw["cwd"], kw["env"]))
            return subprocess.CompletedProcess(argv, 0, b"", b"")
        assert argv[2] == tlr._IDS_RUNNER
        calls.append((argv[0], str(kw["cwd"]), kw["env"]))
        return subprocess.CompletedProcess(argv, 0, "1 passed in 0.01s\n", "")

    monkeypatch.setattr(subprocess, "run", launch)
    if mirror:
        env = tlr._mirror_env(tlr.pyresolve.with_engine_root(os.environ), cwd)
        env = tlr._gate_env(env, repo, cwd=cwd)
        monkeypatch.setattr(tlr.cov, "_xdist_known_present", lambda _: False)
        monkeypatch.setattr(tlr.cov, "_run_pytest_retrying", lambda argv, dest, env: launch(argv, cwd=dest, env=env))
        tlr._run_phased(repo, cwd, tmp_path / "base", [TARGET], [], env, lambda: 30)
    else:
        tlr._pytest([TARGET], str(cwd), 30, env={"MARK": "before"})
    assert len(calls) == 2
    assert (tmp_path / "probe.json").is_file() == (not mirror)
    (exe, directory, env), actual = calls
    assert (exe, directory, env) == actual
    assert directory == str(cwd)
    assert env["PYTHONNOUSERSITE"] == "1" and env["MARK"] == "gate"
    assert env["PYTHONPATH"].split(os.pathsep)[0] == str(repo / "pin")
    tlr.repo_gate_env.clear_cache()


def test_real_import_failure_in_the_gate_environment_recovers_in_the_same_leg_process(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import interpreter_pin as ip

    repo = _repo(tmp_path, declare=True)
    monkeypatch.setattr(ip, "_capability_cache_path", lambda: tmp_path / "capabilities.json")
    shadow = repo / "pin" / "pytest.py"
    shadow.write_text("import absent_only_in_the_test_environment\n", encoding="utf-8")
    failed = _run(repo, monkeypatch)
    assert failed["tests_run"] == 0
    assert "ModuleNotFoundError: No module named 'absent_only_in_the_test_environment'" in failed["interpreter_defect"]
    shadow.rename(shadow.with_suffix(".disabled"))
    recovered = _run(repo, monkeypatch)
    assert (recovered["tests_run"], recovered["status"]) == (1, "pass")


@pytest.mark.parametrize("refuse_all", [False, True])
def test_unpinned_path_candidates_keep_the_first_setup_error_only_if_none_can_run(
    tmp_path, monkeypatch, refuse_all
):
    from coordinator_core.ops.dispatch_emit import interpreter_pin as ip

    repo = _repo(tmp_path, declare=True)
    (repo / "coordinator.local.md").write_text("---\n---\n", encoding="utf-8")
    old = str(tmp_path / "python-old")
    seen = []
    monkeypatch.setattr(ip, "_capability_cache_path", lambda: tmp_path / "capabilities.json")
    monkeypatch.setattr(ip, "_unpinned_candidates", lambda _root: [old, sys.executable])
    real_resolve = tlr.repo_gate_env.resolve

    def resolve(root, command, **kwargs):
        seen.append(command)
        if command == old:
            raise tlr.repo_gate_env.RepoGateEnvRefused("first Python lacks tomllib")
        if refuse_all:
            raise tlr.repo_gate_env.RepoGateEnvRefused("second Python refused")
        return real_resolve(root, command, **kwargs)

    monkeypatch.setattr(tlr.repo_gate_env, "resolve", resolve)
    data = _run(repo, monkeypatch)
    assert seen == [old, sys.executable]
    if refuse_all:
        assert (data["tests_run"], data["status"]) == (0, "error")
        assert "first Python lacks tomllib" in data[tlr.LEG_INFRA_FAULT_KEY]
    else:
        assert (data["tests_run"], data["status"]) == (1, "pass")
        assert data["interpreter"] == sys.executable
