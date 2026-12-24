"""stage_dirt_snapshot.run_edits lists tracked and untracked-new paths edited at or after the stage marker."""

from __future__ import annotations

import json
import os
import subprocess
import time

import pytest

from coordinator_core.ops.dispatch_emit import stage_dirt_snapshot as snap
from coordinator_core.win_portability import no_console_creationflags
from pathlib import Path
from coordinator_core.testing import git_setup

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


def _git(repo, *args) -> None:
    git_setup.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True, **no_console_creationflags()
    )


def _age(path, seconds: int = 3600) -> None:
    t = time.time() - seconds
    os.utime(path, (t, t))


@pytest.fixture
def staged(tmp_path: Path) -> tuple[Path, Path]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")
    for rel in ("pkg/__init__.py", "pkg/b.py", "pkg/c.py", "old.py", "deep/inner/z.py", "scratch/keep.txt"):
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("v = 1\n", encoding="utf-8")
    (repo / "bare").mkdir()
    (repo / "bare" / "sub").mkdir()
    (repo / "bare" / "sub" / "t.py").write_text("t = 1\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")
    (repo / "old.py").write_text("peer = 1\n", encoding="utf-8")
    for p in repo.rglob("*"):
        if ".git" not in p.relative_to(repo).parts:
            _age(p)
    record = tmp_path / "record"
    assert snap.write_snapshot(repo, record) is not None
    marker = snap.read_snapshot(record)
    for p in (repo / "pkg", repo / "deep", repo / "deep" / "inner", repo / "bare", repo / "bare" / "sub", repo):
        os.utime(p, ns=(marker - 10**9, marker - 10**9))
    return repo, record


def _edit(path, text: str = "edited = 1\n") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_run_edits_covers_tracked_untracked_and_new_dirs(staged) -> None:
    repo, record = staged
    _edit(repo / "pkg" / "b.py")
    _edit(repo / "pkg" / "c.py")
    _edit(repo / "pkg" / "new_mod.py")
    _edit(repo / "newpkg" / "sub" / "x.py")
    _edit(repo / "deep" / "inner" / "fresh.py")
    _edit(repo / "bare" / "newdir" / "y.py")
    got = snap.run_edits(repo, record, [])
    assert got == sorted(
        [
            "pkg/b.py",
            "pkg/c.py",
            "pkg/new_mod.py",
            "newpkg/sub/x.py",
            "deep/inner/fresh.py",
            "bare/newdir/y.py",
        ]
    )


def test_declared_paths_are_not_excluded(staged) -> None:
    repo, record = staged
    _edit(repo / "pkg" / "b.py")
    assert snap.run_edits(repo, record, ["pkg/b.py"]) == ["pkg/b.py"]
    assert snap.undeclared_edits(repo, record, ["pkg/b.py"]) == []


def test_omits_pre_marker_dirt_scratch_record_dir_and_pycache(staged) -> None:
    repo, record = staged
    _edit(repo / "scratch" / "new.txt")
    _edit(repo / "pkg" / "__pycache__" / "b.cpython-311.pyc")
    _edit(repo / ".pytest_cache" / "v" / "x")
    _edit(repo / "state" / "x.md")
    _edit(repo / "pkg" / "kept.py")
    assert snap.run_edits(repo, record, []) == ["pkg/kept.py"]


def test_record_dir_inside_the_repo_is_skipped(staged) -> None:
    repo, _ = staged
    inside = repo / "recdir" / "run"
    assert snap.write_snapshot(repo, inside) is not None
    _edit(repo / "pkg" / "kept.py")
    assert snap.run_edits(repo, inside, []) == ["pkg/kept.py"]


def test_untracked_older_than_marker_is_not_a_run_edit(staged) -> None:
    repo, record = staged
    old = repo / "pkg" / "preexisting.py"
    _edit(old)
    _age(old)
    assert snap.run_edits(repo, record, []) == []


def test_no_snapshot_or_no_index_reads_empty(staged, tmp_path: Path) -> None:
    repo, record = staged
    _edit(repo / "pkg" / "b.py")
    assert snap.run_edits(repo, tmp_path / "missing", []) == []
    (repo / ".git" / "index").unlink()
    assert snap.run_edits(repo, record, []) == []


def test_run_edits_spawns_no_process(staged, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, record = staged
    _edit(repo / "pkg" / "new_mod.py")

    def boom(*a, **k):
        raise AssertionError("run_edits spawned a process")

    monkeypatch.setattr(subprocess, "Popen", boom)
    assert snap.run_edits(repo, record, []) == ["pkg/new_mod.py"]


def _declare(record: Path, *paths: str) -> None:
    record.mkdir(parents=True, exist_ok=True)
    (record / "manifest.json").write_text(json.dumps({"review_declared_paths": list(paths)}), encoding="utf-8")


def test_pre_stage_records_declared_dirty_files_only(staged, tmp_path: Path) -> None:
    repo, _ = staged
    _edit(repo / "pkg" / "b.py", "pre = 1\n")
    _edit(repo / "pkg" / "c.py", "undeclared pre = 1\n")
    record = tmp_path / "rec-pre"
    _declare(record, "pkg/b.py", "pkg/__init__.py", "bare/")
    assert snap.write_snapshot(repo, record) is not None
    got = snap.pre_stage_blobs(record)
    assert set(got) == {"pkg/b.py"}
    assert snap.pre_stage_bytes(record, got["pkg/b.py"]) == b"pre = 1\n"
    assert snap.read_snapshot(record) is not None


def test_pre_stage_empty_for_legacy_absent_and_corrupt_blob(staged, tmp_path: Path) -> None:
    repo, record = staged
    assert snap.pre_stage_blobs(record) == {}
    assert snap.pre_stage_blobs(tmp_path / "missing") == {}
    _edit(repo / "pkg" / "b.py", "pre = 1\n")
    rec = tmp_path / "rec-corrupt"
    _declare(rec, "pkg/b.py")
    snap.write_snapshot(repo, rec)
    sha = snap.pre_stage_blobs(rec)["pkg/b.py"]
    (rec / snap.PRE_STAGE_BLOB_DIR / sha).write_bytes(b"tampered\n")
    assert snap.pre_stage_bytes(rec, sha) is None


def test_pre_stage_view_drops_pre_hunk_and_keeps_own_hunk() -> None:
    from coordinator_core.ops.review_prep import _pre_stage_view

    head = b"".join(b"line %d\n" % i for i in range(30))
    pre = head.replace(b"line 3\n", b"pre 3\n")
    tree = pre.replace(b"line 25\n", b"own 25\n")
    assert _pre_stage_view(head, pre, tree) == head.replace(b"line 25\n", b"own 25\n")
    assert _pre_stage_view(head, pre, pre) == head
    assert _pre_stage_view(head, head, head.replace(b"line 25\n", b"own 25\n")) is None


def test_pre_stage_views_through_run_record(staged, tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.ops.review_prep import _pre_stage_views

    repo, _ = staged
    body = "".join(f"line {i}\n" for i in range(30))
    (repo / "pkg" / "b.py").write_text(body, encoding="utf-8")
    _git(repo, "add", "pkg/b.py")
    _git(repo, "commit", "-q", "-m", "wide")
    pre = body.replace("line 3\n", "pre 3\n")
    (repo / "pkg" / "b.py").write_text(pre, encoding="utf-8")
    run_id = "run-pre-stage"
    record = record_dir(repo, run_id)
    _declare(record, "pkg/b.py")
    assert snap.write_snapshot(repo, record) is not None
    assert _pre_stage_views(repo, run_id, ["pkg/b.py"]) == {"pkg/b.py": body.encode()}
    own = pre.replace("line 25\n", "own 25\n")
    (repo / "pkg" / "b.py").write_text(own, encoding="utf-8")
    assert _pre_stage_views(repo, run_id, ["pkg/b.py"]) == {"pkg/b.py": body.replace("line 25\n", "own 25\n").encode()}
    assert _pre_stage_views(repo, run_id, ["pkg/b.py"], skip=["pkg/b.py"]) == {}
    assert _pre_stage_views(repo, run_id, ["pkg/c.py"]) == {}
