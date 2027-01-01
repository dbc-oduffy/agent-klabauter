"""untrack_restore.restore_between writes back the files an `Untracks:` commit removed from the index on a
box that fast-forwards onto it, and nothing else."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops import untrack_restore
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit.untrack_rows import untrack_trailers
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

KEPT = "state/warp/run x/blob a.json"
UNICODE = "données/été.bin"
GONE = "gone.txt"


def _git(cwd: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "core.quotepath=off", *args], cwd=cwd,
        check=True, capture_output=True, text=True, **no_console_creationflags(),
    ).stdout.strip()


@pytest.fixture
def boxes(tmp_path: Path):
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", str(origin))
    first = tmp_path / "first"
    _git(tmp_path, "clone", "-q", str(origin), str(first))
    for rel in (KEPT, UNICODE, GONE, "sibling.txt"):
        target = first / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(f"bytes of {rel}\n".encode())
    _git(first, "add", "-f", "-A")
    _git(first, "commit", "-q", "-m", "seed")
    _git(first, "push", "-q", "origin", "HEAD")
    second = tmp_path / "second"
    _git(tmp_path, "clone", "-q", str(origin), str(second))
    return first, second


def _untrack_commit(first: Path) -> None:
    _git(first, "rm", "-q", "--cached", "--", KEPT, UNICODE)
    _git(first, "rm", "-q", "--", GONE)
    message = "untrack\n\n" + "\n".join(untrack_trailers([KEPT, UNICODE])) + "\n"
    _git(first, "commit", "-q", "-m", message)
    _git(first, "push", "-q", "origin", "HEAD")


def _pull(second: Path) -> tuple:
    old = _git(second, "rev-parse", "HEAD")
    _git(second, "pull", "-q", "--ff-only")
    return old, _git(second, "rev-parse", "HEAD")


def test_a_fast_forward_deletes_the_files_and_restore_writes_back_only_the_untracked_ones(boxes) -> None:
    first, second = boxes
    _untrack_commit(first)
    old, new = _pull(second)
    assert not (second / KEPT).exists() and not (second / GONE).exists()
    got = untrack_restore.restore_between(second, old, new)
    assert got["restored"] == 2
    assert (second / KEPT).read_bytes() == f"bytes of {KEPT}\n".encode()
    assert (second / UNICODE).read_bytes() == f"bytes of {UNICODE}\n".encode()
    assert not (second / GONE).exists()
    assert _git(second, "ls-files", "--", KEPT, UNICODE) == ""
    assert _git(second, "status", "--porcelain", "--", "sibling.txt") == ""


def test_an_existing_file_is_never_overwritten(boxes) -> None:
    first, second = boxes
    _untrack_commit(first)
    old, new = _pull(second)
    (second / KEPT).parent.mkdir(parents=True, exist_ok=True)
    (second / KEPT).write_bytes(b"local edit\n")
    got = untrack_restore.restore_between(second, old, new)
    assert (second / KEPT).read_bytes() == b"local edit\n"
    assert got["present"] == 1 and got["restored"] == 1


def test_a_commit_without_an_untracks_trailer_restores_nothing(boxes) -> None:
    first, second = boxes
    _git(first, "rm", "-q", "--", GONE)
    _git(first, "commit", "-q", "-m", "delete")
    _git(first, "push", "-q", "origin", "HEAD")
    old, new = _pull(second)
    assert untrack_restore.restore_between(second, old, new) == {"restored": 0, "present": 0, "skipped": 0}
    assert not (second / GONE).exists()


def test_main_never_fails_the_git_operation(boxes, capsys) -> None:
    _first, second = boxes
    assert untrack_restore.main(["--repo", str(second), "--between", "deadbeef", "cafebabe"]) == 0
