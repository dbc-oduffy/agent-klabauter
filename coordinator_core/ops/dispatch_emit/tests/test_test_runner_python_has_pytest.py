"""resolve_test_runner_python: a pin that cannot import pytest is replaced by one that can, or named plainly."""
from __future__ import annotations

import json
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import interpreter_pin as ip


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(ip, "_capability_cache_path", lambda: tmp_path / "cache" / "caps.json")
    ip._imports_pytest.cache_clear()
    yield
    ip._imports_pytest.cache_clear()


def _fake(tmp_path: Path, name: str) -> str:
    path = tmp_path / name
    path.write_text("", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path.as_posix()


def _repo(tmp_path: Path, pin: str, engine: bool = True) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    if engine:
        (repo / "coordinator_core").mkdir()
    (repo / "coordinator.local.md").write_text(f"---\ntargeted_test_python: \"{pin}\"\n---\n", encoding="utf-8")
    return repo


def _fakes(monkeypatch, probes: dict, calls: list):
    def probe(command):
        calls.append(command)
        return probes[command]

    monkeypatch.setattr(ip, "_probe_pytest", probe)


def test_a_pin_without_pytest_falls_back_to_a_candidate_that_has_it(tmp_path, monkeypatch):
    py312, py313 = _fake(tmp_path, "py312.exe"), _fake(tmp_path, "py313.exe")
    _fakes(monkeypatch, {py312: False, py313: True, sys.executable: False}, [])
    monkeypatch.setattr(ip, "_fallback_candidates", lambda: [py313])
    got = ip.resolve_test_runner_python(_repo(tmp_path, py312))
    assert got.command == py313 and got.source == "pytest-fallback" and got.defect is None


def test_a_foreign_pin_without_pytest_is_a_defect_and_no_fallback_is_listed(tmp_path, monkeypatch):
    pin = _fake(tmp_path, "py312.exe")
    calls: list = []
    _fakes(monkeypatch, {pin: False}, calls)
    monkeypatch.setattr(ip, "_fallback_candidates", lambda: pytest.fail("fallbacks must not be listed"))
    got = ip.resolve_test_runner_python(_repo(tmp_path, pin, engine=False))
    assert got.command == pin and got.source == "targeted_test_python" and "cannot import pytest" in got.defect
    assert calls == [pin]


def test_a_pin_with_pytest_is_kept_and_only_it_is_probed(tmp_path, monkeypatch):
    pin = _fake(tmp_path, "py.exe")
    calls: list = []
    _fakes(monkeypatch, {pin: True}, calls)
    monkeypatch.setattr(ip, "_fallback_candidates", lambda: pytest.fail("fallbacks must not be listed"))
    got = ip.resolve_test_runner_python(_repo(tmp_path, pin))
    assert got.command == pin and got.source == "targeted_test_python" and calls == [pin]


def test_the_answer_is_cached_per_box_so_a_fresh_process_does_not_spawn(tmp_path, monkeypatch):
    pin = _fake(tmp_path, "py.exe")
    calls: list = []
    _fakes(monkeypatch, {pin: True}, calls)
    repo = _repo(tmp_path, pin)
    ip.resolve_test_runner_python(repo)
    ip._imports_pytest.cache_clear()
    ip.resolve_test_runner_python(repo)
    assert calls == [pin]


def test_no_candidate_with_pytest_is_a_defect_naming_the_pin_and_the_remedy(tmp_path, monkeypatch):
    pin = _fake(tmp_path, "py312.exe")
    other = _fake(tmp_path, "other.exe")
    _fakes(monkeypatch, {pin: False, other: False, sys.executable: False}, [])
    monkeypatch.setattr(ip, "_fallback_candidates", lambda: [other])
    got = ip.resolve_test_runner_python(_repo(tmp_path, pin))
    assert got.defect and "cannot import pytest" in got.defect and "pip install pytest" in got.defect and other in got.defect


def test_an_unpinned_engine_repo_is_not_probed(tmp_path, monkeypatch):
    repo = tmp_path / "bare"
    (repo / "coordinator_core").mkdir(parents=True)
    monkeypatch.setattr(ip, "_probe_pytest", lambda c: pytest.fail("no pin, no probe"))
    assert ip.resolve_test_runner_python(repo).command is None


def test_an_unpinned_repo_with_no_pytest_capable_python_names_no_command(tmp_path, monkeypatch):
    repo = tmp_path / "bare"
    repo.mkdir()
    monkeypatch.setattr(ip, "_probe_pytest", lambda c: False)
    assert ip.resolve_test_runner_python(repo).command is None


def test_the_engine_interpreter_is_answered_in_process():
    assert ip._probe_pytest(sys.executable) is True


@pytest.mark.parametrize("failure, detail", [
    (subprocess.TimeoutExpired("probe", 5), "timed out"),
    (OSError("access denied"), "failed to start"),
    (subprocess.CompletedProcess([], -1, b"", b"driver stopped"), "probe exited -1"),
    (subprocess.CompletedProcess([], 1, b"", b"unwanted traceback frame\nModuleNotFoundError: No module named 'iniconfig'\n"),
     "ModuleNotFoundError: No module named 'iniconfig'"),
])
def test_only_positive_pytest_imports_survive_a_retry(tmp_path, monkeypatch, failure, detail):
    command = _fake(tmp_path, "interpreter.exe")
    root = _repo(tmp_path, command, engine=False)
    cache = ip._capability_cache_path()
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        if len(calls) == 1:
            if isinstance(failure, Exception):
                raise failure
            return failure
        return subprocess.CompletedProcess(argv, 0, b"", b"")

    monkeypatch.setattr(subprocess, "run", run)
    defect = ip.resolve_test_runner_python(root).defect
    assert detail in defect and "unwanted traceback frame" not in defect
    if isinstance(failure, Exception) or failure.returncode != 1:
        assert "pip install" not in defect and "retry" in defect
        assert "unknown" in defect and "cannot import pytest" not in defect
    assert not cache.exists() or not json.loads(cache.read_text(encoding="utf-8"))
    assert ip.resolve_test_runner_python(root).defect is None
    assert ip.resolve_test_runner_python(root).defect is None
    ip._imports_pytest.cache_clear()
    assert ip.resolve_test_runner_python(root).defect is None
    assert len(calls) == 2
    assert list(json.loads(cache.read_text(encoding="utf-8")).values()) == [True]


def test_old_negative_is_ignored_in_process_and_on_disk(tmp_path, monkeypatch):
    command = _fake(tmp_path, "runner.exe")
    cache = ip._capability_cache_path()
    cache.parent.mkdir()
    cache.write_text(json.dumps({ip._identity(command): False}), encoding="utf-8")
    calls = []
    _fakes(monkeypatch, {command: True}, calls)
    assert ip._imports_pytest(command)
    ip._imports_pytest.cache_clear()
    key, = json.loads(cache.read_text(encoding="utf-8"))
    cache.write_text(json.dumps({key: False}), encoding="utf-8")
    assert ip._imports_pytest(command)
    assert calls == [command, command]


def test_changed_import_environment_gets_its_own_probe(tmp_path, monkeypatch):
    command = _fake(tmp_path, "python.exe")
    calls = []

    def run(argv, *, env, cwd, **kwargs):
        calls.append((env["PYTHONPATH"], cwd))
        return subprocess.CompletedProcess(argv, int("bad" in env["PYTHONPATH"]), b"", b"ImportError: no pytest")

    monkeypatch.setattr(subprocess, "run", run)
    for prefix in ("good", "good", "bad", "good"):
        env = {"PYTHONPATH": prefix, "UNRELATED_PRIVATE_VALUE": "do-not-persist"}
        with ip.pytest_probe_environment(tmp_path, lambda _: env, repo_root=tmp_path):
            assert ip._imports_pytest(command) is (prefix == "good")
    assert calls == [("good", str(tmp_path)), ("bad", str(tmp_path))]
    assert "do-not-persist" not in ip._capability_cache_path().read_text(encoding="utf-8")


def test_transient_leg_imports_are_reused_only_in_memory(tmp_path, monkeypatch):
    command = _fake(tmp_path, "python.exe")
    calls = []
    _fakes(monkeypatch, {command: True}, calls)
    cwd = tmp_path / "clone"
    cwd.mkdir()
    with ip.pytest_probe_environment(cwd, lambda _: {}, repo_root=tmp_path):
        assert ip._imports_pytest(command)
        assert ip._imports_pytest(command)
        ip._imports_pytest.cache_clear()
        assert ip._imports_pytest(command)
    assert calls == [command, command]
    assert not ip._capability_cache_path().exists()
