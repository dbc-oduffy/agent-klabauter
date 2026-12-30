"""interpreter_pin: config remedy formatting and dependency-aware unpinned foreign interpreter selection."""
from __future__ import annotations

import json
import os
import platform
import stat
import sys
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import interpreter_pin as ti


@pytest.fixture(autouse=True)
def _isolated_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(ti, "_capability_cache_path", lambda: tmp_path / "cache" / "caps.json")
    ti._imports_pytest.cache_clear()
    ti._has_declared_deps.cache_clear()
    yield
    ti._imports_pytest.cache_clear()
    ti._has_declared_deps.cache_clear()


def test_config_path_is_absolute_and_per_repo_root(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    assert ti.config_path(a) == str(a / ti.CONFIG_FILE) and os.path.isabs(ti.config_path(a))
    assert ti.config_path(a) != ti.config_path(b)


def test_config_path_resolves_a_relative_root_against_the_cwd(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert ti.config_path(".") == str(tmp_path / ti.CONFIG_FILE)


def test_remedy_for_carries_the_remedy_and_the_absolute_path(tmp_path):
    text = ti.remedy_for(tmp_path)
    assert text.startswith(ti.REMEDY) and str(tmp_path / ti.CONFIG_FILE) in text
    assert str(tmp_path / ti.CONFIG_FILE) not in ti.REMEDY


def _exe(path: Path, body: str = "#!/bin/sh\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


@pytest.mark.skipif(os.name == "nt", reason="POSIX PATH executable layout without .exe PATHEXT")
def test_unpinned_foreign_selects_later_path_python_with_declared_pyproject_deps(tmp_path, monkeypatch):
    py315 = _exe(tmp_path / "interpreters" / "python3.15", "#!/bin/sh\n# 3.15\n")
    py314 = _exe(tmp_path / "interpreters" / "python3.14", "#!/bin/sh\n# 3.14-full\n")
    local_bin = tmp_path / "local-bin"
    local_bin.mkdir()
    (local_bin / "python").symlink_to(py315)
    (local_bin / "python3").symlink_to(py315)
    usr_local_bin = tmp_path / "usr-local-bin"
    _exe(usr_local_bin / "python3", "#!/bin/sh\n")
    (usr_local_bin / "python3").unlink()
    (usr_local_bin / "python3").symlink_to(py314)
    win_apps = tmp_path / "Microsoft" / "WindowsApps"
    _exe(win_apps / "python3")

    monkeypatch.setenv("PATH", os.pathsep.join([str(win_apps), str(local_bin), str(usr_local_bin)]))

    repo = tmp_path / "foreign-repo"
    repo.mkdir()
    (repo / "coordinator.local.md").write_text('---\nfast_test_cmd: "python -m pytest"\n---\n', encoding="utf-8")
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "demo"\ndependencies = [\n'
        '  "zstandard>=0.22.0",\n'
        '  "watchdog[watchmedo]>=4.0",\n'
        '  "onnxruntime>=1.17; sys_platform != \'nonexistent_os\'",\n'
        '  "only-elsewhere>=1.0; sys_platform == \'nonexistent_os\'",\n'
        '  "dev-only>=1.0; extra == \'dev\'",\n'
        ']\n',
        encoding="utf-8",
    )

    monkeypatch.setattr(ti, "_probe_pytest", lambda cmd, extra=(): True if not extra else pytest.fail("unexpected"))
    probed: list[tuple[str, tuple[tuple[str, str], ...]]] = []

    def fake_probe_dists(cmd: str, deps: tuple[tuple[str, str], ...]) -> bool:
        probed.append((os.path.realpath(cmd), deps))
        return os.path.realpath(cmd) == os.path.realpath(py314)

    monkeypatch.setattr(ti, "_probe_distributions", fake_probe_dists)

    got = ti.resolve_test_runner_python(repo)
    assert got == ti.TargetedPython(str(usr_local_bin / "python3"), ti.SOURCE_PATH, None)
    clause = ti.interpreter_clause(repo)
    assert f"Run Python as `{usr_local_bin / 'python3'}`" in clause
    assert "never bare `python3` or `python`" in clause
    assert ti.short_interpreter_clause(repo) == (
        f" Run Python as `{usr_local_bin / 'python3'}`, never bare `python3` or `python`."
    )
    bare_repo = tmp_path / "bare-foreign"
    bare_repo.mkdir()
    assert ti.interpreter_clause(bare_repo) == f"{ti.PORTABLE_CLAUSE} {ti.literal_paths_clause()}"
    assert ti.short_interpreter_clause(bare_repo) == ""
    deps = (("zstandard", ""), ("watchdog", ""), ("onnxruntime", ""))
    assert probed == [(os.path.realpath(py), deps) for py in (py315, py314, py315, py315)]


@pytest.mark.skipif(os.name == "nt", reason="POSIX PATH executable layout without .exe PATHEXT")
def test_unpinned_foreign_falls_back_to_first_pytest_candidate_when_none_has_all_deps(tmp_path, monkeypatch):
    b1 = _exe(tmp_path / "b1" / "python", "#!/bin/sh\n# 1\n")
    _exe(tmp_path / "b2" / "python3", "#!/bin/sh\n# 22\n")
    monkeypatch.setenv("PATH", os.pathsep.join([str(tmp_path / "b1"), str(tmp_path / "b2")]))

    repo = tmp_path / "foreign-fallback"
    repo.mkdir()
    (repo / "coordinator.local.md").write_text('---\nfast_test_cmd: "python -m pytest"\n---\n', encoding="utf-8")
    (repo / "pyproject.toml").write_text('[project]\ndependencies = ["missing-dist>=1.0"]\n', encoding="utf-8")

    monkeypatch.setattr(ti, "_probe_pytest", lambda cmd, extra=(): True)
    monkeypatch.setattr(ti, "_probe_distributions", lambda cmd, deps: False)

    got = ti.resolve_test_runner_python(repo)
    assert got == ti.TargetedPython(str(b1), ti.SOURCE_PATH, None)


@pytest.mark.skipif(os.name == "nt", reason="POSIX PATH executable layout without .exe PATHEXT")
def test_declared_deps_probe_caches_by_interpreter_and_pyproject_stat(tmp_path, monkeypatch):
    py = _exe(tmp_path / "bin" / "python3", "#!/bin/sh\n# cached\n")
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    repo = tmp_path / "foreign-cached"
    repo.mkdir()
    pyproject = repo / "pyproject.toml"
    pyproject.write_text('[project]\ndependencies = ["alpha>=1.0"]\n', encoding="utf-8")

    monkeypatch.setattr(ti, "_probe_pytest", lambda cmd, extra=(): True)
    calls: list[tuple[tuple[str, str], ...]] = []
    monkeypatch.setattr(ti, "_probe_distributions", lambda cmd, deps: calls.append(deps) or True)

    assert ti.resolve_test_runner_python(repo).command == str(py)
    ti._has_declared_deps.cache_clear()
    assert ti.resolve_test_runner_python(repo).command == str(py)
    assert len(calls) == 1

    pyproject.write_text('[project]\ndependencies = ["alpha>=1.0", "beta>=2.0"]\n', encoding="utf-8")
    assert ti.resolve_test_runner_python(repo).command == str(py)
    assert len(calls) == 2


def test_dist_probe_script_and_in_process_marker_evaluation(monkeypatch):
    assert ti._probe_distributions(
        sys.executable,
        (("pytest", "python_version >= '3.9'"), ("absent-pkg-zzz", "python_version < '2.0'"), ("absent-extra-zzz", "extra == 'dev'")),
    ) is True
    assert ti._probe_distributions(
        sys.executable,
        (("absent-pkg-zzz", "python_version >= '3.9'"),),
    ) is False

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "-c",
            json.dumps({k: ti._host_marker_env()[k] for k in _HOST_VARS}),
            json.dumps([["pytest", "python_version >= '3.9'"], ["absent-pkg-zzz", "python_version < '2.0'"]]),
        ],
    )
    exec(compile(ti._DIST_PROBE_SCRIPT, "<dist_probe>", "exec"), {})


_HOST_VARS = ("platform_machine", "platform_release", "platform_system", "platform_version")


def test_host_marker_env_equals_the_platform_values() -> None:
    env = ti._host_marker_env()
    assert [env[k] for k in _HOST_VARS] == [
        platform.machine(), platform.release(), platform.system(), platform.version()
    ]


def test_dist_probe_child_evaluates_each_platform_marker_as_the_parent_does(monkeypatch) -> None:
    real = sys.executable
    env = {**ti._host_marker_env(), **{k: f"caller-{k}" for k in _HOST_VARS}}
    monkeypatch.setattr(ti, "_host_marker_env", lambda: env)
    monkeypatch.setattr(sys, "executable", str(Path(real).with_name("not-this-process")))

    for var in _HOST_VARS:
        for op, holds in (("==", True), ("!=", False)):
            marker = f"{var} {op} 'caller-{var}'"
            assert ti._eval_pep508_marker(marker, env) is holds
            assert ti._probe_distributions(real, (("absent-pkg-zzz", marker),)) is not holds, marker
