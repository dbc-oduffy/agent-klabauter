"""`coordinator-safe-commit` concludes an in-progress merge: default arguments, MERGE_HEAD present, a
two-parent commit lands over the session's declared resolution and the main side's own files ride along."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.win_portability import no_console_creationflags
from coordinator_core.testing import git_setup

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_SCRIPT = Path(__file__).resolve().parent.parent / "coordinator-safe-commit.py"


def _git(repo: Path, *args: str, check: bool = True) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(repo), capture_output=True, text=True, check=check,
        **no_console_creationflags(),
    ).stdout.strip()


def _w(repo: Path, name: str, text: str) -> None:
    (repo / name).write_text(text, encoding="utf-8", newline="\n")


def _safe_commit(repo: Path, *paths: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(_SCRIPT), "merge other", "--", *paths],
        cwd=str(repo), capture_output=True, text=True, timeout=180,
        **no_console_creationflags(),
    )


@pytest.fixture
def merging(tmp_path):
    r = tmp_path / "r"
    r.mkdir()
    _git(r, "init", "-q", "-b", "base")
    _git(r, "config", "user.email", "t@local")
    _git(r, "config", "user.name", "t")
    _git(r, "config", "core.autocrlf", "false")
    for n in ("shared.txt", "main_a.txt", "main_b.txt", "kept.txt"):
        _w(r, n, "base\n")
    _git(r, "add", ".")
    _git(r, "commit", "-q", "-m", "seed")
    _git(r, "checkout", "-q", "-b", "other")
    _w(r, "shared.txt", "other\n")
    _w(r, "main_a.txt", "other a\n")
    _w(r, "main_b.txt", "other b\n")
    _git(r, "commit", "-qam", "other side")
    _git(r, "checkout", "-q", "base")
    _w(r, "shared.txt", "mine\n")
    _w(r, "kept.txt", "mine kept\n")
    _git(r, "commit", "-qam", "my side")
    _git(r, "merge", "other", check=False)
    assert (r / ".git" / "MERGE_HEAD").exists()
    return r


def _parents(repo: Path) -> list:
    return _git(repo, "rev-list", "--parents", "-n1", "HEAD").split()[1:]


def test_default_invocation_concludes_the_merge_with_two_parents(merging):
    old_head = _git(merging, "rev-parse", "HEAD")
    merge_head = _git(merging, "rev-parse", "MERGE_HEAD")
    _w(merging, "shared.txt", "resolved\n")

    done = _safe_commit(merging, "shared.txt")

    assert done.returncode == 0, done.stderr
    assert _parents(merging) == [old_head, merge_head]
    assert not (merging / ".git" / "MERGE_HEAD").exists()
    assert _git(merging, "show", "HEAD:shared.txt") == "resolved"
    assert _git(merging, "show", "HEAD:main_a.txt") == "other a"
    assert _git(merging, "show", "HEAD:main_b.txt") == "other b"
    assert _git(merging, "status", "--porcelain", "--untracked-files=no") == ""


def test_conflict_markers_left_refuse_and_keep_the_merge_open(merging):
    before = _git(merging, "rev-parse", "HEAD")

    done = _safe_commit(merging, "shared.txt")

    assert done.returncode != 0
    assert _git(merging, "rev-parse", "HEAD") == before
    assert (merging / ".git" / "MERGE_HEAD").exists()


def test_ordinary_commit_without_merge_head_stays_single_parent(tmp_path):
    r = tmp_path / "plain"
    r.mkdir()
    _git(r, "init", "-q", "-b", "base")
    _git(r, "config", "user.email", "t@local")
    _git(r, "config", "user.name", "t")
    _w(r, "a.txt", "a\n")
    _git(r, "add", ".")
    _git(r, "commit", "-q", "-m", "seed")
    _w(r, "a.txt", "b\n")

    done = _safe_commit(r, "a.txt")

    assert done.returncode == 0, done.stderr
    assert len(_parents(r)) == 1
