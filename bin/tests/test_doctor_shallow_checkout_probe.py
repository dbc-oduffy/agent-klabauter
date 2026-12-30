"""agent-klabauter.registry.shallow_checkout: verdicts, source-root fallback, no process, and the CLI."""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
_BIN_PROBE = _REPO_ROOT / "bin" / "agent-klabauter-doctor-probe.py"


def _load():
    key = "agent_klabauter_doctor_probe_shallow_checkout_unit"
    spec = importlib.util.spec_from_file_location(key, _BIN_PROBE)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[key] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def box(tmp_path, monkeypatch):
    reg = tmp_path / "machine-local"
    reg.mkdir()
    (reg / "registry.toml").write_text("", encoding="utf-8")
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    for name in ("MACHINE_LOCAL_REPOS_AGENT_KLABAUTER_REPO", "MACHINE_LOCAL_ENGINE_SOURCE_ROOT"):
        monkeypatch.delenv(name, raising=False)
    return reg


def _checkout(path: Path, *, shallow: bool) -> Path:
    git_dir = path / ".git"
    git_dir.mkdir(parents=True)
    (git_dir / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    if shallow:
        (git_dir / "shallow").write_text("0" * 40 + "\n", encoding="utf-8")
    return path


def _register(reg: Path, *, source_root: Path | None = None, project: Path | None = None) -> None:
    text = ""
    if source_root is not None:
        text += f'[engine]\nsource_root = "{source_root.as_posix()}"\n'
    if project is not None:
        text += f'[repos]\nagent_klabauter = "{project.as_posix()}"\n'
    (reg / "registry.toml").write_text(text, encoding="utf-8")


@pytest.mark.parametrize(
    "engine_shallow,source_shallow", [(True, False), (False, True), (True, True), (False, False)]
)
def test_verdict_names_each_shallow_checkout_and_its_repair(
    box, tmp_path, engine_shallow, source_shallow
):
    engine = _checkout(tmp_path / "engine", shallow=engine_shallow)
    source = _checkout(tmp_path / "source", shallow=source_shallow)
    _register(box, source_root=source)
    mod = _load()

    result = mod._run_probe_shallow_checkout(engine)

    assert result.required is False
    expected = mod._DEGRADED if engine_shallow or source_shallow else mod._PASS
    assert result.status == expected, result.detail
    lines = result.detail.splitlines()
    assert len(lines) == (2 if expected == mod._PASS else engine_shallow + source_shallow)
    for path, shallow in ((engine, engine_shallow), (source, source_shallow)):
        command = f"git -C {mod._shell_arg(path.as_posix())} fetch --unshallow"
        assert (command in result.detail) is shallow
        if expected == mod._PASS:
            assert path.as_posix() in result.detail


def test_repair_command_quotes_a_path_with_a_space(box, tmp_path):
    engine = _checkout(tmp_path / "an engine", shallow=True)
    result = _load()._run_probe_shallow_checkout(engine)
    assert f'git -C "{engine.as_posix()}" fetch --unshallow' in result.detail


@pytest.mark.parametrize("path", ['/a/b"c', "/a/$b", "/a/`b"])
def test_repair_argument_with_shell_metacharacters_is_single_quoted(path):
    assert _load()._shell_arg(path) == f"'{path}'"


def test_one_checkout_under_both_names_is_reported_once(box, tmp_path):
    checkout = _checkout(tmp_path / "one", shallow=True)
    _register(box, source_root=checkout)
    result = _load()._run_probe_shallow_checkout(checkout)
    assert len(result.detail.splitlines()) == 1
    assert "engine and source checkout" in result.detail


def test_unregistered_source_root_falls_back_to_project_repo(box, tmp_path):
    engine = _checkout(tmp_path / "engine", shallow=False)
    source = _checkout(tmp_path / "source", shallow=True)
    _register(box, project=source)
    mod = _load()
    result = mod._run_probe_shallow_checkout(engine)
    assert result.status == mod._DEGRADED
    assert f"source checkout {source.as_posix()} is shallow" in result.detail


def test_unread_checkout_is_named_not_checked(box, tmp_path):
    engine = _checkout(tmp_path / "engine", shallow=False)
    _register(box, project=tmp_path / "gone")
    mod = _load()
    result = mod._run_probe_shallow_checkout(engine)
    assert result.status == mod._PASS
    assert "source checkout not checked" in result.detail


def test_nothing_readable_is_skipped_not_pass(box, tmp_path):
    mod = _load()
    result = mod._run_probe_shallow_checkout(tmp_path / "gone")
    assert result.status == mod._INFO
    assert result.skipped is True
    assert result.detail.count("not checked") == 2


def test_engine_without_the_check_is_skipped(box, tmp_path, monkeypatch):
    import coordinator_core.git.git_dir as git_dir

    monkeypatch.delattr(git_dir, "checkout_is_shallow")
    mod = _load()
    result = mod._run_probe_shallow_checkout(tmp_path)
    assert result.status == mod._INFO
    assert result.skipped is True


def test_read_error_on_one_checkout_keeps_the_other_verdict(box, tmp_path, monkeypatch):
    import coordinator_core.git.git_dir as git_dir

    engine = _checkout(tmp_path / "engine", shallow=True)
    source = _checkout(tmp_path / "source", shallow=True)
    _register(box, source_root=source)
    real = git_dir.checkout_is_shallow

    def _deny_source(root):
        if Path(root).name == "source":
            raise PermissionError("denied")
        return real(root)

    monkeypatch.setattr(git_dir, "checkout_is_shallow", _deny_source)
    mod = _load()
    result = mod._run_probe_shallow_checkout(engine)

    assert result.status == mod._DEGRADED, result.detail
    assert "source checkout not checked" in result.detail


def test_unexpected_error_is_skipped_not_pass(box, tmp_path, monkeypatch):
    import coordinator_core.engine_root as engine_root

    def _boom():
        raise RuntimeError("boom")

    monkeypatch.setattr(engine_root, "engine_source_root", _boom)
    mod = _load()
    result = mod._run_probe_shallow_checkout(_checkout(tmp_path / "engine", shallow=False))

    assert result.status == mod._INFO
    assert result.skipped is True


def test_probe_starts_no_process(box, tmp_path, monkeypatch):
    engine = _checkout(tmp_path / "engine", shallow=True)
    source = _checkout(tmp_path / "source", shallow=True)
    _register(box, source_root=source)
    mod = _load()

    def _refuse(*_args, **_kwargs):
        raise AssertionError("the shallow checkout probe started a process")

    monkeypatch.setattr(subprocess, "Popen", _refuse)
    monkeypatch.setattr(os, "system", _refuse)
    result = mod._run_probe_shallow_checkout(engine)

    assert result.status == mod._DEGRADED, result.detail
    assert len(result.detail.splitlines()) == 2


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_no_argument_run_reports_a_shallow_source_checkout(box, tmp_path):
    source = _checkout(tmp_path / "source", shallow=True)
    _register(box, source_root=source)
    env = dict(os.environ)
    env["COORDINATOR_ENGINE_ROOT"] = str(_REPO_ROOT)
    env.pop("AGENT_KLABAUTER_ROOT", None)
    for name in ("OMP", "MKL", "OPENBLAS", "NUMEXPR"):
        env[f"{name}_NUM_THREADS"] = "8"
    env["VECLIB_MAXIMUM_THREADS"] = "8"

    proc = subprocess.run(
        [sys.executable, str(_BIN_PROBE)],
        capture_output=True,
        text=True,
        env=env,
        timeout=180,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )

    probes = {p["probe"]: p for p in json.loads(proc.stdout)["probes"]}
    row = probes["agent-klabauter.registry.shallow_checkout"]
    assert row["status"] == "DEGRADED", proc.stdout + proc.stderr
    shallow_lines = [ln for ln in row["detail"].splitlines() if source.as_posix() in ln]
    assert len(shallow_lines) == 1
    assert "fetch --unshallow" in shallow_lines[0]
    assert "git -C " in shallow_lines[0]
    assert proc.returncode == 0, proc.stdout + proc.stderr
