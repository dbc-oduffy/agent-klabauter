"""check_destructive_git_clean denies an executed git clean, never `git clean` text inside another command's quoted argument."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from coordinator_core.bash_guards._dc_git_misc import check_destructive_git_clean
from coordinator_core.testing import git_setup

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    git_setup.run(
        ["git", "init", "-q"], cwd=str(tmp_path), check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    (tmp_path / "untracked-handoff.md").write_text("x")
    return tmp_path


def _check(cmd: str, repo: Path):
    return check_destructive_git_clean(cmd, payload={"cwd": str(repo)})


@pytest.mark.parametrize(
    "cmd",
    [
        'grep -n "irreversible\\|git clean\\|reset --hard" some_file.py | head -20',
        'cd . && R=1; grep -n "irreversible\\|git clean\\|reset --hard" some_file.py | head -20',
        'grep -n "git clean" some_file.py',
        'rg "git clean" .',
        'rg "foo|git clean -fd" .',
        'echo "git clean -fd"',
        'echo "a; git clean -fd"',
        "echo 'x && git clean -fdx'",
        'python3 bin/unimatrix-send.py --to peer "the git tree needs a clean-overlay"',
        'env UNIMATRIX=1 python3 bin/unimatrix-send.py --to peer "the git tree needs a clean-overlay"',
        'timeout 20 python3 bin/unimatrix-send.py --to peer "the git tree needs a clean-overlay"',
        'sudo python3 bin/unimatrix-send.py --to peer "the git tree needs a clean-overlay"',
        'nohup python3 bin/unimatrix-send.py --to peer "the git tree needs a clean-overlay" &',
        'timeout 20 python3 bin/unimatrix-send.py "a; the git tree needs a clean-overlay"',
        "bash -c \"python3 bin/unimatrix-send.py 'the git tree needs a clean-overlay'\"",
        "eval 'python3 bin/unimatrix-send.py \"the git tree needs a clean-overlay\"'",
    ],
)
def test_quoted_mention_is_not_denied(repo: Path, cmd: str) -> None:
    assert _check(cmd, repo) is None


@pytest.mark.parametrize(
    "cmd",
    [
        "git clean -fd",
        "echo hi && git clean -fd",
        "cd . ; git clean -fd",
        "(git clean -fd)",
        "$(git clean -fd)",
        "{ git clean -fd; }",
        "sudo git clean -fd",
        "git -C . clean -fd",
        "FOO=1 git clean -fd",
        'sh -c "git clean -fdx"',
        'eval "git clean -fdx"',
        "timeout 5 git clean -fd",
        "env X=1 git -C . clean -fd",
        "nice -n 5 git clean -fd",
        'sudo sh -c "git clean -fd"',
        'sh -c "git -C . clean -fd"',
        'sh -c "echo; git clean -fd"',
        'timeout 20 python3 bin/unimatrix-send.py "msg"; timeout 5 git clean -fd',
        'grep -n "git clean" some_file.py; git clean -fd',
    ],
)
def test_executed_git_clean_is_still_denied(repo: Path, cmd: str) -> None:
    result = _check(cmd, repo)
    assert result is not None
    assert "untracked-handoff.md" in str(result)
