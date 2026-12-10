"""Tests for repo_gate_env: declared script discovery, resolve outcomes, and env application."""

from __future__ import annotations

import os
import sys
import textwrap

import pytest

from coordinator_core.ops.dispatch_emit import repo_gate_env as rge


def _repo(tmp_path, script_body=None, declare=True):
    if declare:
        (tmp_path / "pyproject.toml").write_text(
            '[tool.coordinator.test_leg]\ngate_env = "gate.py"\n', encoding="utf-8"
        )
    if script_body is not None:
        (tmp_path / "gate.py").write_text(textwrap.dedent(script_body), encoding="utf-8")
    return tmp_path


def test_undeclared_is_noop(tmp_path):
    assert rge.declared_script(tmp_path) is None
    assert rge.resolve(tmp_path, sys.executable) is None
    (tmp_path / "pyproject.toml").write_text("[tool.other]\nx = 1\n", encoding="utf-8")
    assert rge.declared_script(tmp_path) is None
    assert rge.resolve(tmp_path, sys.executable) is None


def test_declared_happy_path(tmp_path):
    _repo(
        tmp_path,
        """
        import json
        print(json.dumps({"pythonpath_prepend": ["/pin/a"], "env": {"PIN": "1"}}))
        """,
    )
    assert rge.declared_script(tmp_path) == "gate.py"
    gate = rge.resolve(tmp_path, sys.executable)
    assert gate == {"pythonpath_prepend": ["/pin/a"], "env": {"PIN": "1"}}


def test_script_runs_in_repo_root(tmp_path):
    _repo(
        tmp_path,
        """
        import json, os
        print(json.dumps({"pythonpath_prepend": [os.getcwd()], "env": {}}))
        """,
    )
    gate = rge.resolve(tmp_path, sys.executable)
    assert os.path.realpath(gate["pythonpath_prepend"][0]) == os.path.realpath(str(tmp_path))


def test_missing_script_refused(tmp_path):
    _repo(tmp_path, None)
    with pytest.raises(rge.RepoGateEnvRefused) as ei:
        rge.resolve(tmp_path, sys.executable)
    assert "not found" in ei.value.reason


def test_nonzero_exit_refused_with_stderr_tail(tmp_path):
    _repo(tmp_path, "import sys\nsys.stderr.write('pin missing')\nsys.exit(4)\n")
    with pytest.raises(rge.RepoGateEnvRefused) as ei:
        rge.resolve(tmp_path, sys.executable)
    assert "exited 4" in ei.value.reason and "pin missing" in ei.value.reason


def test_timeout_refused(tmp_path):
    _repo(tmp_path, "import time\ntime.sleep(30)\n")
    with pytest.raises(rge.RepoGateEnvRefused) as ei:
        rge.resolve(tmp_path, sys.executable, timeout_s=0.5)
    assert "timed out" in ei.value.reason


@pytest.mark.parametrize(
    "body",
    [
        "print('not json')",
        "print('[1, 2]')",
        "print('{\"pythonpath_prepend\": \"x\", \"env\": {}}')",
        "print('{\"pythonpath_prepend\": [], \"env\": {\"A\": 1}}')",
    ],
)
def test_bad_json_or_shape_refused(tmp_path, body):
    _repo(tmp_path, body + "\n")
    with pytest.raises(rge.RepoGateEnvRefused):
        rge.resolve(tmp_path, sys.executable)


def test_apply_none_leaves_env_unchanged():
    env = {"A": "1", "PYTHONPATH": "/x"}
    assert rge.apply(env, None) == env


def test_apply_prepends_dedupes_and_joins():
    env = {"A": "1", "PYTHONPATH": os.pathsep.join(["/x", "/pin", "/y"])}
    out = rge.apply(env, {"pythonpath_prepend": ["/pin", "/pin2"], "env": {"B": "2"}})
    assert out["PYTHONPATH"] == os.pathsep.join(["/pin", "/pin2", "/x", "/y"])
    assert out["A"] == "1" and out["B"] == "2"
    assert env["PYTHONPATH"] == os.pathsep.join(["/x", "/pin", "/y"])


def test_apply_without_existing_pythonpath():
    out = rge.apply({}, {"pythonpath_prepend": ["/pin"], "env": {}})
    assert out["PYTHONPATH"] == "/pin"


def test_gate_env_may_override_env_keys():
    out = rge.apply({"K": "old"}, {"pythonpath_prepend": [], "env": {"K": "new"}})
    assert out["K"] == "new"


_PIN_SCRIPT = "import json\nprint(json.dumps({'pythonpath_prepend': ['/pin'], 'env': {'G': '1'}}))\n"


def test_gate_env_for_applies_and_caches(tmp_path, monkeypatch):
    _repo(tmp_path, _PIN_SCRIPT)
    rge.clear_cache()
    calls = []
    real = rge.resolve
    monkeypatch.setattr(rge, "resolve", lambda *a, **k: calls.append(1) or real(*a, **k))
    first = rge.gate_env_for({"A": "1"}, tmp_path, sys.executable)
    second = rge.gate_env_for({"A": "2"}, tmp_path, sys.executable)
    assert first["PYTHONPATH"] == "/pin" and first["G"] == "1" and first["A"] == "1"
    assert second["A"] == "2" and len(calls) == 1
    rge.clear_cache()
    rge.gate_env_for({}, tmp_path, sys.executable)
    assert len(calls) == 2


def test_gate_env_for_deadline_caps_the_timeout(tmp_path, monkeypatch):
    rge.clear_cache()
    seen = []
    monkeypatch.setattr(rge, "resolve", lambda root, py, timeout_s: seen.append(timeout_s))
    rge.gate_env_for({}, tmp_path, "py", deadline=rge.time.monotonic() + 5)
    rge.clear_cache()
    rge.gate_env_for({}, tmp_path, "py", deadline=rge.time.monotonic() - 50)
    rge.clear_cache()
    rge.gate_env_for({}, tmp_path, "py")
    assert seen[0] <= 5 and seen[1] == 1.0 and seen[2] == rge.GATE_ENV_TIMEOUT_S


def test_gate_env_for_undeclared_repo_returns_env_unchanged(tmp_path):
    rge.clear_cache()
    env = {"PYTHONPATH": "x", "A": "1"}
    assert rge.gate_env_for(env, tmp_path, sys.executable) == env


def test_gate_env_for_propagates_refusal(tmp_path):
    _repo(tmp_path, "import sys\nsys.exit(3)\n")
    rge.clear_cache()
    with pytest.raises(rge.RepoGateEnvRefused):
        rge.gate_env_for({}, tmp_path, sys.executable)
