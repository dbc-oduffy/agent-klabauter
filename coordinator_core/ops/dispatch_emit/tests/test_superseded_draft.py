"""superseded_draft.reclaim brings an ended run's stale draft to the landed blob and keeps the draft."""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import superseded_draft
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit.kept_work import blob_sha

pytestmark = pytest.mark.spawns_process

REL = "p.py"
BASE = b"x = 0\n"
DRAFT = b"x = 1  # stale draft\n"
LANDED = b"x = 2\n"
OTHER = b"y = 9\n"


def _git(root: Path, *args: str, stdin: bytes | None = None) -> str:
    out = git_setup.run(
        ["git", *args], cwd=root, input=stdin, capture_output=True, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return out.stdout.decode().strip()


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    return root


def _put(root: Path, data: bytes) -> str:
    return _git(root, "hash-object", "-w", "--stdin", stdin=data)


def _record(root: Path, run: str, entries: dict, status: str | None, age: float = 0.0) -> Path:
    d = root / "state" / "warp" / run
    d.mkdir(parents=True)
    (d / "touched-blobs.json").write_text(json.dumps(entries), encoding="utf-8")
    if status:
        (d / "halted.json").write_text(json.dumps({"status": status}), encoding="utf-8")
    if age:
        t = time.time() - age
        os.utime(d / "touched-blobs.json", (t, t))
    return d


def _plan(root: Path, landed: bytes | None, rel: str = REL) -> dict:
    entry = (0o100644, _put(root, landed)) if landed is not None else None
    return {rel: ((0o100644, blob_sha(BASE)), entry)}


def _draft_entry(data: bytes = DRAFT) -> dict:
    return {REL: {"base": blob_sha(BASE), "run": blob_sha(data)}}


def _setup(root: Path, status: str | None, entries: dict | None = None) -> tuple[Path, dict]:
    (root / REL).write_bytes(DRAFT)
    d = _record(root, "run-a", entries if entries is not None else _draft_entry(), status)
    return d, _plan(root, LANDED)


@pytest.mark.parametrize("status", ["halted", "landed", "superseded", "closed"])
def test_ended_run_draft_is_reclaimed_with_byte_equal_copy(repo, status):
    d, plan = _setup(repo, status)

    remaining, reclaimed = superseded_draft.reclaim(repo, repo / ".git", plan)

    assert reclaimed == [REL] and remaining == {}
    assert (repo / REL).read_bytes() == LANDED
    assert (d / "superseded-drafts" / REL).read_bytes() == DRAFT
    row = json.loads((d / "superseded-drafts.json").read_text(encoding="utf-8"))[REL]
    assert row["landed"] == plan[REL][1][1] and row["draft"] == f"superseded-drafts/{REL}"


@pytest.mark.parametrize("status", [None, "resumed"])
def test_live_or_resumed_run_draft_is_untouched(repo, status):
    d, plan = _setup(repo, status)

    remaining, reclaimed = superseded_draft.reclaim(repo, repo / ".git", plan)

    assert reclaimed == [] and remaining == plan
    assert (repo / REL).read_bytes() == DRAFT
    assert not (d / "superseded-drafts").exists()


def test_unmatched_dirt_is_untouched(repo):
    d, plan = _setup(repo, "superseded")
    (repo / REL).write_bytes(OTHER)

    remaining, reclaimed = superseded_draft.reclaim(repo, repo / ".git", plan)

    assert reclaimed == [] and remaining == plan
    assert (repo / REL).read_bytes() == OTHER
    assert not (d / "superseded-drafts").exists()


def test_run_blob_recorded_for_another_path_does_not_match(repo):
    d, plan = _setup(repo, "superseded", {"other.py": {"base": None, "run": blob_sha(DRAFT)}})

    remaining, reclaimed = superseded_draft.reclaim(repo, repo / ".git", plan)

    assert reclaimed == [] and remaining == plan
    assert (repo / REL).read_bytes() == DRAFT


def test_worktree_already_at_landed_blob_is_skipped(repo):
    d, plan = _setup(repo, "superseded", _draft_entry(LANDED))
    (repo / REL).write_bytes(LANDED)

    remaining, reclaimed = superseded_draft.reclaim(repo, repo / ".git", plan)

    assert reclaimed == [] and remaining == plan
    assert not (d / "superseded-drafts").exists()


def test_failed_copy_leaves_worktree_untouched(repo):
    d, plan = _setup(repo, "superseded")
    (d / "superseded-drafts").write_bytes(b"not a dir")

    remaining, reclaimed = superseded_draft.reclaim(repo, repo / ".git", plan)

    assert reclaimed == [] and remaining == plan
    assert (repo / REL).read_bytes() == DRAFT


def test_torn_index_leaves_worktree_untouched_and_keeps_the_index(repo):
    d, plan = _setup(repo, "superseded")
    (d / "superseded-drafts.json").write_text("{torn", encoding="utf-8")

    remaining, reclaimed = superseded_draft.reclaim(repo, repo / ".git", plan)

    assert reclaimed == [] and remaining == plan
    assert (repo / REL).read_bytes() == DRAFT
    assert (d / "superseded-drafts.json").read_text(encoding="utf-8") == "{torn"


def test_index_keeps_an_earlier_row(repo):
    d, plan = _setup(repo, "superseded")
    (d / "superseded-drafts.json").write_text(json.dumps({"earlier.py": {"draft": "x"}}), encoding="utf-8")

    _remaining, reclaimed = superseded_draft.reclaim(repo, repo / ".git", plan)

    assert reclaimed == [REL]
    assert set(json.loads((d / "superseded-drafts.json").read_text(encoding="utf-8"))) == {"earlier.py", REL}


def test_newest_ended_record_is_the_drafts_home(repo):
    (repo / REL).write_bytes(DRAFT)
    old = _record(repo, "run-old", _draft_entry(), "halted", age=1000)
    new = _record(repo, "run-new", _draft_entry(), "superseded")

    _remaining, reclaimed = superseded_draft.reclaim(repo, repo / ".git", _plan(repo, LANDED))

    assert reclaimed == [REL]
    assert (new / "superseded-drafts" / REL).read_bytes() == DRAFT
    assert not (old / "superseded-drafts").exists()


def test_live_record_does_not_shadow_an_older_ended_match(repo):
    (repo / REL).write_bytes(DRAFT)
    old = _record(repo, "run-old", _draft_entry(), "halted", age=1000)
    _record(repo, "run-live", _draft_entry(), None)

    _remaining, reclaimed = superseded_draft.reclaim(repo, repo / ".git", _plan(repo, LANDED))

    assert reclaimed == [REL]
    assert (old / "superseded-drafts" / REL).read_bytes() == DRAFT


def test_landed_deletion_unlinks_after_the_copy_verifies(repo):
    d, _plan_unused = _setup(repo, "superseded")
    plan = _plan(repo, None)

    remaining, reclaimed = superseded_draft.reclaim(repo, repo / ".git", plan)

    assert reclaimed == [REL] and remaining == {}
    assert not (repo / REL).exists()
    assert (d / "superseded-drafts" / REL).read_bytes() == DRAFT


def test_unrelated_plan_paths_stay_in_the_plan(repo):
    d, plan = _setup(repo, "superseded")
    plan.update(_plan(repo, OTHER, "q.py"))
    (repo / "q.py").write_bytes(b"dirty\n")

    remaining, reclaimed = superseded_draft.reclaim(repo, repo / ".git", plan)

    assert reclaimed == [REL] and list(remaining) == ["q.py"]
    assert (repo / "q.py").read_bytes() == b"dirty\n"


@pytest.mark.skipif(os.name == "nt", reason="exec bit is a POSIX mode")
def test_exec_bit_follows_the_landed_mode(repo):
    d, plan = _setup(repo, "superseded")
    (repo / REL).chmod(0o644)
    sha = plan[REL][1][1]
    plan[REL] = (plan[REL][0], (0o100755, sha))

    _remaining, reclaimed = superseded_draft.reclaim(repo, repo / ".git", plan)

    assert reclaimed == [REL]
    assert (repo / REL).stat().st_mode & 0o111


def test_no_records_dir_returns_the_plan_unchanged(repo):
    (repo / REL).write_bytes(DRAFT)
    plan = _plan(repo, LANDED)

    remaining, reclaimed = superseded_draft.reclaim(repo, repo / ".git", plan)

    assert reclaimed == [] and remaining == plan


def _committed_repo(root: Path) -> None:
    _git(root, "config", "user.email", "t@example.invalid")
    _git(root, "config", "user.name", "t")
    (root / REL).write_bytes(BASE)
    _git(root, "add", REL)
    _git(root, "commit", "-q", "-m", "base")


def test_commit_paths_reclaims_an_ended_runs_draft_and_reports_it(repo):
    from coordinator_core.git.commit import commit_paths, sync_report

    _committed_repo(repo)
    (repo / REL).write_bytes(DRAFT)
    d = _record(repo, "run-a", _draft_entry(), "superseded")

    outcome = commit_paths(repo, [REL], "land", supplied_blobs={REL: _put(repo, LANDED)})

    assert outcome.superseded_draft_reclaimed == (REL,)
    assert sync_report(outcome)["superseded_draft_reclaimed"] == [REL]
    assert (repo / REL).read_bytes() == LANDED
    assert (d / "superseded-drafts" / REL).read_bytes() == DRAFT


def test_commit_paths_leaves_a_live_runs_draft_unreclaimed(repo):
    from coordinator_core.git.commit import commit_paths

    _committed_repo(repo)
    (repo / REL).write_bytes(DRAFT)
    d = _record(repo, "run-a", _draft_entry(), None)

    outcome = commit_paths(repo, [REL], "land", supplied_blobs={REL: _put(repo, LANDED)})

    assert outcome.superseded_draft_reclaimed == ()
    assert not (d / "superseded-drafts").exists()


@pytest.mark.parametrize("status,expect", [("superseded", [REL]), (None, [])])
def test_merge_fold_dirty_reclaims_only_an_ended_runs_draft(repo, status, expect):
    from coordinator_core.ops.dispatch_emit import merge_commit

    (repo / REL).write_bytes(DRAFT)
    d = _record(repo, "run-a", _draft_entry(), status)
    entries = {REL: ((0o100644, blob_sha(BASE)), (0o100644, _put(repo, LANDED)))}
    snapshot: dict = {}

    folded, _unfoldable, _hunks = merge_commit._fold_dirty(
        merge_commit._Repo(repo), [REL], entries, snapshot)

    assert [p for p in folded if p in expect] == expect
    if expect:
        assert (repo / REL).read_bytes() == LANDED
        assert snapshot[REL][1] == LANDED
        assert (d / "superseded-drafts" / REL).read_bytes() == DRAFT
    else:
        assert not (d / "superseded-drafts").exists()
