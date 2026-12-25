"""A splice that lands one path must not make a same-second, same-size edit of another path read clean to git."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from coordinator_core.git import index_write
from coordinator_core.ops.dispatch_emit import run_landing
from coordinator_core.testing import git_setup

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

SECOND = 1_700_000_000
MS = 1_000_000


def _git(repo: Path, *args: str) -> str:
    return git_setup.real_git(
        ["git", *args], reason="git's own reading of the written index is under test",
        cwd=str(repo), check=True, capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout


def _put(repo: Path, rel: str, text: str, ms: int) -> None:
    (repo / rel).write_bytes(text.encode("utf-8"))
    os.utime(repo / rel, ns=(SECOND * 10**9 + ms * MS,) * 2)


@pytest.fixture
def repo(tmp_path):
    """`peer.py` is indexed at .200 of a second; the index file carries .300 of the same second."""
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "core.autocrlf", "false")
    _git(root, "config", "core.checkStat", "minimal")
    _git(root, "config", "core.trustctime", "false")
    _put(root, "mine.py", "one\n", 100)
    _put(root, "peer.py", "a = 0\n", 200)
    _put(root, "still.py", "s = 0\n", 200)
    _git(root, "add", ".")
    os.utime(root / ".git" / "index", ns=(SECOND * 10**9 + 300 * MS,) * 2)
    return root


def _splice(repo: Path, writer: str) -> None:
    (repo / "mine.py").write_bytes(b"two!\n")
    sha = _git(repo, "hash-object", "-w", "mine.py").strip()
    if writer == "splice_index":
        index_write.splice_index(repo, {"mine.py": (0o100644, sha)})
        return
    entry = index_write._build_entry(b"mine.py", 0o100644, sha, os.stat(repo / "mine.py"))
    index = repo / ".git" / "index"
    data = run_landing._spliced_index(index, {b"mine.py": entry}, repo)
    assert data is not None
    index.write_bytes(data)


def _changed(repo: Path) -> list:
    return _git(repo, "diff-files", "--name-only").split()


@pytest.mark.parametrize("writer", ["splice_index", "landing"])
def test_a_same_second_same_size_edit_stays_visible_after_another_path_is_spliced(repo, writer):
    _put(repo, "peer.py", "a = 1\n", 400)
    assert _changed(repo) == ["peer.py"]  # git's own rule sees it before the splice

    _splice(repo, writer)

    assert _changed(repo) == ["peer.py"]


@pytest.mark.parametrize("writer", ["splice_index", "landing"])
def test_an_untouched_same_second_entry_keeps_its_recorded_size(repo, writer):
    before = _git(repo, "ls-files", "--debug", "still.py")
    _splice(repo, writer)
    assert _git(repo, "ls-files", "--debug", "still.py") == before
    assert _changed(repo) == []


def test_an_entry_older_than_the_index_second_is_left_as_it_is(repo):
    os.utime(repo / ".git" / "index", ns=((SECOND + 5) * 10**9,) * 2)
    index = repo / ".git" / "index"
    raw = index.read_bytes()
    starts, _end = index_write._walk_entries(raw, 3)
    _put(repo, "peer.py", "a = 1\n", 400)
    assert index_write.reopen_racy_entries(raw, starts, repo, index.stat().st_mtime_ns) is raw
