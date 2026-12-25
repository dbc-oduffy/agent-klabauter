"""
Tests for coordinator_core.engine_root — AGENT_KLABAUTER_ROOT resolver primitive.

Covers all resolution rungs (mirrors the bash oracle's own resolution
chain, coordinator/lib/coordinator-agent-klabauter-root.sh):
  1. COORDINATOR_ENGINE_ROOT env var already set. (AGENT_KLABAUTER_ROOT was Rung 1 until
     C14 closed the dual-read window; it now answers nothing and reaching for it
     here would test the retirement, not the rung. The retirement itself is
     covered by tests/test_engine_root_env_accessor.py.)
  2. `machine-local get repos.agent_klabauter` CLI.
  3. Hard failure (RuntimeError) with remediation text.

The `.agent-klabauter-live-root` pointer-file fallback rung was deleted per PM ruling
(no fallback carries a false sense of security when agent-klabauter is absent) —
absence now fails loudly through Rung 2/3 like every other rung.

Spec backlink: pln-stop-the-rot-agent-klabauter-state-home-placement-4cc787 § C1 / AC1
"""

from __future__ import annotations

import argparse
import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core import engine_root as mr

_REAL_SELF_LOCATED = mr._self_located_root
_KEY = "repos.agent_klabauter"
# trap: the publisher renames the key and a spelled-out variable name differently, so derive both from the key.
_REPO_ENV = "REPO_" + _KEY.partition(".")[2].upper()
_MACHINE_LOCAL_ENV = "MACHINE_LOCAL_" + _KEY.upper().replace(".", "_")


@pytest.fixture(autouse=True)
def _clear_root_memo(monkeypatch, tmp_path):
    """`coordinator_engine_root`'s Rung 2 answer is memoized process-scope on
    `_registry_mtime_pair`, and every test here points COORDINATOR_SETTINGS_HOME at
    a tmp_path with no registry files — so they all share the one memo key that
    tuple resolves to. Without this reset the first test to reach Rung 2 answers
    for every later one. Order-dependence, not a resolver defect: the module
    ships `_reset_root_memo` as exactly this seam."""
    mr._reset_root_memo()
    monkeypatch.setattr(mr, "_self_located_root", lambda: None)
    # An empty registry, so the in-process read never sees this machine's.
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(tmp_path / "registry"))
    monkeypatch.delenv(_REPO_ENV, raising=False)
    monkeypatch.delenv(_MACHINE_LOCAL_ENV, raising=False)
    yield
    mr._reset_root_memo()


def test_rung1_env_var_short_circuits(monkeypatch):
    monkeypatch.delenv("AGENT_KLABAUTER_ROOT", raising=False)
    monkeypatch.setenv("COORDINATOR_ENGINE_ROOT", "/tmp/from-env")
    assert mr.coordinator_engine_root() == "/tmp/from-env"


def test_falls_through_to_rung2_when_env_unset(monkeypatch, tmp_path):
    monkeypatch.delenv("AGENT_KLABAUTER_ROOT", raising=False)
    monkeypatch.delenv("COORDINATOR_ENGINE_ROOT", raising=False)
    settings_home = tmp_path / "settings-home-empty"
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings_home))
    monkeypatch.setattr(mr.shutil, "which", lambda _name: None)
    with pytest.raises(RuntimeError) as exc:
        mr.coordinator_engine_root()
    assert "repos.agent_klabauter" in str(exc.value)


def test_rung2_machine_local_cli_used_when_env_unset(monkeypatch, tmp_path):
    monkeypatch.delenv("AGENT_KLABAUTER_ROOT", raising=False)
    monkeypatch.delenv("COORDINATOR_ENGINE_ROOT", raising=False)
    settings_home = tmp_path / "settings-home"
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings_home))
    monkeypatch.setattr(mr.shutil, "which", lambda _name: "/usr/bin/machine-local")

    def fake_run(cmd, capture_output, text, check, timeout=None, **kwargs):
        assert cmd == ["/usr/bin/machine-local", "get", "repos.agent_klabauter"]
        return subprocess.CompletedProcess(cmd, 0, stdout="/tmp/from-registry\n", stderr="")

    monkeypatch.setattr(mr.subprocess, "run", fake_run)
    assert mr.coordinator_engine_root() == "/tmp/from-registry"


def test_rung2_empty_registry_value_falls_to_error(monkeypatch, tmp_path):
    monkeypatch.delenv("AGENT_KLABAUTER_ROOT", raising=False)
    monkeypatch.delenv("COORDINATOR_ENGINE_ROOT", raising=False)
    settings_home = tmp_path / "settings-home"
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings_home))
    monkeypatch.setattr(mr.shutil, "which", lambda _name: "/usr/bin/machine-local")

    def fake_run(cmd, capture_output, text, check, timeout=None, **kwargs):
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(mr.subprocess, "run", fake_run)
    with pytest.raises(RuntimeError):
        mr.coordinator_engine_root()


def test_rung2_nonzero_exit_falls_to_error(monkeypatch, tmp_path):
    monkeypatch.delenv("AGENT_KLABAUTER_ROOT", raising=False)
    monkeypatch.delenv("COORDINATOR_ENGINE_ROOT", raising=False)
    settings_home = tmp_path / "settings-home"
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings_home))
    monkeypatch.setattr(mr.shutil, "which", lambda _name: "/usr/bin/machine-local")

    def fake_run(cmd, capture_output, text, check, timeout=None, **kwargs):
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="no such key")

    monkeypatch.setattr(mr.subprocess, "run", fake_run)
    with pytest.raises(RuntimeError):
        mr.coordinator_engine_root()


def test_rung3_hard_error_when_machine_local_absent(monkeypatch, tmp_path):
    monkeypatch.delenv("AGENT_KLABAUTER_ROOT", raising=False)
    monkeypatch.delenv("COORDINATOR_ENGINE_ROOT", raising=False)
    settings_home = tmp_path / "settings-home"
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings_home))
    monkeypatch.setattr(mr.shutil, "which", lambda _name: None)
    with pytest.raises(RuntimeError) as exc:
        mr.coordinator_engine_root()
    assert "cannot resolve AGENT_KLABAUTER_ROOT" in str(exc.value)
    assert "machine-local set repos.agent_klabauter" in str(exc.value)


def test_rung2_timeout_falls_to_error(monkeypatch, tmp_path):
    monkeypatch.delenv("AGENT_KLABAUTER_ROOT", raising=False)
    monkeypatch.delenv("COORDINATOR_ENGINE_ROOT", raising=False)
    settings_home = tmp_path / "settings-home"
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings_home))
    monkeypatch.setattr(mr.shutil, "which", lambda _name: "/usr/bin/machine-local")

    def fake_run(cmd, capture_output, text, check, timeout=None, **kwargs):
        assert timeout is not None, "Rung 2 must bound the subprocess"
        raise subprocess.TimeoutExpired(cmd, timeout)

    monkeypatch.setattr(mr.subprocess, "run", fake_run)
    with pytest.raises(RuntimeError) as exc:
        mr.coordinator_engine_root()
    assert "cannot resolve AGENT_KLABAUTER_ROOT" in str(exc.value)


def test_env_var_wins_over_rung2(monkeypatch, tmp_path):
    settings_home = tmp_path / "settings-home"
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings_home))
    monkeypatch.delenv("AGENT_KLABAUTER_ROOT", raising=False)
    monkeypatch.setenv("COORDINATOR_ENGINE_ROOT", "/tmp/from-env-wins")
    monkeypatch.setattr(mr.shutil, "which", lambda _name: None)
    assert mr.coordinator_engine_root() == "/tmp/from-env-wins"


_PROGRAM = Path(__file__).resolve().parent.parent / "coordinator" / "templates" / "bin" / "_machine_local.py"


def _no_spawn(*_args, **_kwargs):
    raise AssertionError("a machine-local process was started")


@pytest.fixture
def registry(monkeypatch, tmp_path):
    reg_dir = tmp_path / "registry"
    reg_dir.mkdir()
    for name in ("AGENT_KLABAUTER_ROOT", "COORDINATOR_ENGINE_ROOT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))
    monkeypatch.setattr(mr.shutil, "which", lambda _name: "/usr/bin/machine-local")
    return reg_dir


def _declare(reg_dir: Path, filename: str, value: str) -> None:
    (reg_dir / filename).write_text(f"\"{_KEY}\" = '{value}'\n", encoding="utf-8")


def _checkout(tmp_path: Path, name: str) -> Path:
    path = tmp_path / name
    path.mkdir()
    return path


def _program_get(monkeypatch, capsys):
    """Answer the CLI spawn from the real program's `get`, in-process; return the calls seen."""
    spec = importlib.util.spec_from_file_location("_ml_program_under_test", _PROGRAM)
    program = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(program)
    monkeypatch.setattr(program, "_autodiscover_repo", lambda _slug, _reg_dir: None)
    calls = []

    def fake_run(cmd, **_kwargs):
        calls.append(cmd)
        capsys.readouterr()
        rc = program.cmd_get(argparse.Namespace(key=cmd[-1], default=None))
        return subprocess.CompletedProcess(cmd, rc, stdout=capsys.readouterr().out, stderr="")

    monkeypatch.setattr(mr.subprocess, "run", fake_run)
    return calls, fake_run


def test_registry_file_answers_without_a_process(monkeypatch, tmp_path, registry):
    root = _checkout(tmp_path, "engine")
    _declare(registry, "registry.local.toml", str(root))
    monkeypatch.setattr(mr.subprocess, "run", _no_spawn)
    assert mr.coordinator_engine_root() == root.as_posix()


def test_registry_file_answer_equals_the_program_answer(monkeypatch, tmp_path, registry, capsys):
    root = _checkout(tmp_path, "engine")
    _declare(registry, "registry.local.toml", str(root))
    calls, program_answer = _program_get(monkeypatch, capsys)
    from_file = mr.coordinator_engine_root()
    assert not calls
    assert program_answer(["machine-local", "get", _KEY]).stdout.strip() == from_file


@pytest.mark.skipif(sys.platform != "win32", reason="MSYS drive spelling is Windows-only")
def test_msys_drive_value_is_answered_from_the_file(monkeypatch, tmp_path, registry):
    root = _checkout(tmp_path, "engine").as_posix()
    _declare(registry, "registry.local.toml", f"/{root[0].lower()}{root[2:]}")
    monkeypatch.setattr(mr.subprocess, "run", _no_spawn)
    assert mr.coordinator_engine_root() == root[0].upper() + root[1:]


def test_key_missing_from_the_files_reaches_the_program(monkeypatch, registry, capsys):
    calls, _ = _program_get(monkeypatch, capsys)
    with pytest.raises(RuntimeError):
        mr.coordinator_engine_root()
    assert len(calls) == 1


@pytest.mark.parametrize("source", ["repo_env", "path_exceptions", "machine_local_env", "registry_toml", "dead_path"])
def test_disagreement_case_gives_the_program_answer(source, monkeypatch, tmp_path, registry, capsys):
    local = _checkout(tmp_path, "local")
    other = _checkout(tmp_path, "other")
    expected = local.as_posix()
    if source != "registry_toml":
        _declare(registry, "registry.local.toml", str(local))
    if source == "repo_env":
        monkeypatch.setenv(_REPO_ENV, str(other))
        expected = other.as_posix()
    elif source == "path_exceptions":
        (registry / "path-exceptions.toml").write_text(
            f"[{sys.platform}]\nagent_klabauter = '{other}'\n", encoding="utf-8"
        )
        expected = other.as_posix()
    elif source == "machine_local_env":
        monkeypatch.setenv(_MACHINE_LOCAL_ENV, str(other))
    elif source == "registry_toml":
        _declare(registry, "registry.toml", str(other))
        expected = None
    elif source == "dead_path":
        _declare(registry, "registry.local.toml", str(tmp_path / "gone"))
        expected = None
    calls, _ = _program_get(monkeypatch, capsys)
    if expected is None:
        with pytest.raises(RuntimeError):
            mr.coordinator_engine_root()
    else:
        assert mr.coordinator_engine_root() == expected
    assert len(calls) == 1


def test_unset_env_no_registry_derives_engine_root_from_own_checkout(monkeypatch, tmp_path):
    monkeypatch.delenv("AGENT_KLABAUTER_ROOT", raising=False)
    monkeypatch.delenv("COORDINATOR_ENGINE_ROOT", raising=False)
    monkeypatch.delenv("AGENT_KLABAUTER_ROOT", raising=False)
    monkeypatch.delenv("COORDINATOR_SETTINGS_HOME", raising=False)
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    monkeypatch.setattr(mr.shutil, "which", lambda _name: None)
    monkeypatch.setattr(mr, "_self_located_root", _REAL_SELF_LOCATED)
    assert mr.coordinator_engine_root() == str(Path(mr.__file__).resolve().parent.parent)


@pytest.mark.parametrize("broken", ["registry.toml", "path-exceptions.toml"])
def test_a_broken_registry_file_is_left_to_the_program(broken, monkeypatch, tmp_path, registry):
    _declare(registry, "registry.local.toml", str(_checkout(tmp_path, "engine")))
    (registry / broken).write_text("not = [toml", encoding="utf-8")
    assert mr._registry_file_root() is None
