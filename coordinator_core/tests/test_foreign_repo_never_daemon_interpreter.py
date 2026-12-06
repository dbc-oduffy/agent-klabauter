"""A foreign repo's tests never run under the engine's own interpreter: the resolver yields its pin or raises."""
from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

import pytest

from coordinator_core import machine_resolver, pyresolve
from coordinator_core.ops.dispatch_emit import interpreter_pin as ip

UNSET_KEY = "foreign_repo_test.unset_python"


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    monkeypatch.setattr(machine_resolver, "registry_get", lambda key: None)
    ip._imports_pytest.cache_clear()


def _repo(tmp_path: Path, front: str = "") -> Path:
    repo = tmp_path / "foreign"
    repo.mkdir()
    (repo / "coordinator.local.md").write_text(f"---\n{front}---\n", encoding="utf-8")
    return repo


def _engine_names() -> set:
    return {sys.executable, pyresolve._console_sibling(sys.executable) or sys.executable}


def _fake_python(tmp_path: Path, name: str = "pin-python") -> str:
    path = tmp_path / name
    path.write_text("", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return str(path)


def test_an_unset_machine_local_pin_is_a_defect_never_the_engine_interpreter(tmp_path):
    repo = _repo(tmp_path, f'targeted_test_python: "machine-local:{UNSET_KEY}"\n')
    with pytest.raises(ip.InterpreterPinDefect) as raised:
        pyresolve.pytest_python(repo)
    assert UNSET_KEY in str(raised.value) and raised.value.defect


def test_a_resolved_pin_without_pytest_is_a_defect_and_the_engine_interpreter_is_not_tried(tmp_path, monkeypatch):
    pin = _fake_python(tmp_path)
    repo = _repo(tmp_path, f'targeted_test_python: "{pin}"\n')
    probed: list = []

    def imports_pytest(cmd):
        probed.append(cmd)
        return cmd in _engine_names()

    monkeypatch.setattr(ip, "_imports_pytest", imports_pytest)
    with pytest.raises(ip.InterpreterPinDefect) as raised:
        pyresolve.pytest_python(repo)
    assert "cannot import pytest" in raised.value.defect
    assert not _engine_names() & set(probed)


def _bin(tmp_path: Path, monkeypatch, *dirs: str) -> list:
    """PATH holding one python and one python3 in each of `dirs`; returns their paths, python first in each."""
    found = []
    for d in dirs:
        (tmp_path / d).mkdir(parents=True)
        found += [_fake_python(tmp_path / d, name) for name in ("python", "python3")]
    monkeypatch.setenv("PATH", os.pathsep.join(str(tmp_path / d) for d in dirs))
    return found


posix_only = pytest.mark.skipif(os.name == "nt", reason="which needs a PATHEXT name on Windows")


@posix_only
def test_an_unpinned_foreign_repo_runs_under_the_path_python_its_test_command_names(tmp_path, monkeypatch):
    repo = _repo(tmp_path, 'fast_test_cmd: "python -m pytest tests"\n')
    python, _python3 = _bin(tmp_path, monkeypatch, "bin")
    monkeypatch.setattr(ip, "_imports_pytest", lambda cmd: True)
    assert pyresolve.pytest_python(repo) == python
    assert ip.resolve_test_runner_python(repo).source == ip.SOURCE_PATH


@posix_only
def test_an_unpinned_foreign_repo_prefers_the_repo_relative_interpreter_its_test_command_names(tmp_path, monkeypatch):
    repo = _repo(tmp_path, 'fast_test_cmd: ".venv/bin/python -m pytest tests -q"\n')
    (repo / ".venv" / "bin").mkdir(parents=True)
    venv = _fake_python(repo / ".venv" / "bin", "python")
    _bin(tmp_path, monkeypatch, "bin")
    monkeypatch.setattr(ip, "_imports_pytest", lambda cmd: True)
    assert pyresolve.pytest_python(repo) == venv


@posix_only
def test_an_unpinned_foreign_repo_skips_a_path_python_without_pytest(tmp_path, monkeypatch):
    repo = _repo(tmp_path, 'fast_test_cmd: "pnpm run tier:fast"\n')
    python, _python3 = _bin(tmp_path, monkeypatch, "bin")
    monkeypatch.setattr(ip, "_imports_pytest", lambda cmd: cmd in {python, *_engine_names()})
    assert pyresolve.pytest_python(repo) == python


def test_a_windows_store_alias_is_never_a_candidate(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", os.pathsep.join(str(tmp_path / d) for d in ("Microsoft/WindowsApps", "real")))
    searched = []
    monkeypatch.setattr(ip.shutil, "which", lambda name, path=None: searched.append(path))
    assert ip._path_python("python") is None
    assert searched == [str(tmp_path / "real")]


def test_an_unpinned_foreign_repo_with_no_path_pytest_is_a_defect_naming_the_key_to_set(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    monkeypatch.setattr(ip, "_imports_pytest", lambda cmd: False)
    with pytest.raises(ip.InterpreterPinDefect) as raised:
        pyresolve.pytest_python(repo)
    assert ip.SOURCE_KEY in str(raised.value) and raised.value.source == ip.SOURCE_NONE


def test_a_root_holding_the_engine_package_keeps_the_engine_ladder(tmp_path, monkeypatch):
    (tmp_path / "coordinator_core").mkdir()
    monkeypatch.setattr(ip, "_imports_pytest", lambda cmd: True)
    assert not ip.is_foreign(tmp_path)
    assert pyresolve.pytest_python(tmp_path) in _engine_names()


def test_a_resolved_pin_that_imports_pytest_is_returned_for_a_foreign_repo(tmp_path, monkeypatch):
    pin = _fake_python(tmp_path)
    repo = _repo(tmp_path, f'targeted_test_python: "{pin}"\n')
    monkeypatch.setattr(ip, "_imports_pytest", lambda cmd: cmd == pin)
    assert ip.is_foreign(repo)
    assert os.path.normcase(pyresolve.pytest_python(repo)) == os.path.normcase(pin)
