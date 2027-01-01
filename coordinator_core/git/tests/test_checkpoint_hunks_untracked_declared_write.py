"""checkpoint_hunks: a path absent from HEAD that the run wrote is supplied as its whole blob."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from coordinator_core.git import checkpoint_hunks as ch
from coordinator_core.testing import git_setup
from coordinator_core.git import git_objects
from coordinator_core.git.git_dir import resolve_git_common_dir
from coordinator_core.ops.dispatch_emit import peer_hunk_gate, run_credit, run_hunk_claims, run_write_prints
from coordinator_core.ops.dispatch_emit.run_hunk_claims import HunkSplit
from coordinator_core.win_portability import no_console_creationflags
import pytest

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
MSG = "checkpoint(wave 1): 1 row — C1\n\nCheckpoint-Plan: docs/plans/p.md\nCheckpoint-Base: abc1234\n"


def _git(root: Path, *args: str) -> None:
    git_setup.run(["git", *args], cwd=root, check=True, capture_output=True, env={**os.environ, **_ENV}, **no_console_creationflags())


def _repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "core.autocrlf", "false")
    (root / "f.txt").write_bytes(b"line1\n")
    _git(root, "add", "f.txt")
    _git(root, "commit", "-q", "-m", "base")
    (root / "new.txt").write_bytes(b"brand new\n")
    return root


def _blob(root: Path, sha: str) -> bytes:
    got = git_objects.read_object(resolve_git_common_dir(root), sha)
    assert got is not None
    return got[1]


def _prints(monkeypatch: pytest.MonkeyPatch, prints: dict | None) -> None:
    monkeypatch.setattr(peer_hunk_gate, "co_declared_peer_holds", lambda *a, **k: [])
    monkeypatch.setattr(run_credit, "credited_writes", lambda root, run_id: frozenset())
    monkeypatch.setattr(run_write_prints, "read", lambda root, run_id: prints)


def test_new_file_the_run_wrote_is_supplied_whole(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path)
    _prints(monkeypatch, {"new.txt": None})
    blobs, withheld = ch.checkpoint_own_blobs(root, "run1", ["new.txt"], MSG)
    assert withheld == [] and _blob(root, blobs["new.txt"]) == b"brand new\n"


def test_new_file_beside_a_tracked_path_is_still_supplied(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path)
    (root / "f.txt").write_bytes(b"line1\nline2\n")
    _prints(monkeypatch, {"new.txt": None, "f.txt": None})
    monkeypatch.setattr(
        run_hunk_claims, "own_hunks", lambda r, run, path, hunks, holders: HunkSplit(own=list(hunks))
    )
    blobs, withheld = ch.checkpoint_own_blobs(root, "run1", ["f.txt", "new.txt"], MSG)
    assert withheld == [] and "new.txt" in blobs and "f.txt" not in blobs


def test_tracked_path_equal_to_head_the_run_wrote_is_not_supplied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repo(tmp_path)
    _prints(monkeypatch, {"f.txt": None})
    assert ch.checkpoint_own_blobs(root, "run1", ["f.txt"], MSG) == ({}, [])


def test_tracked_path_equal_to_head_without_a_run_print_is_not_supplied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repo(tmp_path)
    _prints(monkeypatch, {"other.txt": None})
    assert ch.checkpoint_own_blobs(root, "run1", ["f.txt"], MSG) == ({}, [])


def test_new_file_without_a_run_print_is_not_supplied(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path)
    _prints(monkeypatch, {"other.txt": None})
    assert ch.checkpoint_own_blobs(root, "run1", ["new.txt"], MSG) == ({}, [])


def test_new_file_with_no_resolved_run_is_not_supplied(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    assert ch.checkpoint_own_blobs(root, None, ["new.txt"], MSG) == ({}, [])


def test_commit_v2_checkpoint_lands_a_new_file_the_run_wrote_and_withholds_one_it_did_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.ops.ceremony import commit_v2
    from coordinator_core.ops.dispatch_emit import halted_hunk_attribution
    from coordinator_core.session import core as session_core

    root = _repo(tmp_path)
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "c4-self")
    monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    session_core.init("c4-self", cwd=str(root))
    monkeypatch.setattr(ch, "checkpoint_run_id", lambda r, message, sid: "run1")
    _prints(monkeypatch, {"new.txt": None})
    monkeypatch.setattr(halted_hunk_attribution, "_baseline", lambda r, run: {"new.txt": None})
    (root / "theirs.txt").write_bytes(b"run B wiring\n")
    base = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True, check=True, **no_console_creationflags()
    ).stdout.strip()
    message = f"checkpoint(wave 1): 1 rows - C1\n\nCheckpoint-Plan: docs/plans/p.md\nCheckpoint-Base: {base}\n"

    result = commit_v2._handler(
        {"paths": ["new.txt", "theirs.txt"], "skip_missing": True, "gone_tracked_as_deleted": True, "message": message},
        repo_root=root / ".git",
    )

    assert result["committed"] is True, result
    assert result["checkpoint_withheld_paths"] == ["theirs.txt"]
    shown = subprocess.run(
        ["git", "show", "--name-only", "--format=", "HEAD"], cwd=root, capture_output=True, text=True, check=True,
        **no_console_creationflags(),
    ).stdout.split()
    assert shown == ["new.txt"]
    assert (root / "theirs.txt").read_bytes() == b"run B wiring\n"
