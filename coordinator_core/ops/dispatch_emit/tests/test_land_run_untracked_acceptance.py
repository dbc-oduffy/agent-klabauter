"""A run whose chunk's plan row asks ``untracked`` lands an index deletion and keeps the file on disk."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import land_run
from coordinator_core.ops.dispatch_emit.tests._git_fixture import journaled_write
from coordinator_core.ops.dispatch_emit.tests.test_ask_run_product_commit import (  # noqa: F401
    DLV,
    NODE,
    PLAN,
    SIZING,
    _call,
    _git,
    _write,
    repo,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


def _plan(repo, acceptance: str) -> None:
    _write(
        repo, PLAN,
        f"---\ntitle: p\ndeliverable_id: {DLV}\nsizing_object: {SIZING}\nprime_exit_criterion:\n"
        f"  statement: done\n  falsifier:\n    how: pytest {NODE} -q\n    expected_when_true: passes\n---\n\n"
        "## Tasks\n\n```yaml plan-tasks\n- id: C1\n  title: t\n  disposition: open\n"
        f"  acceptance: \"{acceptance}\"\n  body: |\n    b\n```\n",
    )


def _track_a(repo) -> None:
    _git(repo, "add", "a.py")
    _git(repo, "commit", "-q", "-m", "track a.py")


def test_an_untracked_row_lands_the_path_as_an_index_deletion_with_the_file_kept(repo):  # noqa: F811
    _track_a(repo)
    _plan(repo, "untracked: git ls-files a.py prints nothing")

    out = _call(repo)

    assert out.get("committed") is True, out
    assert (repo / "a.py").read_text(encoding="utf-8") == "a\n"
    assert _git(repo, "ls-tree", "-r", "--name-only", out["sha"]).split().count("a.py") == 0
    assert "D\ta.py" in _git(repo, "show", "--name-status", "--format=", out["sha"])
    assert "M\ta.py" not in _git(repo, "show", "--name-status", "--format=", out["sha"])
    from coordinator_core.ops.dispatch_emit import untrack_rows

    assert untrack_rows.parse_untrack_trailers(_git(repo, "log", "-1", "--format=%B", out["sha"])) == ["a.py"]


def test_an_ordinary_row_with_a_modified_tracked_path_still_lands_a_modification(repo):  # noqa: F811
    _track_a(repo)
    _plan(repo, "a.py differs from HEAD")
    journaled_write(repo, "run1", "a.py", "a = 2\n")

    out = _call(repo)

    assert out.get("committed") is True, out
    assert "M\ta.py" in _git(repo, "show", "--name-status", "--format=", out["sha"])
    assert _git(repo, "ls-tree", "-r", "--name-only", out["sha"]).split().count("a.py") == 1


def test_the_untracked_chunk_paths_helper_names_only_head_tracked_files_of_asking_rows(repo):  # noqa: F811
    from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest

    _plan(repo, "untracked: gone from the index")
    request = CommitRequest(chunks=(ChunkCommit(id="C1", title="t", paths=("a.py",)),), deliverable_id=DLV, plan_path=PLAN)

    assert land_run._untracked_chunk_paths(repo, request) == []
    _track_a(repo)
    assert land_run._untracked_chunk_paths(repo, request) == ["a.py"]


def test_an_unreadable_plan_spine_is_unknown_not_empty(repo, monkeypatch):  # noqa: F811
    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
    from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest

    _plan(repo, "untracked: gone")
    request = CommitRequest(chunks=(ChunkCommit(id="C1", title="t", paths=("a.py",)),), deliverable_id=DLV, plan_path=PLAN)

    def _boom(text):
        raise ValueError("garbled")

    monkeypatch.setattr(rl, "_spine_rows", _boom)

    assert land_run._untracked_chunk_paths(repo, request) is None


def test_a_mixed_plan_untracks_only_the_asking_rows_paths(repo):  # noqa: F811
    from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest

    _write(repo, "b.py", "b\n")
    _git(repo, "add", "a.py", "b.py")
    _git(repo, "commit", "-q", "-m", "track both")
    _write(
        repo, PLAN,
        f"---\ntitle: p\ndeliverable_id: {DLV}\nsizing_object: {SIZING}\nprime_exit_criterion:\n"
        f"  statement: done\n  falsifier:\n    how: pytest {NODE} -q\n    expected_when_true: passes\n---\n\n"
        "## Tasks\n\n```yaml plan-tasks\n- id: C1\n  title: t\n  disposition: open\n"
        "  acceptance: \"untracked: gone\"\n  body: |\n    b\n- id: C2\n  title: u\n  disposition: open\n"
        "  acceptance: \"b.py differs\"\n  body: |\n    b\n```\n",
    )
    request = CommitRequest(
        chunks=(ChunkCommit(id="C1", title="t", paths=("a.py",)), ChunkCommit(id="C2", title="u", paths=("b.py",))),
        deliverable_id=DLV, plan_path=PLAN,
    )

    assert land_run._untracked_chunk_paths(repo, request) == ["a.py"]


def test_an_unreadable_plan_spine_refuses_the_landing_as_untracked_plan_unreadable(repo, monkeypatch):  # noqa: F811
    _track_a(repo)
    _plan(repo, "untracked: gone")
    monkeypatch.setattr(land_run, "_untracked_chunk_paths", lambda *a, **k: None)

    out = _call(repo)

    assert out.get("refused") == "untracked-plan-unreadable" and not out.get("committed"), out


def test_an_open_merge_refuses_an_untrack_request_as_untracked_in_merge_landing(repo, monkeypatch):  # noqa: F811
    from coordinator_core.ops.dispatch_emit import merge_landing

    _track_a(repo)
    _plan(repo, "untracked: git ls-files a.py prints nothing")
    monkeypatch.setattr(
        merge_landing, "landing_plan",
        lambda *a, **k: {"paths": ["a.py"], "deleted": [], "artifacts": {}},
    )

    out = _call(repo)

    assert out.get("refused") == "untracked-in-merge-landing" and not out.get("committed"), out
