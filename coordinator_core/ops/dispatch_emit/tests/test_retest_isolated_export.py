"""``retest_targeted --isolated-export`` is accepted and ignored: the child tests the working tree and never
builds a second tree."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import landing_export as le
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import landing_retest
from coordinator_core.ops.dispatch_emit import retest_targeted

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

RUN_ID = "run-iso"
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_TEST_SRC = "def test_value():\n    assert True\n"


def _git(root: Path, *args: str) -> None:
    git_setup.run(["git", "-C", str(root), *args], check=True, capture_output=True, creationflags=_NO_WINDOW)


def _repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.invalid")
    _git(root, "config", "user.name", "t")
    (root / "test_a.py").write_text(_TEST_SRC, encoding="utf-8")
    _git(root, "add", "test_a.py")
    _git(root, "commit", "-q", "-m", "init")
    (root / "test_a.py").write_text(_TEST_SRC + "\n# run edit\n", encoding="utf-8")
    return root


def _task_output(tmp_path: Path) -> Path:
    params = {"run_id": RUN_ID, "targeted_test_paths": ["test_a.py"]}
    out = tmp_path / "task.output"
    out.write_text(json.dumps({"next_action": {"params": params}}), encoding="utf-8")
    return out


def _pytest_run(seen: list):
    def _run(argv, cwd, *, log=None, timeout=None, append=False):
        seen.append(Path(cwd))
        cmd = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *argv[2:]]
        with open(log, "ab" if append else "wb") as sink:
            return subprocess.run(
                cmd, cwd=str(cwd), stdout=sink, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                creationflags=_NO_WINDOW,
            ).returncode

    return _run


def test_the_isolated_export_flag_runs_the_working_tree_and_builds_no_export(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_FAST_TEST_CMD", "pytest -q")
    root = _repo(tmp_path)
    out = _task_output(tmp_path)

    def _never(*_a, **_k):
        raise AssertionError("the working-tree child must not build a head export")

    monkeypatch.setattr(le, "build_head_export", _never)
    seen: list = []
    rc = retest_targeted.main(
        ["--from-task-output", str(out), "--repo-root", str(root), "--isolated-export", "--detached-child"],
        run=_pytest_run(seen), dirty=lambda r: [],
    )
    record = json.loads(landing_retest.fresh_verdict_path(root, RUN_ID).read_text(encoding="utf-8"))
    assert rc == 0 and record["status"] == "pass"
    assert seen and all(cwd == root for cwd in seen)
    assert "isolated_export" not in record and not (root / "scratch" / "warp" / RUN_ID / "export").exists()


def test_flag_is_forwarded_to_the_detached_child_only_when_set(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_FAST_TEST_CMD", "pytest -q")
    root = _repo(tmp_path)
    out = _task_output(tmp_path)
    for flag in (True, False):
        spawned: list = []
        retest_targeted.main(
            ["--from-task-output", str(out), "--repo-root", str(root), *(["--isolated-export"] if flag else [])],
            dirty=lambda r: [], spawn=lambda *a, **k: spawned.append(a[2]) or True,
        )
        assert ("--isolated-export" in spawned[0]) is flag
        landing_retest.fresh_verdict_path(root, RUN_ID).unlink()
