"""Directory pathspecs in a repo no peer can share; the many-files recipe runs and is allowed."""
from __future__ import annotations


from coordinator_core.session_hub_path import hub_for_common
from coordinator_core.testing import git_setup
import subprocess

import pytest

from coordinator_core.bash_guards import dispatch_checks as guard
from coordinator_core.bash_guards import _dc_git_probe, _dc_git_shared
from coordinator_core.bash_guards._commit_route import COMMIT_ROUTE
from coordinator_core.guard_messages.testing import envelope_of
from coordinator_core.win_portability import no_console_creationflags, no_console_passthrough_kwargs
from pathlib import Path


def _enveloped(check):
    return lambda *args, **kwargs: envelope_of(check(*args, **kwargs))

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]



def _git(repo, *args):
    return git_setup.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        capture_output=True, text=True, check=True, **no_console_creationflags(),
    )


@pytest.fixture
def fresh_repo(tmp_path: Path) -> Path:
    git_setup.run(["git", "init", "-q", str(tmp_path)], check=True, **no_console_passthrough_kwargs())
    return tmp_path


def test_fresh_repo_has_no_peer(fresh_repo) -> None:
    assert guard._bt_no_peer_can_share_the_index(str(fresh_repo), "s1")


def test_committed_repo_with_only_own_session_has_no_peer(fresh_repo) -> None:
    (fresh_repo / "a.txt").write_text("a")
    _git(fresh_repo, "add", "a.txt")
    _git(fresh_repo, "commit", "-qm", "init")
    (hub_for_common(fresh_repo / ".git") / "s1").mkdir(parents=True)
    assert guard._bt_no_peer_can_share_the_index(str(fresh_repo), "s1")


def test_a_second_session_dir_means_a_peer_may_share_the_index(fresh_repo) -> None:
    (fresh_repo / "a.txt").write_text("a")
    _git(fresh_repo, "add", "a.txt")
    _git(fresh_repo, "commit", "-qm", "init")
    sessions = hub_for_common(fresh_repo / ".git")
    (sessions / "s1").mkdir(parents=True)
    (sessions / "s2").mkdir()
    assert not guard._bt_no_peer_can_share_the_index(str(fresh_repo), "s1")


def test_subtree_foreign_paths_empty_in_a_fresh_repo(fresh_repo) -> None:
    (fresh_repo / "docs").mkdir()
    (fresh_repo / "docs" / "x.md").write_text("x")
    assert guard._bt_add_subtree_foreign_paths(
        str(fresh_repo / "docs"), str(fresh_repo), str(fresh_repo), "s1"
    ) == []


def test_blanket_add_deny_names_the_commit_route(fresh_repo, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_dc_git_shared, "_is_hazard_repo", lambda root: True)
    monkeypatch.chdir(fresh_repo)
    denied = _enveloped(guard.check_blanket_git_add)("git add .", "s1")
    assert COMMIT_ROUTE in denied["hookSpecificOutput"]["permissionDecisionReason"]
