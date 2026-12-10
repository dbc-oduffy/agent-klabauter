"""retest_targeted's pytest spawn runs under the repo's declared gate_env and refuses when the gate fails."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import repo_gate_env, retest_targeted

TARGET = "tests/test_pinned.py::test_sees_pin"


def _repo(tmp_path: Path, *, declare: bool, script: str | None = None) -> Path:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "pin" / "pinned_marker").mkdir(parents=True)
    (repo / "pin" / "pinned_marker" / "__init__.py").write_text("VALUE = 'pinned'\n", encoding="utf-8")
    (repo / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (repo / "tests" / "test_pinned.py").write_text(
        "def test_sees_pin():\n    import pinned_marker\n    assert pinned_marker.VALUE == 'pinned'\n",
        encoding="utf-8")
    if declare:
        (repo / "pyproject.toml").write_text(
            '[tool.coordinator.test_leg]\ngate_env = "gate_env.py"\n', encoding="utf-8")
        body = script if script is not None else (
            "import json, pathlib\n"
            "print(json.dumps({'pythonpath_prepend': [str(pathlib.Path(__file__).parent / 'pin')], 'env': {}}))\n")
        (repo / "gate_env.py").write_text(body, encoding="utf-8")
    return repo


def _spawn(repo: Path, monkeypatch) -> int:
    monkeypatch.delenv("PYTHONPATH", raising=False)
    repo_gate_env.clear_cache()
    log = repo / "out.log"
    return retest_targeted._run_argv(
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", TARGET], repo, log=log, timeout=120)


def test_a_declared_gate_env_gives_the_retest_the_pinned_import(tmp_path, monkeypatch):
    assert _spawn(_repo(tmp_path, declare=True), monkeypatch) == 0


def test_without_the_key_the_same_retest_does_not_see_the_pin(tmp_path, monkeypatch):
    assert _spawn(_repo(tmp_path, declare=False), monkeypatch) != 0


def test_a_failing_gate_script_refuses_and_launches_nothing(tmp_path, monkeypatch):
    repo = _repo(tmp_path, declare=True, script="import sys\nsys.stderr.write('pin export broke')\nsys.exit(4)\n")
    retest_targeted._LAUNCHED_ARGV.clear()
    with pytest.raises(OSError, match="repo_gate_env_refused"):
        _spawn(repo, monkeypatch)
    assert retest_targeted._LAUNCHED_ARGV == []
