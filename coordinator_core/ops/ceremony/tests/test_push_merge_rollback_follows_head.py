"""When the branch moves under the push ladder's merge, index and files end at HEAD, never at the tip the ladder started from."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.ceremony import git_native, push as push_mod
from coordinator_core.ops.ceremony.tests.test_push_merge_branch_identity import (
    _LOCAL,
    _REMOTE,
    _git,
    _mismatched_repo_with_moved_remote,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    made = _mismatched_repo_with_moved_remote(tmp_path)
    _git(["fetch", "-q", "origin"], made)
    _git(["push", "-q", "origin", f"origin/{_REMOTE}:refs/heads/{_LOCAL}"], made)
    _git(["fetch", "-q", "origin"], made)
    return made


def _before(monkeypatch: pytest.MonkeyPatch, name: str, act) -> None:
    """Run `act` once, right before the ladder's first call of `git_native.<name>`."""
    real, done = getattr(git_native, name), []

    def spy(*args, **kwargs):
        if not done:
            done.append(True)
            act()
        return real(*args, **kwargs)

    monkeypatch.setattr(git_native, name, spy)


def _status(repo: Path) -> str:
    return _git(["status", "--porcelain"], repo)


@pytest.mark.parametrize("gap", ["read_tree_merge_update", "update_ref"])
def test_a_peers_merge_of_the_same_upstream_is_not_undone_on_disk(repo, monkeypatch, gap) -> None:
    if gap == "read_tree_merge_update":
        _before(monkeypatch, gap, lambda: _git(["merge", "-q", "--no-edit", f"origin/{_LOCAL}"], repo))
    else:
        def merged() -> None:
            tree = _git(["write-tree"], repo).strip()
            head = _git(["rev-parse", "HEAD"], repo).strip()
            made = _git(["commit-tree", tree, "-p", head, "-p", f"origin/{_LOCAL}", "-m", "peer merge"], repo).strip()
            _git(["update-ref", f"refs/heads/{_LOCAL}", made, head], repo)

        _before(monkeypatch, gap, merged)

    code, reason = push_mod._rebase_onto_fetched_ref(repo, f"origin/{_LOCAL}", _LOCAL)

    assert code != 0 and "update-ref" in reason
    assert (repo / "peer.txt").exists() and (repo / "ours.txt").exists()
    assert _status(repo) == ""


def test_a_peers_later_commit_on_top_of_its_merge_stays_on_disk(repo, monkeypatch) -> None:
    def merge_and_commit() -> None:
        _git(["merge", "-q", "--no-edit", f"origin/{_LOCAL}"], repo)
        (repo / "later.txt").write_text("later", encoding="utf-8")
        _git(["add", "--", "later.txt"], repo)
        _git(["commit", "-q", "-m", "later"], repo)

    _before(monkeypatch, "read_tree_merge_update", merge_and_commit)

    push_mod._rebase_onto_fetched_ref(repo, f"origin/{_LOCAL}", _LOCAL)

    assert (repo / "later.txt").exists() and (repo / "peer.txt").exists()
    assert _status(repo) == ""


def test_a_peers_plain_commit_still_takes_the_unmerged_files_back(repo, monkeypatch) -> None:
    def commit_own_file() -> None:
        (repo / "own.txt").write_text("own", encoding="utf-8")
        head = _git(["rev-parse", "HEAD"], repo).strip()
        _git(["add", "--", "own.txt"], repo)
        _git(["rm", "-q", "--cached", "--", "peer.txt"], repo)
        tree = _git(["write-tree"], repo).strip()
        _git(["add", "--", "peer.txt"], repo)
        made = _git(["commit-tree", tree, "-p", head, "-m", "own"], repo).strip()
        _git(["update-ref", f"refs/heads/{_LOCAL}", made, head], repo)

    _before(monkeypatch, "update_ref", commit_own_file)

    code, _reason = push_mod._rebase_onto_fetched_ref(repo, f"origin/{_LOCAL}", _LOCAL)

    assert code != 0
    assert (repo / "own.txt").exists() and not (repo / "peer.txt").exists()
    assert _status(repo) == ""


def test_a_head_read_cached_before_the_peers_merge_is_not_trusted(repo, monkeypatch) -> None:
    from coordinator_core.git.call_io_scope import call_io_scope

    _before(monkeypatch, "read_tree_merge_update", lambda: _git(["merge", "-q", "--no-edit", f"origin/{_LOCAL}"], repo))

    with call_io_scope():
        push_mod._rebase_onto_fetched_ref(repo, f"origin/{_LOCAL}", _LOCAL)

    assert (repo / "peer.txt").exists()
    assert _status(repo) == ""
