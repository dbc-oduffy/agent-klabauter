"""scratch_clone_failures with an injected git runner: UNREADABLE on rc != 0 or a raised OSError,
[] for a clean repo."""

from __future__ import annotations


import pytest

from coordinator_core.bash_guards._unborn_scratch_repo import UNREADABLE, scratch_clone_failures
from pathlib import Path

pytestmark = pytest.mark.complete


def _scratch_repo(tmp_path) -> str:
    (tmp_path / ".git").mkdir()
    clone = tmp_path / "scratch" / "c"
    (clone / ".git").mkdir(parents=True)
    (clone / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    return str(clone)


def test_nonzero_rc_is_unreadable(tmp_path: Path) -> None:
    root = _scratch_repo(tmp_path)
    assert scratch_clone_failures(root, lambda args, cwd: (128, "")) == [UNREADABLE]


def test_raised_oserror_is_unreadable(tmp_path: Path) -> None:
    root = _scratch_repo(tmp_path)

    def boom(args, cwd):
        raise OSError("spawn failed")

    assert scratch_clone_failures(root, boom) == [UNREADABLE]


def test_clean_repo_has_no_failures(tmp_path: Path) -> None:
    root = _scratch_repo(tmp_path)
    assert scratch_clone_failures(root, lambda args, cwd: (0, "")) == []


def _clone_verdict(cwd):
    from coordinator_core.bash_guards import block_subagent_destructive_action as guard

    occupied = cwd / "occupied"
    occupied.mkdir()
    (occupied / "keep.txt").write_text("x", encoding="utf-8")
    result = guard.check(
        {
            "tool_name": "Bash",
            "tool_input": {"command": f"git clone https://example.invalid/x.git {occupied.as_posix()}"},
            "session_id": "sess1",
            "cwd": str(cwd),
            "agent_id": "deadbeef0123",
            "agent_type": "coordinator:queue-grind-op-runner",
        }
    )
    return None if result is None else result.summary


def test_clone_into_occupied_dir_outside_repo_is_allowed(tmp_path: Path) -> None:
    assert _clone_verdict(tmp_path) is None


def test_clone_into_occupied_dir_inside_repo_is_allowed(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    assert _clone_verdict(tmp_path) is None
