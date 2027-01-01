"""landed-tree-test-verify on tmp_path git repos: names and tests are judged from the committed tree."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
from coordinator_core.testing import git_setup

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_CLI = Path(__file__).resolve().parents[1] / "landed-tree-test-verify.py"
_GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)

HEAD_FILES = {
    "pkg/__init__.py": "",
    "pkg/idx.py": "def add_run():\n    return 1\n",
    "pkg/mod.py": "from pkg import idx\n\n\ndef run():\n    return idx.add_run()\n",
    "pkg/tests/__init__.py": "",
    "pkg/tests/test_mod.py": "from pkg import mod\n\n\ndef test_run():\n    assert mod.run() == 1\n",
}
DIRTY_IDX = "def add_run():\n    return 1\n\n\ndef record_claim():\n    return 2\n\n\nCONST = 3\n"


def _git(repo: Path, *args: str) -> None:
    git_setup.run([*_GIT, "-C", str(repo), *args], check=True, capture_output=True, creationflags=_FLAGS)


def _write(repo: Path, files: dict) -> None:
    for rel, text in files.items():
        f = repo / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text, encoding="utf-8", newline="\n")


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _write(root, HEAD_FILES)
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "head")
    _pin(root, sys.executable)
    return root


def _pin(root: Path, command: str) -> None:
    (root / "coordinator.local.md").write_text(f'---\ntargeted_test_python: "{command}"\n---\n', encoding="utf-8")


def _verify(repo: Path, *paths: str):
    return subprocess.run(
        [sys.executable, str(_CLI), "--repo", str(repo), "--paths", *paths, "--workers", "1"],
        capture_output=True, text=True, creationflags=_FLAGS,
    )


def test_clean_tree_passes_and_leaves_no_scratch(repo: Path):
    _write(repo, {"pkg/mod.py": HEAD_FILES["pkg/mod.py"] + "\n# touched\n"})
    res = _verify(repo, "pkg/mod.py")
    assert res.returncode == 0, res.stdout + res.stderr
    assert "PASS" in res.stdout
    assert not (repo / "scratch" / "landed-tree-verify").exists()


def test_attribute_call_on_uncommitted_function_is_refused(repo: Path):
    _write(repo, {
        "pkg/idx.py": DIRTY_IDX,
        "pkg/caller.py": "def f():\n    from pkg import idx\n    idx.record_claim()\n",
    })
    res = _verify(repo, "pkg/caller.py")
    assert res.returncode == 1, res.stdout + res.stderr
    assert "pkg.idx.record_claim" in res.stdout


def test_touched_files_test_importing_uncommitted_name_is_refused(repo: Path):
    _git(repo, "rm", "-q", "--cached", "pkg/tests/test_mod.py")
    _write(repo, {"pkg/idx.py": DIRTY_IDX, "pkg/mod.py": HEAD_FILES["pkg/mod.py"] + "\n# touched\n"})
    _write(repo, {"pkg/tests/test_mod.py": "from pkg.idx import CONST\n\n\ndef test_c():\n    assert CONST\n"})
    _git(repo, "add", "pkg/tests/test_mod.py")
    _git(repo, "commit", "-qm", "test names CONST")
    res = _verify(repo, "pkg/mod.py")
    assert res.returncode == 1, res.stdout + res.stderr
    assert "pkg.idx.CONST" in res.stdout


def test_test_that_only_passes_with_worktree_dirt_fails_from_the_committed_tree(repo: Path):
    _write(repo, {
        "pkg/tests/test_mod.py": (
            "import pkg.idx as idx\n\n\ndef test_helper():\n    name = 'helper'\n    assert getattr(idx, name)() == 7\n"
        ),
    })
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "test wants helper")
    _write(repo, {"pkg/idx.py": HEAD_FILES["pkg/idx.py"] + "\n\ndef helper():\n    return 7\n"})
    _write(repo, {"pkg/mod.py": HEAD_FILES["pkg/mod.py"] + "\n# touched\n"})
    res = _verify(repo, "pkg/mod.py")
    assert res.returncode == 1, res.stdout + res.stderr
    assert "tests fail in the landed tree" in res.stdout


def test_landing_the_dependency_too_passes_the_same_test(repo: Path):
    _write(repo, {
        "pkg/tests/test_mod.py": (
            "import pkg.idx as idx\n\n\ndef test_helper():\n    name = 'helper'\n    assert getattr(idx, name)() == 7\n"
        ),
    })
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "test wants helper")
    _write(repo, {"pkg/idx.py": HEAD_FILES["pkg/idx.py"] + "\n\ndef helper():\n    return 7\n"})
    res = _verify(repo, "pkg/idx.py", "pkg/mod.py")
    assert res.returncode == 0, res.stdout + res.stderr


def test_module_without_covering_tests_passes_on_name_check_alone(repo: Path):
    _write(repo, {"pkg/lonely.py": "X = 1\n"})
    res = _verify(repo, "pkg/lonely.py")
    assert res.returncode == 0, res.stdout + res.stderr
    assert "no covering tests" in res.stdout


def test_not_a_git_repo_could_not_run(tmp_path: Path):
    res = _verify(tmp_path, "x.py")
    assert res.returncode == 2
    assert "allowed" in res.stdout


def test_foreign_repo_with_an_unresolved_pin_could_not_run_never_the_engine_interpreter(repo: Path):
    _pin(repo, "/no/such/python-xyz")
    _write(repo, {"pkg/mod.py": HEAD_FILES["pkg/mod.py"] + "\n# touched\n"})
    res = _verify(repo, "pkg/mod.py")
    assert res.returncode == 2, res.stdout + res.stderr
    assert "interpreter-pin-defect" in res.stdout and "PASS" not in res.stdout


def test_foreign_repo_whose_pin_does_not_resolve_could_not_run(repo: Path):
    (repo / "coordinator.local.md").write_text("---\ntargeted_test_python: no-such-python\n---\n", encoding="utf-8")
    _write(repo, {"pkg/mod.py": HEAD_FILES["pkg/mod.py"] + "\n# touched\n"})
    res = _verify(repo, "pkg/mod.py")
    assert res.returncode == 2, res.stdout + res.stderr
    assert "interpreter-pin-defect" in res.stdout


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX wrapper script")
def test_foreign_repo_tests_run_under_the_repos_distinct_pin(repo: Path, tmp_path: Path):
    log = tmp_path / "pin-ran.log"
    wrapper = tmp_path / "bin" / "python3.13"
    wrapper.parent.mkdir()
    wrapper.write_text(f'#!/bin/sh\necho "$@" >> "{log}"\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
    wrapper.chmod(0o755)
    _pin(repo, str(wrapper))
    _write(repo, {"pkg/mod.py": HEAD_FILES["pkg/mod.py"] + "\n# touched\n"})
    res = _verify(repo, "pkg/mod.py")
    assert res.returncode == 0, res.stdout + res.stderr
    assert "-m pytest" in log.read_text(encoding="utf-8")


def _load_cli():
    import importlib.util

    spec = importlib.util.spec_from_file_location("landed_tree_test_verify_inproc", _CLI)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_held_admission_could_not_run_and_spawns_no_pytest(repo: Path, monkeypatch):
    from coordinator_core.bash_guards import _heavy_command_class as hcc

    cli = _load_cli()
    _write(repo, {"pkg/mod.py": HEAD_FILES["pkg/mod.py"] + "\n# touched\n"})
    monkeypatch.setattr(hcc, "admit_before_spawn", lambda key, peak: hcc.SpawnAdmission(False, "HOLD memory", key, peak))
    monkeypatch.setattr(cli, "_run_admitted", lambda *a, **k: pytest.fail("pytest spawned despite a held admission"))
    lines: list = []
    rc = cli.verify(repo, ["pkg/mod.py"], [], timeout=30, workers=1, out=lines.append)
    assert rc == cli.COULD_NOT_RUN and any("not admitted (HOLD memory)" in line for line in lines)


def test_admitted_pytest_registers_then_releases_its_child(repo: Path, monkeypatch):
    from coordinator_core.bash_guards import _heavy_command_class as hcc

    cli = _load_cli()
    calls: list = []
    monkeypatch.setattr(hcc, "register_spawn", lambda key, peak, pid: calls.append(("reg", key)))
    monkeypatch.setattr(hcc, "release_spawn", lambda key, pid: calls.append(("rel", key)))
    admission = hcc.SpawnAdmission(True, "ADMIT", "k", 1.0)
    done = cli._run_admitted([sys.executable, "-c", "print('hi')"], repo, dict(__import__("os").environ), 30, admission)
    assert done.returncode == 0 and "hi" in done.stdout and calls == [("reg", "k"), ("rel", "k")]
    with pytest.raises(subprocess.TimeoutExpired):
        cli._run_admitted([sys.executable, "-c", "import time; time.sleep(30)"], repo, dict(__import__("os").environ), 0.5, admission)
    assert calls[-1] == ("rel", "k")


_LOWERED = "BelowNormal" if sys.platform == "win32" else f"nice {max(10, __import__('os').getpriority(__import__('os').PRIO_PROCESS, 0))}"


def _report_line(text: str) -> str:
    return next(line for line in text.splitlines() if line.startswith("landed-tree-verify: scanned="))


def test_a_passing_run_reports_the_changed_path_its_needs_and_the_lowered_priority(repo: Path):
    _write(repo, {"pkg/mod.py": HEAD_FILES["pkg/mod.py"] + "\n# touched\n"})
    res = _verify(repo, "pkg/mod.py")
    assert res.returncode == 0, res.stdout + res.stderr
    line = _report_line(res.stdout)
    assert "scanned=1 [pkg/mod.py]" in line and "pkg/idx.py" in line and "pkg/mod.py" not in line.split("needs=")[1]
    assert "whole_tree=no" in line and f"priority={_LOWERED}" in line


def test_name_check_only_and_refused_runs_report_with_no_child_priority(repo: Path):
    _write(repo, {"pkg/lonely.py": "X = 1\n"})
    only = _verify(repo, "pkg/lonely.py")
    assert only.returncode == 0 and "scanned=1 [pkg/lonely.py]" in _report_line(only.stdout)
    assert _report_line(only.stdout).endswith("priority=none")
    _write(repo, {"pkg/idx.py": DIRTY_IDX, "pkg/caller.py": "def f():\n    from pkg import idx\n    idx.record_claim()\n"})
    refused = _verify(repo, "pkg/caller.py")
    assert refused.returncode == 1 and _report_line(refused.stdout).endswith("priority=none")


def test_a_timed_out_child_still_reports_its_priority(repo: Path, monkeypatch):
    cli = _load_cli()
    _write(repo, {"pkg/mod.py": HEAD_FILES["pkg/mod.py"] + "\n# touched\n"})
    real = cli._run_admitted

    def slow(argv, cwd, env, timeout, admission, priority_out=None):
        return real([sys.executable, "-c", "import time; time.sleep(30)"], cwd, env, 0.5, admission, priority_out)

    monkeypatch.setattr(cli, "_run_admitted", slow)
    lines: list = []
    rc = cli.verify(repo, ["pkg/mod.py"], [], timeout=30, workers=1, out=lines.append)
    assert rc == cli.COULD_NOT_RUN
    assert any("TimeoutExpired" in line for line in lines)
    assert f"priority={_LOWERED}" in _report_line("\n".join(lines))


def test_a_closure_cut_at_the_cap_says_the_needs_list_is_cut(repo: Path, monkeypatch):
    cli = _load_cli()
    monkeypatch.setattr(cli, "_CLOSURE_CAP", 2)
    _write(repo, {"pkg/mod.py": HEAD_FILES["pkg/mod.py"] + "\n# touched\n"})
    lines: list = []
    cli.verify(repo, ["pkg/mod.py"], [], timeout=30, workers=1, out=lines.append)
    assert "needs list cut at the 2-file closure cap" in _report_line("\n".join(lines))


def test_the_pytest_child_is_below_normal_priority(repo: Path):
    from coordinator_core.bash_guards import _heavy_command_class as hcc

    probe = """import os, sys, time; time.sleep(0.5); print("nice", os.getpriority(os.PRIO_PROCESS, 0) if sys.platform != "win32" else __import__("psutil").Process().nice() == __import__("psutil").BELOW_NORMAL_PRIORITY_CLASS)"""
    done = _load_cli()._run_admitted(
        [sys.executable, "-c", probe], repo, dict(__import__("os").environ), 30, hcc.SpawnAdmission(True, "ADMIT", "k", 1.0))
    assert ("nice True" if sys.platform == "win32" else _LOWERED) in done.stdout
