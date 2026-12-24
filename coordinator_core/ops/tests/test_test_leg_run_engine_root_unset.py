"""The reverify test leg names an engine root to its pytest child when COORDINATOR_ENGINE_ROOT is unset."""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

import pytest

from coordinator_core import pyresolve
from coordinator_core.ops import test_leg_run as tlr
from coordinator_core.ops.dispatch_emit import landing_targeted_tests as ltt

TARGET = "tests/test_sees_engine_root.py::test_child_env_names_the_engine_root"


@pytest.fixture(autouse=True)
def _no_ambient_engine_root(monkeypatch):
    monkeypatch.delenv(tlr.ENGINE_ROOT_ENV, raising=False)
    monkeypatch.delenv("AGENT_KLABAUTER_ROOT", raising=False)


def _registered(monkeypatch, tmp_path: Path, root: str | None) -> list[str]:
    """Only the registry entry `root` can answer: the running checkout is pointed at a directory with no engine."""
    calls: list[str] = []
    monkeypatch.setattr(pyresolve, "__file__", str(tmp_path / "no-checkout" / "coordinator_core" / "pyresolve.py"))

    def fake(key: str) -> str | None:
        calls.append(key)
        return root

    monkeypatch.setattr(pyresolve, "_machine_local_get", fake)
    return calls


def _engine(path: Path) -> Path:
    (path / "coordinator_core").mkdir(parents=True)
    return path


@pytest.mark.parametrize("shape", ["forward", "native"])
def test_an_unset_variable_is_filled_from_the_registry_on_both_path_shapes(monkeypatch, tmp_path, shape):
    root = _engine(tmp_path / "engine")
    answer = root.as_posix() if shape == "forward" else str(root)
    calls = _registered(monkeypatch, tmp_path, answer)
    assert pyresolve.with_engine_root({})[tlr.ENGINE_ROOT_ENV] == answer
    assert calls == ["repos.agent_klabauter"]


def test_an_ambient_variable_wins_and_the_registry_is_not_consulted(monkeypatch, tmp_path):
    calls = _registered(monkeypatch, tmp_path, str(_engine(tmp_path / "registered")))
    ambient = str(_engine(tmp_path / "ambient"))
    assert pyresolve.with_engine_root({tlr.ENGINE_ROOT_ENV: ambient})[tlr.ENGINE_ROOT_ENV] == ambient
    assert calls == []


def test_with_nothing_registered_the_checkout_the_engine_runs_from_answers(monkeypatch, tmp_path):
    _registered(monkeypatch, tmp_path, None)
    checkout = _engine(tmp_path / "self")
    monkeypatch.setattr(pyresolve, "__file__", str(checkout / "coordinator_core" / "pyresolve.py"))
    assert pyresolve.with_engine_root({})[tlr.ENGINE_ROOT_ENV] == str(checkout.resolve())


def test_the_checkout_the_engine_runs_from_answers_before_the_registry():
    running = str(Path(pyresolve.__file__).resolve().parent.parent)
    assert pyresolve.with_engine_root({})[tlr.ENGINE_ROOT_ENV] == running


def test_an_unresolved_engine_root_is_refused_naming_the_registry_key(monkeypatch, tmp_path):
    _registered(monkeypatch, tmp_path, None)
    with pytest.raises(RuntimeError) as err:
        pyresolve.with_engine_root({})
    assert "repos.agent_klabauter" in str(err.value) and tlr.ENGINE_ROOT_ENV in str(err.value)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (repo / "coordinator.local.md").write_text(
        f'---\ntargeted_test_python: "{Path(sys.executable).as_posix()}"\n---\n', encoding="utf-8")
    (repo / "tests" / "test_sees_engine_root.py").write_text(
        "import os\n\n\ndef test_child_env_names_the_engine_root():\n"
        "    assert os.environ['COORDINATOR_ENGINE_ROOT'] == os.environ['EXPECTED_ENGINE_ROOT']\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(repo)
    return repo


@pytest.fixture
def session_temp(tmp_path, monkeypatch):
    """The spawned leg's session Temp, a directory the test removes with tmp_path."""
    root = tmp_path / "session-temp"
    root.mkdir()
    for name in ("TEMP", "TMP", "TMPDIR"):
        monkeypatch.setenv(name, str(root))
    monkeypatch.setattr(tempfile, "tempdir", None)
    runs = tmp_path / "pytest-runs"
    monkeypatch.setattr(tlr.scoped_pytest, "per_run_root", lambda _repo_root: runs)
    return root


def _main(repo: Path, out: Path) -> dict:
    tlr.main(["--repo-root", str(repo), "--out", str(out), "--", TARGET])
    return json.loads(out.read_text(encoding="utf-8"))


@pytest.mark.spawns_process
def test_the_default_entry_runs_the_targeted_tests_against_the_registered_engine_root(
    repo, tmp_path, monkeypatch, session_temp
):
    stamped = _engine(tmp_path / "registered-engine")
    _registered(monkeypatch, tmp_path, str(stamped))
    monkeypatch.setenv("EXPECTED_ENGINE_ROOT", str(stamped))
    data = _main(repo, tmp_path / "o.json")
    assert data["tests_run"] > 0 and data["status"] == "pass", data


@pytest.mark.spawns_process
def test_an_unresolvable_engine_root_is_a_typed_zero_collected_fail_naming_argv_cwd_and_interpreter(
    repo, tmp_path, monkeypatch, session_temp
):
    _registered(monkeypatch, tmp_path, None)
    data = _main(repo, tmp_path / "o.json")
    assert data["tests_run"] == 0 and data["status_after"] == "fail", data
    assert ltt.is_zero_collected(data)
    cause = ltt.zero_collected_cause(data)
    assert "repos.agent_klabauter" in json.dumps(data)
    assert "argv: unrecorded" not in cause and TARGET in cause
    assert f"interpreter: {data['interpreter']}" in cause and f"cwd: {data['cwd']}" in cause
