"""Tests for coordinator_core.install.fleet_test_env; the subprocess runner and registry walk are faked."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from coordinator_core.install import fleet_test_env as fte
from coordinator_core.install import git_perf_config as gpc

PYTEST_INI = "[pytest]\ntestpaths = tests\n"
PLATFORMS = ["linux", "darwin", "win32"]


def _proc(rc=0, out="", err=""):
    return subprocess.CompletedProcess([], rc, out, err)


def _repo(tmp_path: Path, name: str, *, pytest_cfg=True, venv=None, modules=1) -> Path:
    root = tmp_path / name
    root.mkdir()
    if pytest_cfg:
        (root / "pytest.ini").write_text(PYTEST_INI, encoding="utf-8")
        (root / "tests").mkdir()
        for i in range(modules):
            (root / "tests" / f"test_m{i:04d}.py").write_text("def test_x():\n    pass\n", encoding="utf-8")
    if venv == "win":
        py = root / ".venv" / "Scripts" / "python.exe"
    elif venv == "posix":
        py = root / ".venv" / "bin" / "python"
    else:
        return root
    py.parent.mkdir(parents=True)
    py.write_text("", encoding="utf-8")
    return root


@pytest.fixture
def fake(monkeypatch):
    state = {
        "walk": None,
        "calls": [],
        "responder": lambda argv, cwd, timeout: _proc(0, "3 tests collected in 0.1s"),
        "cpu": 0.0,
        "cpu_available": True,
    }

    monkeypatch.setattr(gpc, "iter_fleet_worktrees", lambda bin_dir: state["walk"])
    cpu_reads = {"n": 0}

    def cpu():
        if not state["cpu_available"]:
            return None
        cpu_reads["n"] += 1
        return state["cpu"] if cpu_reads["n"] % 2 == 0 else 0.0

    monkeypatch.setattr(fte, "_child_cpu_seconds", cpu)
    # bounded_io's stall marks are process-global and its deadline reads the patched clock; the
    # per-mount bound has its own tests in test_bounded_registry_path.py.
    monkeypatch.setattr(fte, "touch_registry_path", lambda key, path, fn, *, default: fn())

    def runner(argv, cwd, timeout):
        state["calls"].append((list(argv), Path(cwd), timeout))
        return state["responder"](argv, cwd, timeout)

    monkeypatch.setattr(fte, "_run", runner)

    def walk(*worktrees):
        state["walk"] = gpc.FleetWalkResult(ok=True, roots_count=len(worktrees), items=list(worktrees))

    state["set_walk"] = walk
    return state


def _by_name(items):
    return {i.name: i for i in items}


def test_missing_module_fails_naming_key_and_modules(tmp_path, fake):
    root = _repo(tmp_path, "r")
    fake["set_walk"](("worktree", "doe", str(root)))
    fake["responder"] = lambda *a: _proc(
        2, "E   ModuleNotFoundError: No module named 'yaml'\nE   ModuleNotFoundError: No module named 'foo.bar'\n"
    )
    (item,) = fte.fleet_test_env_items(tmp_path, "engine-py", install=False)
    assert not item.ok
    assert item.name == "fleet-test-env:doe"
    assert item.detail == "missing: yaml, foo.bar"
    assert item.line() == "FAIL [fleet-test-env:doe] missing: yaml, foo.bar"


@pytest.mark.parametrize("line", ["/opt/homebrew/bin/python3: No module named pytest", "E   ModuleNotFoundError: No module named 'pytest'"])
def test_missing_pytest_is_an_advisory_not_a_failure(tmp_path, fake, line):
    root = _repo(tmp_path, "r")
    fake["set_walk"](("worktree", "doe", str(root)))
    fake["responder"] = lambda *a: _proc(1, "", line + "\n")
    (item,) = fte.fleet_test_env_items(tmp_path, "engine-py", install=False)
    assert item.ok and item.warn
    assert item.line().startswith("WARN [fleet-test-env:doe] advisory: pytest not installed")


def test_missing_module_detail_stays_under_100_chars_keeping_first_modules(tmp_path, fake):
    root = _repo(tmp_path, "r")
    fake["set_walk"](("worktree", "doe", str(root)))
    out = "\n".join(f"ModuleNotFoundError: No module named 'module_number_{i}'" for i in range(30))
    fake["responder"] = lambda *a: _proc(2, out)
    (item,) = fte.fleet_test_env_items(tmp_path, "py", install=False)
    assert len(item.detail) < 100
    assert item.detail.startswith("missing: module_number_0, module_number_1")


def test_collected_passes_with_count(tmp_path, fake):
    root = _repo(tmp_path, "r")
    fake["set_walk"](("worktree", "mk", str(root)))
    (item,) = fte.fleet_test_env_items(tmp_path, "py", install=False)
    assert item.ok and item.line() == "PASS [fleet-test-env:mk] collected 3"
    argv = fake["calls"][0][0]
    assert argv[:3] == ["py", "-m", "pytest"] and "--collect-only" in argv
    assert argv[argv.index("--confcutdir") + 1] == str(root.resolve())


def test_collect_ignores_scratch_dirs_by_relative_name(tmp_path, fake):
    root = _repo(tmp_path, "r")
    fake["set_walk"](("worktree", "mk", str(root)))
    fte.fleet_test_env_items(tmp_path, "py", install=False)
    argv = fake["calls"][0][0]
    assert "--ignore=scratch" in argv and "--ignore=scratchpad" in argv


@pytest.mark.parametrize("sep", ["/", "\\"])
def test_vanished_scratch_path_is_never_ran_not_collect_fail(tmp_path, fake, sep):
    root = _repo(tmp_path, "r")
    fake["set_walk"](("worktree", "mk", str(root)))
    fake["responder"] = lambda *a: _proc(2, f"FileNotFoundError: scratchpad{sep}o1\n")
    (item,) = fte.fleet_test_env_items(tmp_path, "py", install=False)
    assert not item.ok and item.detail.startswith("never ran") and "FileNotFoundError" not in item.detail
    assert len(fake["calls"]) == 1


def test_unrelated_filenotfound_stays_a_collect_fail(tmp_path, fake):
    root = _repo(tmp_path, "r")
    fake["set_walk"](("worktree", "mk", str(root)))
    fake["responder"] = lambda *a: _proc(2, "FileNotFoundError: tests/data.json\n")
    (item,) = fte.fleet_test_env_items(tmp_path, "py", install=False)
    assert not item.ok and "FileNotFoundError" in item.detail


def test_nonmodule_collection_error_fails_with_first_error_line(tmp_path, fake):
    root = _repo(tmp_path, "r")
    fake["set_walk"](("worktree", "mk", str(root)))
    fake["responder"] = lambda *a: _proc(2, "E   SyntaxError: invalid syntax\n")
    (item,) = fte.fleet_test_env_items(tmp_path, "py", install=False)
    assert not item.ok and "SyntaxError" in item.detail


def test_zero_collected_fails(tmp_path, fake):
    root = _repo(tmp_path, "r")
    fake["set_walk"](("worktree", "mk", str(root)))
    fake["responder"] = lambda *a: _proc(0, "no tests collected in 0.01s")
    (item,) = fte.fleet_test_env_items(tmp_path, "py", install=False)
    assert not item.ok


@pytest.mark.parametrize("reason", ["helpers_unavailable", "registry_error", "no_roots"])
def test_walk_not_ok_fails_once_naming_reason(tmp_path, fake, reason):
    fake["walk"] = gpc.FleetWalkResult(ok=False, reason=reason)
    (item,) = fte.fleet_test_env_items(tmp_path, "py", install=False)
    assert not item.ok and item.name == "fleet-test-env" and reason in item.detail
    assert fake["calls"] == []


def test_missing_and_error_items_fail_naming_key(tmp_path, fake):
    fake["set_walk"](("missing", "gone", str(tmp_path / "x")), ("error", "bad", str(tmp_path / "y"), "boom"))
    items = _by_name(fte.fleet_test_env_items(tmp_path, "py", install=False))
    assert not items["fleet-test-env:gone"].ok
    assert not items["fleet-test-env:bad"].ok and "boom" in items["fleet-test-env:bad"].detail


def test_stalled_registry_root_is_unmeasured_not_fail(tmp_path, fake):
    fake["set_walk"](("missing", "slow", str(tmp_path / "x"), gpc.FLEET_UNMEASURED))
    (item,) = fte.fleet_test_env_items(tmp_path, "py", install=False)
    assert item.ok and item.warn and item.detail.startswith("unmeasured:")


def test_iter_fleet_worktrees_marks_stalled_classify_as_unmeasured_missing(tmp_path, monkeypatch):
    roots = [("repos.slow", str(tmp_path / "slow")), ("repos.ok", str(tmp_path / "ok"))]
    monkeypatch.setattr(
        gpc,
        "_git_hook_install_registry_helpers",
        lambda: (lambda bin_dir: roots, lambda root: "worktree"),
    )
    monkeypatch.setattr(
        gpc,
        "touch_registry_path",
        lambda key, path, fn, *, default: default if key == "repos.slow" else fn(),
    )
    walk = gpc.iter_fleet_worktrees(tmp_path)
    assert walk.items == [
        ("worktree", "repos.ok", str(tmp_path / "ok")),
        ("missing", "repos.slow", str(tmp_path / "slow"), gpc.FLEET_UNMEASURED),
    ]


def test_fake_hung_probe_is_unmeasured_warn_not_fail(tmp_path, fake):
    root = _repo(tmp_path, "r")
    fake["set_walk"](("worktree", "mk", str(root)))

    def boom(argv, cwd, timeout):
        raise subprocess.TimeoutExpired(argv, timeout)

    fake["responder"] = boom
    (item,) = fte.fleet_test_env_items(tmp_path, "py", install=False)
    assert item.ok and item.warn
    assert item.detail == f"unmeasured: probe exceeded {int(fte.FLEET_PROBE_KILL_CAP_S)}s"
    assert item.line().startswith("WARN [fleet-test-env:mk] unmeasured:")


def test_hung_registry_prep_is_unmeasured_not_fail(tmp_path, fake, monkeypatch):
    root = _repo(tmp_path, "r")
    fake["set_walk"](("worktree", "mk", str(root)))
    monkeypatch.setattr(fte, "touch_registry_path", lambda key, path, fn, *, default: default)
    (item,) = fte.fleet_test_env_items(tmp_path, "py", install=False)
    assert item.ok and item.warn and item.detail.startswith("unmeasured:")
    assert fake["calls"] == []


def test_probe_over_process_budget_warns_naming_ms_not_fail(tmp_path, fake):
    root = _repo(tmp_path, "r")
    fake["set_walk"](("worktree", "mk", str(root)))
    fake["cpu"] = 1.25
    (item,) = fte.fleet_test_env_items(tmp_path, "py", install=False)
    assert item.ok and item.warn
    assert "1250ms" in item.detail and item.detail.startswith("collected 3")


def test_probe_under_process_budget_is_plain_pass(tmp_path, fake):
    root = _repo(tmp_path, "r")
    fake["set_walk"](("worktree", "mk", str(root)))
    fake["cpu"] = fte.FLEET_PROBE_PROCESS_BUDGET_S - 0.1
    (item,) = fte.fleet_test_env_items(tmp_path, "py", install=False)
    assert item.ok and not item.warn and item.detail == "collected 3"


def test_no_rusage_reports_process_time_unmeasured_and_keeps_kill_cap(tmp_path, fake):
    root = _repo(tmp_path, "r")
    fake["set_walk"](("worktree", "mk", str(root)))
    fake["cpu_available"] = False
    (item,) = fte.fleet_test_env_items(tmp_path, "py", install=False)
    assert item.ok and not item.warn and "process time unmeasured" in item.detail
    assert fake["calls"][0][2] == fte.FLEET_PROBE_KILL_CAP_S
    assert fte.FLEET_PROBE_KILL_CAP_S > fte.FLEET_PROBE_PROCESS_BUDGET_S


@pytest.mark.parametrize("platform", PLATFORMS)
def test_large_fake_suite_probe_names_one_module_per_testpaths_root(tmp_path, fake, monkeypatch, platform):
    from coordinator_core.install import bounded_registry_path as brp

    monkeypatch.setattr(brp, "_is_windows", lambda: platform == "win32")
    fake["cpu_available"] = platform != "win32"
    root = _repo(tmp_path, "big", pytest_cfg=False)
    (root / "conftest.py").write_text("", encoding="utf-8")
    (root / "pyproject.toml").write_text(
        "[tool.pytest.ini_options]\ntestpaths = ['tests', 'more/tests']\n", encoding="utf-8"
    )
    (root / "tests").mkdir()
    (root / "more" / "tests").mkdir(parents=True)
    for i in range(2000):
        (root / "tests" / f"test_m{i:04d}.py").write_text("", encoding="utf-8")
    (root / "more" / "tests" / "test_z.py").write_text("", encoding="utf-8")
    (root / "more" / "tests" / "test_a.py").write_text("", encoding="utf-8")
    fake["set_walk"](("worktree", "big", str(root)))
    (item,) = fte.fleet_test_env_items(tmp_path, "py", install=False)
    argv = fake["calls"][0][0]
    named = [a for a in argv if a.endswith(".py")]
    assert named == ["conftest.py", "tests/test_m0000.py", "more/tests/test_a.py"]
    assert item.ok and item.detail.startswith("collected 3")


def test_large_fake_suite_real_probe_collects_within_budget(tmp_path, fake):
    import sys
    import time

    root = _repo(tmp_path, "big", modules=2000)
    fake["set_walk"](("worktree", "big", str(root)))
    fake["responder"] = lambda argv, cwd, timeout: subprocess.run(
        argv, cwd=str(cwd), capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    start = time.monotonic()
    (item,) = fte.fleet_test_env_items(tmp_path, sys.executable, install=False)
    assert time.monotonic() - start < fte.FLEET_REPO_BUDGET_S
    assert item.ok and item.detail == "collected 1", item.line()
    assert len([a for a in fake["calls"][0][0] if a.endswith(".py")]) == 1


def test_no_testpaths_probes_declared_deps_by_import(tmp_path, fake):
    root = _repo(tmp_path, "d", pytest_cfg=False)
    (root / "conftest.py").write_text("", encoding="utf-8")
    (root / "requirements-dev.txt").write_text("pytest>=7\nsome-dep[extra]==1.0 ; python_version>'3'\n", encoding="utf-8")
    fake["set_walk"](("worktree", "d", str(root)))
    fake["responder"] = lambda *a: _proc(0)
    (item,) = fte.fleet_test_env_items(tmp_path, "py", install=False)
    argv = fake["calls"][0][0]
    assert argv[1] == "-c" and argv[3:] == ["pytest", "some-dep"]
    assert "--collect-only" not in argv
    assert item.ok and item.detail == "imported 2 declared test deps"


def test_no_testpaths_missing_dep_fails_naming_it(tmp_path, fake):
    root = _repo(tmp_path, "d", pytest_cfg=False)
    (root / "conftest.py").write_text("", encoding="utf-8")
    (root / "requirements-dev.txt").write_text("yaml\n", encoding="utf-8")
    fake["set_walk"](("worktree", "d", str(root)))
    fake["responder"] = lambda *a: _proc(1, "ModuleNotFoundError: No module named 'yaml'\n")
    (item,) = fte.fleet_test_env_items(tmp_path, "py", install=False)
    assert not item.ok and item.detail == "missing: yaml"


def test_absent_interpreter_fails_never_ran(tmp_path, fake):
    root = _repo(tmp_path, "r")
    fake["set_walk"](("worktree", "mk", str(root)))

    def boom(argv, cwd, timeout):
        raise FileNotFoundError("no python")

    fake["responder"] = boom
    (item,) = fte.fleet_test_env_items(tmp_path, "py", install=False)
    assert not item.ok and item.detail.startswith("never ran:")


def test_budget_exhausted_is_unmeasured_never_silent_skip(tmp_path, fake, monkeypatch):
    a, b = _repo(tmp_path, "a"), _repo(tmp_path, "b")
    fake["set_walk"](("worktree", "a", str(a)), ("worktree", "b", str(b)))
    monkeypatch.setattr(
        fte.time, "monotonic", lambda: fte.FLEET_COLLECT_TOTAL_BUDGET_S + 1 if fake["calls"] else 0.0
    )
    items = _by_name(fte.fleet_test_env_items(tmp_path, "py", install=False))
    assert items["fleet-test-env:a"].ok
    assert items["fleet-test-env:b"].ok and items["fleet-test-env:b"].warn
    assert items["fleet-test-env:b"].detail == "unmeasured: fleet budget exhausted"
    assert len(fake["calls"]) == 1


def test_non_python_repo_passes_without_spawn(tmp_path, fake):
    root = _repo(tmp_path, "node", pytest_cfg=False)
    fake["set_walk"](("worktree", "node", str(root)))
    (item,) = fte.fleet_test_env_items(tmp_path, "py", install=True)
    assert item.ok and item.detail == "no python test config"
    assert fake["calls"] == []


def test_conftest_only_repo_is_python_test_repo(tmp_path, fake):
    root = _repo(tmp_path, "c", pytest_cfg=False)
    (root / "conftest.py").write_text("", encoding="utf-8")
    fake["set_walk"](("worktree", "c", str(root)))
    (item,) = fte.fleet_test_env_items(tmp_path, "py", install=False)
    assert item.ok and item.warn and item.detail.startswith("unmeasured: no testpaths")
    assert fake["calls"] == []


@pytest.mark.parametrize(
    "fname,content",
    [
        ("pyproject.toml", "[tool.pytest.ini_options]\ntestpaths=['t']\n"),
        ("tox.ini", "[pytest]\n"),
        ("setup.cfg", "[tool:pytest]\n"),
    ],
)
def test_pytest_config_shapes_detected(tmp_path, fname, content):
    root = _repo(tmp_path, "r", pytest_cfg=False)
    (root / fname).write_text(content, encoding="utf-8")
    assert fte._is_python_test_repo(root)


def test_pyproject_without_pytest_table_is_not_python_test_repo(tmp_path):
    root = _repo(tmp_path, "r", pytest_cfg=False)
    (root / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
    assert not fte._is_python_test_repo(root)


def test_declared_test_deps_sources(tmp_path):
    root = _repo(tmp_path, "r")
    (root / "pyproject.toml").write_text(
        "[project]\nname='x'\n[project.optional-dependencies]\ntest=['pytest>=7','yaml']\ndocs=['sphinx']\n"
        "[dependency-groups]\ndev=['ruff', {include-group='test'}]\n",
        encoding="utf-8",
    )
    (root / "requirements-dev.txt").write_text("# c\n-r base.txt\nhypothesis  # inline\npytest>=7\n", encoding="utf-8")
    assert fte._declared_test_deps(root) == ["pytest>=7", "yaml", "ruff", "hypothesis"]


@pytest.mark.parametrize("layout", ["win", "posix"])
def test_venv_python_layouts_used_for_collect(tmp_path, fake, layout):
    root = _repo(tmp_path, "r", venv=layout)
    fake["set_walk"](("worktree", "mk", str(root)))
    (item,) = fte.fleet_test_env_items(tmp_path, "engine-py", install=False)
    assert item.ok
    assert Path(fake["calls"][0][0][0]) == fte._venv_python(root)
    assert fake["calls"][0][0][0] != "engine-py"


def test_install_runs_pip_in_venv_then_collects(tmp_path, fake):
    root = _repo(tmp_path, "r", venv="posix")
    (root / "requirements-dev.txt").write_text("yaml\n", encoding="utf-8")
    fake["set_walk"](("worktree", "mk", str(root)))
    (item,) = fte.fleet_test_env_items(tmp_path, "engine-py", install=True)
    assert item.ok
    pip, collect = fake["calls"][0][0], fake["calls"][1][0]
    assert pip[1:4] == ["-m", "pip", "install"] and pip[4:] == ["yaml"]
    assert "--break-system-packages" not in pip
    assert collect[2] == "pytest"


def test_install_failure_fails_naming_repo_and_skips_collect(tmp_path, fake):
    root = _repo(tmp_path, "r", venv="posix")
    (root / "requirements-dev.txt").write_text("nonesuch\n", encoding="utf-8")
    fake["set_walk"](("worktree", "mk", str(root)))
    fake["responder"] = lambda *a: _proc(1, "", "ERROR: No matching distribution found for nonesuch\n")
    (item,) = fte.fleet_test_env_items(tmp_path, "py", install=True)
    assert not item.ok and item.name == "fleet-test-env:mk"
    assert item.detail.startswith("dep install failed:")
    assert len(fake["calls"]) == 1


def test_install_with_no_venv_issues_no_pip_call(tmp_path, fake):
    root = _repo(tmp_path, "r")
    (root / "requirements-dev.txt").write_text("yaml\n", encoding="utf-8")
    fake["set_walk"](("worktree", "mk", str(root)))
    fte.fleet_test_env_items(tmp_path, "engine-py", install=True)
    assert all("pip" not in argv for argv, _, _ in fake["calls"])
    assert fake["calls"][0][0][0] == "engine-py"


def test_install_false_issues_no_pip_call(tmp_path, fake):
    root = _repo(tmp_path, "r", venv="win")
    (root / "requirements-dev.txt").write_text("yaml\n", encoding="utf-8")
    fake["set_walk"](("worktree", "mk", str(root)))
    fte.fleet_test_env_items(tmp_path, "py", install=False)
    assert all("pip" not in argv for argv, _, _ in fake["calls"])


def test_total_budget_constants_pinned():
    assert fte.FLEET_PROBE_PROCESS_BUDGET_S == 0.5 and fte.FLEET_COLLECT_TOTAL_BUDGET_S == 240
    assert fte.FLEET_REPO_BUDGET_S == 120 and fte.FLEET_PROBE_KILL_CAP_S == 20
    assert not hasattr(fte, "FLEET_COLLECT_TIMEOUT_S")


def test_hanging_repo_stays_within_per_repo_bound_and_later_repos_still_report(tmp_path, fake, monkeypatch):
    hang = _repo(tmp_path, "hang", venv="posix")
    (hang / "requirements-dev.txt").write_text("yaml\n", encoding="utf-8")
    later = _repo(tmp_path, "later")
    fake["set_walk"](("worktree", "hang", str(hang)), ("worktree", "later", str(later)))
    clock = {"now": 0.0}
    monkeypatch.setattr(fte.time, "monotonic", lambda: clock["now"])

    def responder(argv, cwd, timeout):
        if Path(cwd) == hang:
            clock["now"] += timeout
            raise subprocess.TimeoutExpired(argv, timeout)
        return _proc(0, "3 tests collected in 0.1s")

    fake["responder"] = responder
    items = _by_name(fte.fleet_test_env_items(tmp_path, "py", install=True))
    spent = sum(t for _, cwd, t in fake["calls"] if cwd == hang)
    assert spent <= fte.FLEET_REPO_BUDGET_S - fte.FLEET_PROBE_KILL_CAP_S < fte.FLEET_TEST_DEP_INSTALL_SECS
    assert items["fleet-test-env:hang"].ok and items["fleet-test-env:hang"].warn
    assert items["fleet-test-env:hang"].detail.startswith("unmeasured:")
    assert items["fleet-test-env:later"].ok and items["fleet-test-env:later"].detail == "collected 3"


def test_baseline_path_is_under_settings_home(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    assert fte.baseline_path() == (tmp_path / "fleet-test-env-baseline.json")


def test_baseline_path_unresolved_settings_home_is_typed_refusal(monkeypatch):
    from coordinator_core import _settings_home

    def boom():
        raise RuntimeError("no home")

    monkeypatch.setattr(_settings_home, "settings_home", boom)
    with pytest.raises(fte.FleetBaselineError, match="settings home"):
        fte.baseline_path()


def test_record_then_load_round_trips_failing_names(tmp_path):
    from coordinator_core.install.setup_check import CheckItem

    path = tmp_path / "sub" / "b.json"
    items = [CheckItem("fleet-test-env:a", False, "missing: x"), CheckItem("fleet-test-env:b", True, "collected 3")]
    assert fte.record_baseline(items, path) == ["fleet-test-env:a"]
    assert fte.load_baseline(path) == {"fleet-test-env:a"}


def test_load_baseline_absent_or_corrupt_is_empty(tmp_path):
    assert fte.load_baseline(tmp_path / "none.json") == set()
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    assert fte.load_baseline(bad) == set()


def test_apply_baseline_passes_only_baselined_failures():
    from coordinator_core.install.setup_check import CheckItem

    items = [
        CheckItem("fleet-test-env:a", False, "missing: x"),
        CheckItem("fleet-test-env:new", False, "missing: y"),
        CheckItem("fleet-test-env:ok", True, "collected 3"),
    ]
    out = {i.name: i for i in fte.apply_baseline(items, {"fleet-test-env:a", "fleet-test-env:ok"})}
    assert out["fleet-test-env:a"].ok and out["fleet-test-env:a"].detail == "baselined: missing: x"
    assert not out["fleet-test-env:new"].ok
    assert out["fleet-test-env:ok"].detail == "collected 3"
