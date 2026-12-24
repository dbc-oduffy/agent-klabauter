from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from coordinator_core.win_portability import no_console_creationflags
from coordinator_core.testing import git_setup

import pytest

pytestmark = [
    pytest.mark.spawns_process,
    pytest.mark.cadence,
]

_SCRIPT = Path(__file__).parent.parent / "assert-cwd.py"


def _run(args, cwd=None):
    return subprocess.run(
        [sys.executable, str(_SCRIPT), *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        **no_console_creationflags(),
    )


def _init_git_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    git_setup.run(
        ["git", "init", "-q", "-b", "main", str(path)],
        check=True,
        **no_console_creationflags(),
    )


def test_match_exits_zero(tmp_path):
    repo = tmp_path / "repo"
    _init_git_repo(repo)

    cp = _run([str(repo)], cwd=str(repo))

    assert cp.returncode == 0, cp.stderr


def test_mismatch_exits_one_with_stderr_message(tmp_path):
    repo = tmp_path / "repo2"
    _init_git_repo(repo)
    other = tmp_path / "not-the-repo"
    other.mkdir()

    cp = _run([str(other)], cwd=str(repo))

    assert cp.returncode == 1
    assert "ERROR: cwd is" in cp.stderr
    assert str(other.resolve()) in cp.stderr


def test_not_a_git_worktree_exits_one(tmp_path):
    plain_dir = tmp_path / "not-a-repo"
    plain_dir.mkdir()

    cp = _run([str(plain_dir)], cwd=str(plain_dir))

    assert cp.returncode == 1
    assert "not inside a git working tree" in cp.stderr


def test_wrong_arg_count_exits_two(tmp_path):
    cp = _run([], cwd=str(tmp_path))
    assert cp.returncode == 2

    cp2 = _run(["a", "b"], cwd=str(tmp_path))
    assert cp2.returncode == 2
