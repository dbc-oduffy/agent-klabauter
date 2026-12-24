"""commit_resolution: one live spawn per (index identity, HEAD); restaging, a
second index and a moved HEAD each miss the cache."""


import pytest

from coordinator_core.hooks import commit_resolution as cr
from pathlib import Path


_WORKTREE_TOUCHING = {"diff", "status", "update-index", "add", "--refresh", "ls-files"}


def test_live_spawn_failure_raises_resolution_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GIT_INDEX_FILE", raising=False)
    monkeypatch.chdir(tmp_path)
    with pytest.raises(cr.ResolutionError):
        cr.raw_text(str(tmp_path / "nope"))


def test_a_named_index_wins_over_the_environment_and_reaches_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    git_dir = tmp_path / ".git"
    git_dir.mkdir()
    named = tmp_path / "next-index-7.lock"
    monkeypatch.setenv("GIT_INDEX_FILE", str(git_dir / "index"))
    spawned = []

    def _run_git(args, **kwargs):
        spawned.append(kwargs.get("env"))

        class _Result:
            timed_out = False
            returncode = 0
            stdout_bytes = b":000000 100644 0000000 1111111 A\x00plan.md\x00"

        return _Result()

    monkeypatch.setattr(cr, "run_git", _run_git)

    assert cr._index_path(str(git_dir), str(named)) == str(named.resolve())
    assert cr.names(str(git_dir), index_file=str(named)) == ["plan.md"]
    assert spawned[0]["GIT_INDEX_FILE"] == str(named.resolve())


def test_without_a_named_index_git_inherits_its_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    git_dir = tmp_path / ".git"
    git_dir.mkdir()
    monkeypatch.delenv("GIT_INDEX_FILE", raising=False)
    spawned = []

    def _run_git(args, **kwargs):
        spawned.append(kwargs.get("env"))

        class _Result:
            timed_out = False
            returncode = 0
            stdout_bytes = b""

        return _Result()

    monkeypatch.setattr(cr, "run_git", _run_git)

    assert cr.names(str(git_dir)) == []
    assert spawned == [None]
    assert cr._index_path(str(git_dir)) == str((git_dir / "index").resolve())
