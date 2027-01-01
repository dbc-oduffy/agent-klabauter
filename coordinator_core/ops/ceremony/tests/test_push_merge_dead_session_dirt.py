"""A diverged branch blocked by a dead session's tracked edit is published, and so is one blocked by a live or unattributed edit, which stays untouched."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.ceremony import dirt_aside, git_native
from coordinator_core.testing import git_setup
from coordinator_core.ops.ceremony import push as push_mod

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_BRANCH = "work/vm/2026-12-19"
_PLAN = "plan.md"
_BASE = "a\nb\nc\nd\ne\nf\ng\nh\n"


def _git(args, cwd) -> str:
    return git_setup.run(
        ["git", *args],
        cwd=str(cwd),
        check=True,
        capture_output=True,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout


def _setup(tmp_path: Path, dirty_text: str) -> tuple[Path, Path]:
    """Local and upstream diverge; upstream edits `plan.md` line 8, the worktree holds `dirty_text`."""
    origin = tmp_path / "origin.git"
    _git(["init", "-q", "--bare", str(origin)], tmp_path)
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(["init", "-q"], repo)
    _git(["config", "user.email", "t@t.example"], repo)
    _git(["config", "user.name", "t"], repo)
    _git(["checkout", "-q", "-b", _BRANCH], repo)
    (repo / _PLAN).write_text(_BASE, encoding="utf-8")
    _git(["add", "--", _PLAN], repo)
    _git(["commit", "-q", "-m", "seed"], repo)
    _git(["remote", "add", "origin", str(origin)], repo)
    _git(["push", "-q", "-u", "origin", _BRANCH], repo)

    other = tmp_path / "other"
    _git(["clone", "-q", str(origin), str(other)], tmp_path)
    _git(["config", "user.email", "t@t.example"], other)
    _git(["config", "user.name", "t"], other)
    _git(["checkout", "-q", _BRANCH], other)
    (other / _PLAN).write_text(_BASE.replace("h\n", "h-upstream\n"), encoding="utf-8")
    _git(["add", "--", "."], other)
    _git(["commit", "-q", "-m", "peer"], other)
    _git(["push", "-q", "origin", _BRANCH], other)

    (repo / "ours.txt").write_text("ours\n", encoding="utf-8")
    _git(["add", "--", "ours.txt"], repo)
    _git(["commit", "-q", "-m", "ours"], repo)
    _git(["fetch", "-q", "origin"], repo)
    (repo / _PLAN).write_text(dirty_text, encoding="utf-8")
    return repo, origin


def _attribution(monkeypatch, holders, dead):
    monkeypatch.setattr(
        dirt_aside,
        "attribute",
        lambda root, paths: {p: {"holders": list(holders), "dead": dead} for p in paths},
    )


def _remote_tip(origin, tmp_path) -> str:
    return _git(["--git-dir", str(origin), "rev-parse", _BRANCH], tmp_path).strip()


def _assert_published_only(repo, origin, tmp_path, reason, local_tip) -> None:
    """The remote tip is a merge carrying the local tip; the local branch and index did not move."""
    remote_tip = _remote_tip(origin, tmp_path)
    assert reason.startswith(f"{push_mod._PUBLISHED_WITHOUT_WORKTREE}{remote_tip}|")
    parents = _git(["--git-dir", str(origin), "rev-list", "--parents", "-n1", remote_tip], tmp_path).split()[1:]
    assert len(parents) == 2 and local_tip in parents
    assert _git(["diff", "--cached", "--name-only"], repo) == ""


def test_dead_session_edit_is_set_aside_published_and_restored(tmp_path, monkeypatch):
    dirty = _BASE.replace("a\n", "a-dead-session\n", 1)
    repo, origin = _setup(tmp_path, dirty)
    local_tip = _git(["rev-parse", "HEAD"], repo).strip()
    remote_old = _remote_tip(origin, tmp_path)
    _attribution(monkeypatch, ["dead-sid"], True)

    outcome = push_mod.push_with_retry(repo)

    assert outcome.exit_code == 0, (outcome.failed, outcome.unconfirmed)
    remote_tip = _remote_tip(origin, tmp_path)
    parents = _git(["--git-dir", str(origin), "rev-list", "--parents", "-n1", remote_tip], tmp_path).split()[1:]
    assert sorted(parents) == sorted([local_tip, remote_old])
    assert _git(["rev-parse", "HEAD"], repo).strip() == remote_tip
    assert (repo / _PLAN).read_text(encoding="utf-8") == dirty.replace("h\n", "h-upstream\n")
    assert _git(["status", "--porcelain", "--", _PLAN], repo).startswith(" M")
    records = dirt_aside.list_records(repo)
    assert len(records) == 1 and list(records[0]["paths"]) == [_PLAN]
    assert records[0]["paths"][_PLAN]["holders"] == ["dead-sid"]


def test_dead_session_edit_conflicting_with_the_merge_is_left_named(tmp_path, monkeypatch):
    dirty = _BASE.replace("h\n", "h-dead-session\n")
    repo, origin = _setup(tmp_path, dirty)
    _attribution(monkeypatch, ["dead-sid"], True)

    code, reason = push_mod._rebase_onto_fetched_ref(repo, f"origin/{_BRANCH}", _BRANCH)

    assert code == 0
    record_id = dirt_aside.list_records(repo)[0]["record_id"]
    assert f"merge recovery advanced {_BRANCH}; dirt-aside {record_id} left named: {_PLAN}" in reason
    assert "push.restore_dirt_aside" in reason
    assert _git(["status", "--porcelain", "--", _PLAN], repo) == ""
    assert (repo / _PLAN).read_text(encoding="utf-8") == _BASE.replace("h\n", "h-upstream\n")
    assert dirt_aside.list_records(repo)[0]["restored"] is False


def test_dead_session_edit_with_retry_still_refused_is_restored_and_published(tmp_path, monkeypatch):
    dirty = _BASE.replace("a\n", "a-dead-session\n", 1)
    repo, origin = _setup(tmp_path, dirty)
    local_tip = _git(["rev-parse", "HEAD"], repo).strip()
    _attribution(monkeypatch, ["dead-sid"], True)
    real = git_native.read_tree_merge_update
    calls = []

    def refusing_after_aside(cwd, old_sha, new_sha):
        calls.append((old_sha, new_sha))
        if dirt_aside.list_records(cwd):
            return git_native.GitResult(1, "", "error: Entry 'plan.md' not uptodate. Cannot merge.")
        return real(cwd, old_sha, new_sha)

    monkeypatch.setattr(git_native, "read_tree_merge_update", refusing_after_aside)

    code, reason = push_mod._rebase_onto_fetched_ref(repo, f"origin/{_BRANCH}", _BRANCH)

    record_id = dirt_aside.list_records(repo)[0]["record_id"]
    assert code == 0, reason
    _assert_published_only(repo, origin, tmp_path, reason, local_tip)
    assert "not uptodate" in reason and record_id in reason
    assert (repo / _PLAN).read_text(encoding="utf-8") == dirty
    assert _git(["rev-parse", "HEAD"], repo).strip() == local_tip


def test_live_session_edit_publishes_and_names_holder_and_next_step(tmp_path, monkeypatch):
    dirty = _BASE.replace("a\n", "a-live-session\n", 1)
    repo, origin = _setup(tmp_path, dirty)
    local_tip = _git(["rev-parse", "HEAD"], repo).strip()
    _attribution(monkeypatch, ["live-sid"], False)

    code, reason = push_mod._rebase_onto_fetched_ref(repo, f"origin/{_BRANCH}", _BRANCH)

    assert code == 0, reason
    _assert_published_only(repo, origin, tmp_path, reason, local_tip)
    assert "not uptodate" in reason
    assert f"held by live session(s) {_PLAN}: live-sid" in reason
    assert f"next step: the holder commits or releases {_PLAN}, then this checkout can take the merge" in reason
    assert dirt_aside.list_records(repo) == []
    assert _git(["rev-parse", "HEAD"], repo).strip() == local_tip
    assert (repo / _PLAN).read_text(encoding="utf-8") == dirty


def test_unattributed_edit_publishes_with_hand_next_step(tmp_path, monkeypatch):
    dirty = _BASE.replace("a\n", "a-nobody\n", 1)
    repo, origin = _setup(tmp_path, dirty)
    local_tip = _git(["rev-parse", "HEAD"], repo).strip()
    _attribution(monkeypatch, [dirt_aside.UNATTRIBUTED], False)

    code, reason = push_mod._rebase_onto_fetched_ref(repo, f"origin/{_BRANCH}", _BRANCH)

    assert code == 0, reason
    _assert_published_only(repo, origin, tmp_path, reason, local_tip)
    assert f"{_PLAN} held by unattributed; next step: commit or discard by hand" in reason
    assert dirt_aside.list_records(repo) == []
    assert _git(["rev-parse", "HEAD"], repo).strip() == local_tip
    assert (repo / _PLAN).read_text(encoding="utf-8") == dirty


def test_live_edit_and_untracked_collision_publish_on_every_later_push(tmp_path, monkeypatch):
    dirty = _BASE.replace("a\n", "a-live-session\n", 1)
    repo, origin = _setup(tmp_path, dirty)
    other = tmp_path / "other"
    (other / "new.txt").write_text("upstream\n", encoding="utf-8")
    _git(["add", "--", "new.txt"], other)
    _git(["commit", "-q", "-m", "peer adds a path"], other)
    _git(["push", "-q", "origin", _BRANCH], other)
    (repo / "new.txt").write_text("local untracked\n", encoding="utf-8")
    _attribution(monkeypatch, ["live-sid"], False)

    for n in (1, 2):
        (repo / f"later{n}.txt").write_text("x\n", encoding="utf-8")
        _git(["add", "--", f"later{n}.txt"], repo)
        _git(["commit", "-q", "-m", f"later {n}"], repo)
        local_tip = _git(["rev-parse", "HEAD"], repo).strip()
        outcome = push_mod.push_with_retry(repo)
        assert outcome.exit_code == 0, (outcome.failed, outcome.unconfirmed)
        _git(["--git-dir", str(origin), "merge-base", "--is-ancestor", local_tip, _BRANCH], tmp_path)
        assert _git(["rev-parse", "HEAD"], repo).strip() == local_tip

    assert (repo / _PLAN).read_text(encoding="utf-8") == dirty
    assert (repo / "new.txt").read_text(encoding="utf-8") == "local untracked\n"


def test_staged_edit_publishes_and_stays_staged(tmp_path, monkeypatch):
    dirty = _BASE.replace("a\n", "a-staged\n", 1)
    repo, origin = _setup(tmp_path, dirty)
    _git(["add", "--", _PLAN], repo)
    local_tip = _git(["rev-parse", "HEAD"], repo).strip()
    _attribution(monkeypatch, ["live-sid"], False)

    code, reason = push_mod._rebase_onto_fetched_ref(repo, f"origin/{_BRANCH}", _BRANCH)

    assert code == 0, reason
    assert reason.startswith(f"{push_mod._PUBLISHED_WITHOUT_WORKTREE}{_remote_tip(origin, tmp_path)}|")
    assert _git(["rev-parse", "HEAD"], repo).strip() == local_tip
    assert _git(["diff", "--cached", "--name-only"], repo).strip() == _PLAN
    assert (repo / _PLAN).read_text(encoding="utf-8") == dirty
