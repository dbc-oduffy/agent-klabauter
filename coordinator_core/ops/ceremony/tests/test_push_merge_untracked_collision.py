"""A diverged upstream is merged and published even when an untracked file shadows a path the merge adds."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.ceremony import push as push_mod
from coordinator_core.testing import git_setup

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_BRANCH = "work/vm/2026-12-18"
_COLLIDING = "fixtures/pilot.txt"


def _git(args, cwd) -> str:
    return git_setup.run(
        ["git", *args],
        cwd=str(cwd),
        check=True,
        capture_output=True,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout


def _setup(tmp_path: Path, *, conflict: bool = False) -> tuple[Path, Path]:
    origin = tmp_path / "origin.git"
    _git(["init", "-q", "--bare", str(origin)], tmp_path)
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(["init", "-q"], repo)
    _git(["config", "user.email", "t@t.example"], repo)
    _git(["config", "user.name", "t"], repo)
    _git(["checkout", "-q", "-b", _BRANCH], repo)
    (repo / "README.md").write_text("seed\n", encoding="utf-8")
    _git(["add", "--", "README.md"], repo)
    _git(["commit", "-q", "-m", "seed"], repo)
    _git(["remote", "add", "origin", str(origin)], repo)
    _git(["push", "-q", "-u", "origin", _BRANCH], repo)

    other = tmp_path / "other"
    _git(["clone", "-q", str(origin), str(other)], tmp_path)
    _git(["config", "user.email", "t@t.example"], other)
    _git(["config", "user.name", "t"], other)
    _git(["checkout", "-q", _BRANCH], other)
    (other / "fixtures").mkdir()
    (other / _COLLIDING).write_text("remote bytes\n", encoding="utf-8")
    if conflict:
        (other / "README.md").write_text("remote readme\n", encoding="utf-8")
    _git(["add", "--", "."], other)
    _git(["commit", "-q", "-m", "peer"], other)
    _git(["push", "-q", "origin", _BRANCH], other)

    (repo / "ours.txt").write_text("ours\n", encoding="utf-8")
    if conflict:
        (repo / "README.md").write_text("local readme\n", encoding="utf-8")
    _git(["add", "--", "."], repo)
    _git(["commit", "-q", "-m", "ours"], repo)
    (repo / "fixtures").mkdir()
    (repo / _COLLIDING).write_bytes(b"untracked local bytes\n")
    return repo, origin


def test_diverged_upstream_with_colliding_untracked_file_is_published(tmp_path):
    repo, origin = _setup(tmp_path)
    local_tip = _git(["rev-parse", "HEAD"], repo).strip()
    remote_old = _git(["--git-dir", str(origin), "rev-parse", _BRANCH], tmp_path).strip()
    status_before = _git(["status", "--porcelain"], repo)

    outcome = push_mod.push_with_retry(repo)

    assert outcome.exit_code == 0, (outcome.failed, outcome.unconfirmed)
    assert "declined" not in " ".join(outcome.failed)
    remote_tip = _git(["--git-dir", str(origin), "rev-parse", _BRANCH], tmp_path).strip()
    parents = _git(["--git-dir", str(origin), "rev-list", "--parents", "-n1", remote_tip], tmp_path).split()[1:]
    assert sorted(parents) == sorted([local_tip, remote_old])
    assert outcome.landed_sha == remote_tip
    assert outcome.message and "without touching the worktree" in outcome.message

    assert (repo / _COLLIDING).read_bytes() == b"untracked local bytes\n"
    assert _git(["status", "--porcelain"], repo) == status_before
    assert _git(["rev-parse", "HEAD"], repo).strip() == local_tip
    assert _git(["stash", "list"], repo) == ""


def test_real_merge_conflict_still_declines(tmp_path):
    repo, origin = _setup(tmp_path, conflict=True)
    remote_before = _git(["--git-dir", str(origin), "rev-parse", _BRANCH], tmp_path).strip()

    outcome = push_mod.push_with_retry(repo)

    assert outcome.exit_code != 0
    assert outcome.failed and "merge conflicts" in outcome.failed[0], outcome.failed
    assert _git(["--git-dir", str(origin), "rev-parse", _BRANCH], tmp_path).strip() == remote_before
