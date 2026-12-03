"""withheld_patch: write then apply round-trips a modified, an added, a deleted and a binary path; re-apply is a no-op;
a conflicting apply is typed and leaves the tree unchanged; the apply never touches the index."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import withheld_patch as wp
from coordinator_core.ops.dispatch_emit.tests._git_fixture import _git, seed_repo

pytestmark = pytest.mark.spawns_process

RECORD = "state/runs/run-1"
BIN = bytes(range(256)) * 40


@pytest.fixture
def repo(tmp_path):
    root = seed_repo(tmp_path / "repo")
    (root / "src").mkdir()
    (root / "src" / "mod.py").write_text("a\nb\nc\n", encoding="utf-8")
    (root / "src" / "gone.py").write_text("bye\n", encoding="utf-8")
    (root / "src" / "same.py").write_text("same\n", encoding="utf-8")
    (root / "src" / "blob.bin").write_bytes(b"\0old")
    _git(["add", "."], root)
    _git(["commit", "-q", "-m", "base"], root)
    return root


def _dirty(root):
    (root / "src" / "mod.py").write_text("a\nB\nc\nd", encoding="utf-8")
    (root / "src" / "gone.py").unlink()
    (root / "src" / "blob.bin").write_bytes(BIN)
    (root / "src" / "new space.py").write_text("x = 1\r\ny = 2\n", encoding="utf-8")
    (root / "src" / "new.bin").write_bytes(BIN)
    (root / "src" / "empty.txt").write_bytes(b"")


PATHS = ["src/mod.py", "src/gone.py", "src/same.py", "src/blob.bin", "src/new space.py", "src/new.bin", "src/empty.txt"]


def _state(root):
    return {p: (root / p).read_bytes() if (root / p).exists() else None for p in PATHS}


def _reset(root):
    _git(["checkout", "-q", "HEAD", "--", "src"], root)
    _git(["clean", "-fdq", "--", "src"], root)


def test_round_trip_and_idempotent(repo):
    _dirty(repo)
    want = _state(repo)
    index_before = _git(["status", "--porcelain"], repo)
    rel = wp.write_withheld_patch(repo, RECORD, PATHS)
    assert rel == f"{RECORD}/withheld.patch"
    assert (repo / rel).is_file()
    assert "src/same.py" not in (repo / rel).read_text(encoding="utf-8", errors="replace")

    _reset(repo)
    assert _state(repo) != want
    cached_before = _git(["diff", "--cached", "--name-only"], repo)
    res = wp.apply_withheld_patch(repo, RECORD)
    assert res["status"] == wp.APPLIED, res
    assert _state(repo) == want
    assert _git(["diff", "--cached", "--name-only"], repo) == cached_before == ""
    assert "src/same.py" not in index_before

    again = wp.apply_withheld_patch(repo, RECORD)
    assert again["status"] == wp.ALREADY_APPLIED
    assert _state(repo) == want


def test_write_is_none_when_nothing_withheld(repo):
    assert wp.write_withheld_patch(repo, RECORD, []) is None
    assert wp.write_withheld_patch(repo, RECORD, ["src/same.py", "src/nope.py"]) is None
    assert not (repo / RECORD / wp.WITHHELD_PATCH_FILE).exists()


def test_apply_absent(repo):
    assert wp.apply_withheld_patch(repo, RECORD)["status"] == wp.ABSENT


def test_conflict_is_typed_and_tree_unchanged(repo):
    (repo / "src" / "mod.py").write_text("a\nB\nc\n", encoding="utf-8")
    (repo / "src" / "new.py").write_text("n\n", encoding="utf-8")
    wp.write_withheld_patch(repo, RECORD, ["src/mod.py", "src/new.py"])
    _reset(repo)
    (repo / "src" / "mod.py").write_text("a\nOTHER\nc\n", encoding="utf-8")
    before = {p: (repo / p).read_bytes() for p in ("src/mod.py",)}
    res = wp.apply_withheld_patch(repo, RECORD)
    assert res["status"] == wp.CONFLICT and res["reason"]
    assert {p: (repo / p).read_bytes() for p in before} == before
    assert not (repo / "src" / "new.py").exists()


def test_path_outside_repo_refused(repo):
    with pytest.raises(ValueError):
        wp.write_withheld_patch(repo, RECORD, ["../x.py"])
