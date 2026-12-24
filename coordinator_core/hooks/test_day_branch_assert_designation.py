
from __future__ import annotations

import subprocess

import pytest

from coordinator_core.daily_branch import read_configured_day_branch
from coordinator_core.testing import git_setup
from coordinator_core.hooks.day_branch_assert import (
    COMPLIANT,
    NOT_A_REPO,
    WARN,
    assert_day_branch,
)
from coordinator_core.win_portability import no_console_creationflags
from pathlib import Path

pytestmark = pytest.mark.spawns_process


def _run(argv) -> None:
    git_setup.run(argv, check=True, **no_console_creationflags())


def _init_repo(tmp_path, branch: str):
    repo = tmp_path / "repo"
    repo.mkdir()
    _run(["git", "init", "-q", str(repo)])
    _run(["git", "-C", str(repo), "checkout", "-q", "-b", branch])
    _run(["git", "-C", str(repo), "commit", "-q", "--allow-empty", "-m", "x"])
    return repo


def test_designated_branch_already_configured_is_compliant_silent(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path, "claude/compassionate-pascal-98ncw7")
    _run(["git", "-C", str(repo), "config", "coordinator.dayBranch",
          "claude/compassionate-pascal-98ncw7"])
    result = assert_day_branch(str(repo), "machine-a", "2026-09-22")
    assert result.outcome == COMPLIANT
    assert result.message == ""


def test_non_repo_root_is_silent_not_a_repo_not_detached_head_warn(tmp_path: Path) -> None:
    """F7 (GH #71): a `repo_root` with no `.git` at all (a multi-repo
    container's session root, e.g.) must not read as a genuine "detached
    HEAD / crash insurance NOT in force" finding -- it is silent, same as
    COMPLIANT."""
    non_repo = tmp_path / "container-root"
    non_repo.mkdir()
    result = assert_day_branch(str(non_repo), "machine-a", "2026-09-28")
    assert result.outcome == NOT_A_REPO
    assert result.message == ""


def test_cloud_session_learns_and_records_designation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _init_repo(tmp_path, "claude/compassionate-pascal-98ncw7")
    assert read_configured_day_branch(repo) is None

    monkeypatch.setenv("CLAUDE_CODE_REMOTE", "true")
    result = assert_day_branch(str(repo), "machine-a", "2026-09-22")

    assert result.outcome == COMPLIANT
    assert read_configured_day_branch(repo) == "claude/compassionate-pascal-98ncw7"


def test_non_cloud_session_does_not_learn_a_designation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _init_repo(tmp_path, "some-workstream-branch")
    monkeypatch.delenv("CLAUDE_CODE_REMOTE", raising=False)

    result = assert_day_branch(str(repo), "machine-a", "2026-09-22")

    assert read_configured_day_branch(repo) is None
    assert result.outcome == WARN


def test_configured_branch_survives_a_second_boot_without_the_cloud_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Once learned, the designation is honoured even if a later boot in
    the same tree does not carry CLAUDE_CODE_REMOTE (e.g. a shell
    re-invoking the assert directly) -- the record on disk is the source,
    not the env var, once written."""
    repo = _init_repo(tmp_path, "claude/compassionate-pascal-98ncw7")
    monkeypatch.setenv("CLAUDE_CODE_REMOTE", "true")
    assert_day_branch(str(repo), "machine-a", "2026-09-22")

    monkeypatch.delenv("CLAUDE_CODE_REMOTE", raising=False)
    result = assert_day_branch(str(repo), "machine-a", "2026-09-22")
    assert result.outcome == COMPLIANT


def test_cloud_container_root_records_designation_in_each_claude_branch_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cloud cwd is the dir above all checkouts (not a repo): each child
    checkout on a `claude/` branch gets dayBranch; others are left alone."""
    container = tmp_path / "container"
    container.mkdir()
    branches = {"a": "claude/sweep-abc123", "b": "claude/other-xyz", "c": "work/m/2026-10-06"}
    for name, br in branches.items():
        repo = container / name
        repo.mkdir()
        _run(["git", "init", "-q", str(repo)])
        _run(["git", "-C", str(repo), "checkout", "-q", "-b", br])
        _run(["git", "-C", str(repo), "commit", "-q", "--allow-empty", "-m", "x"])

    monkeypatch.setenv("CLAUDE_CODE_REMOTE", "true")
    result = assert_day_branch(str(container), "machine-a", "2026-10-06")

    assert result.outcome == NOT_A_REPO
    assert read_configured_day_branch(container / "a") == "claude/sweep-abc123"
    assert read_configured_day_branch(container / "b") == "claude/other-xyz"
    assert read_configured_day_branch(container / "c") is None


def test_non_cloud_container_root_records_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    container = tmp_path / "container"
    container.mkdir()
    repo = container / "a"
    repo.mkdir()
    _run(["git", "init", "-q", str(repo)])
    _run(["git", "-C", str(repo), "checkout", "-q", "-b", "claude/x"])
    _run(["git", "-C", str(repo), "commit", "-q", "--allow-empty", "-m", "x"])
    monkeypatch.delenv("CLAUDE_CODE_REMOTE", raising=False)
    assert_day_branch(str(container), "machine-a", "2026-10-06")
    assert read_configured_day_branch(repo) is None
