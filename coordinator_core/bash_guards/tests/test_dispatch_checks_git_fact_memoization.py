
from __future__ import annotations

import subprocess
from pathlib import Path
from typing import List, Optional, Tuple

import pytest

from coordinator_core.bash_guards import dispatch_checks
from coordinator_core.testing import git_setup
from coordinator_core.bash_guards.dispatch_checks import (
    check_destructive_git_clean,
    check_destructive_git_orphan,
    check_destructive_git_revert,
    check_destructive_git_revert_advisory,
)
from coordinator_core.win_portability import no_console_creationflags
from coordinator_core.guard_messages.testing import envelope_of


def _enveloped(check):
    return lambda *args, **kwargs: envelope_of(check(*args, **kwargs))

pytestmark = [
    pytest.mark.spawns_process,
    pytest.mark.cadence,
]


def _deny_reason(result) -> str:
    return result["hookSpecificOutput"]["permissionDecisionReason"]


def _git(repo: Path, *args: str) -> None:
    git_setup.run(
        ["git", *args],
        cwd=str(repo),
        check=True,
        capture_output=True,
        **no_console_creationflags(),
    )


@pytest.fixture()
def repo_with_peer_work(tmp_path: Path) -> Path:
    repo = tmp_path / "shared-tree"
    (repo / "state").mkdir(parents=True)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    peer_file = repo / "state" / "peer-in-flight.md"
    peer_file.write_text("committed baseline\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "baseline")
    peer_file.write_text("committed baseline\npeer's in-flight edit\n", encoding="utf-8")
    return repo


@pytest.fixture()
def repo_with_ordinary_dirty_file(tmp_path: Path) -> Path:
    repo = tmp_path / "ordinary-tree"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    tracked = repo / "app.py"
    tracked.write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-qm", "baseline")
    tracked.write_text("x = 2\n", encoding="utf-8")
    return repo


@pytest.fixture()
def clean_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "clean-tree"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-qm", "baseline")
    return repo


@pytest.fixture()
def repo_with_droppable_commit(tmp_path: Path) -> Tuple[Path, str]:
    repo = tmp_path / "orphan-tree"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "checkout", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    (repo / "a.txt").write_text("a\n", encoding="utf-8")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-qm", "commit-a")
    sha_a = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
        **no_console_creationflags(),
    ).stdout.strip()
    (repo / "b.txt").write_text("b\n", encoding="utf-8")
    _git(repo, "add", "b.txt")
    _git(repo, "commit", "-qm", "commit-b")
    return repo, sha_a


def _counting_run_git(monkeypatch: pytest.MonkeyPatch, match_prefix: List[str]) -> List[int]:
    original = dispatch_checks._run_git
    count = [0]

    def wrapper(args, cwd=None, timeout=2.0, extra_env=None):
        if list(args[: len(match_prefix)]) == match_prefix:
            count[0] += 1
        return original(args, cwd=cwd, timeout=timeout, extra_env=extra_env)

    monkeypatch.setattr(dispatch_checks._dc_git_probe, "_run_git", wrapper)
    return count


class TestGitStatusPorcelainMemoizedAcrossSegments:

    def test_status_probe_resolved_once_across_chained_checkout_and_reset(
        self, monkeypatch: pytest.MonkeyPatch, repo_with_ordinary_dirty_file: Path
    ) -> None:
        count = _counting_run_git(monkeypatch, ["--no-optional-locks", "status", "--porcelain"])
        cmd = "git -C %s checkout -f && git -C %s reset --hard HEAD" % (
            repo_with_ordinary_dirty_file,
            repo_with_ordinary_dirty_file,
        )
        _enveloped(check_destructive_git_revert_advisory)(cmd)
        assert count[0] == 1, (
            "chained 'git checkout -f && git reset --hard HEAD' against ONE "
            "working tree spawned %d 'git status --porcelain' calls; "
            "expected exactly 1 -- the fact is loop-invariant per cwd and "
            "must resolve once." % count[0]
        )

    def test_status_probe_resolved_once_across_three_chained_segments(
        self, monkeypatch: pytest.MonkeyPatch, repo_with_ordinary_dirty_file: Path
    ) -> None:
        count = _counting_run_git(monkeypatch, ["--no-optional-locks", "status", "--porcelain"])
        # Whole-tree forms (`checkout .`, bare `reset --hard`, `stash`) deny from the command
        # string alone with no probe; test_sc_dr_023_whole_tree_deny pins them. These probing
        # shapes are the ones that reach the memoized oracle.
        cmd = "git -C %s checkout -f && git -C %s reset --hard HEAD && git -C %s checkout -f" % (
            (repo_with_ordinary_dirty_file,) * 3
        )
        _enveloped(check_destructive_git_revert_advisory)(cmd)
        assert count[0] == 1

    def test_status_probe_still_scoped_per_distinct_cwd(
        self,
        monkeypatch: pytest.MonkeyPatch,
        repo_with_ordinary_dirty_file: Path,
        clean_repo: Path,
    ) -> None:
        """The memo is keyed on `git_cwd`, not hoisted unconditionally --
        two DIFFERENT repos in the same chained command must each still get
        their own, real oracle call."""
        count = _counting_run_git(monkeypatch, ["--no-optional-locks", "status", "--porcelain"])
        cmd = "git -C %s reset --hard HEAD && git -C %s reset --hard HEAD" % (
            repo_with_ordinary_dirty_file,
            clean_repo,
        )
        _enveloped(check_destructive_git_revert_advisory)(cmd)
        assert count[0] == 2


class TestGitRevertFullPriorVerdictUnchanged:

    def test_loadbearing_dirty_tree_still_denies_on_reset_hard(
        self, repo_with_peer_work: Path
    ) -> None:
        result = _enveloped(check_destructive_git_revert)("git -C %s reset --hard HEAD" % repo_with_peer_work)
        assert result is not None
        assert "state/peer-in-flight.md" in _deny_reason(result)

    def test_loadbearing_dirty_tree_still_denies_on_chained_segments(
        self, repo_with_peer_work: Path
    ) -> None:
        cmd = "git -C %s status && git -C %s reset --hard HEAD" % (
            repo_with_peer_work,
            repo_with_peer_work,
        )
        result = _enveloped(check_destructive_git_revert)(cmd)
        assert result is not None
        assert "state/peer-in-flight.md" in _deny_reason(result)

    def test_ordinary_dirty_tree_is_advisory_not_deny(
        self, repo_with_ordinary_dirty_file: Path
    ) -> None:
        cmd = "git -C %s reset --hard HEAD" % repo_with_ordinary_dirty_file
        assert _enveloped(check_destructive_git_revert)(cmd) is None
        advisory = _enveloped(check_destructive_git_revert_advisory)(cmd)
        assert advisory is not None

    def test_clean_tree_allows(self, clean_repo: Path) -> None:
        cmd = "git -C %s checkout -f && git -C %s reset --hard HEAD" % (clean_repo, clean_repo)
        assert _enveloped(check_destructive_git_revert)(cmd) is None
        assert _enveloped(check_destructive_git_revert_advisory)(cmd) is None


class TestOrphanCurrentBranchMemoization:

    def test_reset_hard_dropping_a_commit_still_denies_with_correct_branch(
        self, repo_with_droppable_commit: Tuple[Path, str]
    ) -> None:
        repo, sha_a = repo_with_droppable_commit
        result = _enveloped(check_destructive_git_orphan)("git -C %s reset --hard %s" % (repo, sha_a))
        assert result is not None
        reason = _deny_reason(result)
        assert "branch 'main'" in reason
        assert "1 commit(s)" in reason
        assert "commit-b" in reason

    def test_reset_hard_to_current_head_allows(
        self, repo_with_droppable_commit: Tuple[Path, str]
    ) -> None:
        repo, _sha_a = repo_with_droppable_commit
        assert _enveloped(check_destructive_git_orphan)("git -C %s reset --hard HEAD" % repo) is None


@pytest.fixture()
def repo_with_untracked_non_loadbearing_file(tmp_path: Path) -> Path:
    repo = tmp_path / "clean-oracle-tree"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-qm", "baseline")
    (repo / "scratch.tmp").write_text("junk\n", encoding="utf-8")
    return repo


class TestGitCleanOracleMemoizedAcrossSegments:

    def test_clean_oracle_resolved_once_across_chained_identical_segments(
        self,
        monkeypatch: pytest.MonkeyPatch,
        repo_with_untracked_non_loadbearing_file: Path,
    ) -> None:
        count = _counting_run_git(monkeypatch, ["-c", "color.ui=never"])
        repo = repo_with_untracked_non_loadbearing_file
        cmd = "git -C %s clean -fd && git -C %s clean -fd" % (repo, repo)
        _enveloped(check_destructive_git_clean)(cmd)
        assert count[0] == 1, (
            "chained 'git clean -nd && git clean -nd' against ONE working "
            "tree spawned %d clean-oracle calls; expected exactly 1 -- the "
            "fact is loop-invariant for identical argv+cwd and must "
            "resolve once." % count[0]
        )

    def test_clean_oracle_still_scoped_per_distinct_args(
        self,
        monkeypatch: pytest.MonkeyPatch,
        repo_with_untracked_non_loadbearing_file: Path,
        clean_repo: Path,
    ) -> None:
        """The memo is keyed on the full args tuple, not hoisted
        unconditionally -- two segments naming DIFFERENT repos must each
        still get their own, real oracle call."""
        count = _counting_run_git(monkeypatch, ["-c", "color.ui=never"])
        cmd = "git -C %s clean -fd && git -C %s clean -fd" % (
            repo_with_untracked_non_loadbearing_file,
            clean_repo,
        )
        _enveloped(check_destructive_git_clean)(cmd)
        assert count[0] == 2
