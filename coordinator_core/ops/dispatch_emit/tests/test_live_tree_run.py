"""run_live judges a command in the live tree: green, red, or peer_reach naming the holders of the peer-dirty
paths its failures reached; the worktree and index are never written."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import co_tenant_owner, live_tree_run as ltr
from coordinator_core.testing import git_setup
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

TEST = "tests/test_mod.py"
MOD = "pkg/mod.py"
OTHER = "pkg/other.py"
OWN = "pkg/own.py"
ENV = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
PYTEST = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--no-header", "-rfE", TEST]


def _git(root: Path, *args: str) -> str:
    out = git_setup.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True, capture_output=True, text=True, **no_console_creationflags(),
    )
    return out.stdout.strip()


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _write(root, ".gitignore", "__pycache__/\n.pytest_cache/\n")
    _write(root, "pkg/__init__.py", "")
    _write(root, MOD, "VALUE = 1\n")
    _write(root, OTHER, "OTHER = 2\n")
    _write(root, OWN, "OWN = 3\n")
    _write(root, TEST, "from pkg import mod\n\n\ndef test_mod():\n    assert mod.VALUE == 1\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "init")
    monkeypatch.setenv("COORDINATOR_LOCK_ROOT", str(tmp_path / "locks"))
    return root


def _run(root: Path, own=(), argv=None, **kw):
    return ltr.run_live(root, argv or PYTEST, own, timeout=120, env=ENV, **kw)


def _tree_bytes(root: Path) -> dict:
    out = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if path.is_file() and not rel.startswith(".git/") or rel == ".git/index":
            out[rel] = path.read_bytes()
    return out


def test_green_when_the_code_works_as_it_is(repo: Path) -> None:
    ran = _run(repo)
    assert ran.verdict == ltr.GREEN
    assert ran.failing == () and dict(ran.peer_reach) == {}


def test_green_even_with_a_tracked_peer_edit_the_tests_read(repo: Path) -> None:
    _write(repo, MOD, "VALUE = 1\nEXTRA = 9\n")
    ran = _run(repo)
    assert ran.verdict == ltr.GREEN
    assert dict(ran.peer_reach) == {}


def test_red_with_no_peer_dirt(repo: Path) -> None:
    _write(repo, TEST, "def test_mod():\n    assert False\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "red")
    ran = _run(repo)
    assert ran.verdict == ltr.RED
    assert ran.failing == (f"{TEST}::test_mod",)
    assert dict(ran.peer_reach) == {}


def test_red_with_peer_dirt_outside_the_failing_reach(repo: Path) -> None:
    _write(repo, TEST, "def test_mod():\n    assert False\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "red")
    _write(repo, OTHER, "OTHER = 99\n")
    _write(repo, "docs/new.txt", "x\n")
    assert _run(repo).verdict == ltr.RED


def test_red_reaching_a_tracked_peer_dirty_path_is_peer_reach(repo: Path) -> None:
    _write(repo, MOD, "VALUE = 2\n")
    ran = _run(repo)
    assert ran.verdict == ltr.PEER_REACH
    assert set(ran.peer_reach) == {MOD}
    assert ran.failing == (f"{TEST}::test_mod",)


def test_red_reaching_an_untracked_peer_path_is_peer_reach(repo: Path) -> None:
    _write(repo, TEST, "from pkg import fresh\n\n\ndef test_mod():\n    assert fresh.X == 1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "needs fresh")
    _write(repo, "pkg/fresh.py", "X = 2\n")
    ran = _run(repo)
    assert ran.verdict == ltr.PEER_REACH
    assert set(ran.peer_reach) == {"pkg/fresh.py"}


def test_an_own_dirty_path_the_tests_reach_is_not_peer_reach(repo: Path) -> None:
    _write(repo, MOD, "VALUE = 2\n")
    ran = _run(repo, own=[MOD])
    assert ran.verdict == ltr.RED
    assert dict(ran.peer_reach) == {}


def test_a_dirty_own_directory_covers_the_paths_under_it(repo: Path) -> None:
    _write(repo, MOD, "VALUE = 2\n")
    assert _run(repo, own=["pkg/"]).verdict == ltr.RED


def test_a_reached_path_edited_between_the_two_status_reads_is_peer_reach(repo: Path) -> None:
    script = (
        "import pathlib, sys\n"
        f"pathlib.Path({MOD!r}).write_text('VALUE = 7\\n')\n"
        f"print('FAILED {TEST}::test_mod - AssertionError')\n"
        "sys.exit(1)\n"
    )
    ran = _run(repo, argv=[sys.executable, "-c", script])
    assert ran.verdict == ltr.PEER_REACH
    assert set(ran.peer_reach) == {MOD}


def test_a_dirty_reached_path_rewritten_during_the_run_stays_in_peer_reach(repo: Path) -> None:
    _write(repo, MOD, "VALUE = 5\n")
    script = (
        "import pathlib, sys\n"
        f"pathlib.Path({MOD!r}).write_text('VALUE = 6\\n')\n"
        f"print('FAILED {TEST}::test_mod - AssertionError')\n"
        "sys.exit(1)\n"
    )
    ran = _run(repo, argv=[sys.executable, "-c", script])
    assert ran.verdict == ltr.PEER_REACH


def test_an_unattributed_holder_is_named_as_such(repo: Path) -> None:
    _write(repo, MOD, "VALUE = 2\n")
    ran = _run(repo)
    assert ran.peer_reach[MOD] == ()
    assert ran.holders == (ltr.UNATTRIBUTED,)
    lines = ran.detail().splitlines()
    assert lines[0] == f"unattributed: {MOD}"
    assert lines[-1] == f"pause unattributed and commit, or wait until they end; then re-run {ltr._render(PYTEST)}"


def test_an_attributed_holder_gets_a_line_and_a_place_in_the_remedy(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write(repo, MOD, "VALUE = 2\n")
    seen = {}

    def holders(root, path, *, exclude_run_id):
        seen["exclude"] = exclude_run_id
        return ("run-b", "run-a")

    monkeypatch.setattr(co_tenant_owner, "peer_hunk_runs", holders)
    ran = _run(repo, run_id="run-me")
    assert seen["exclude"] == "run-me"
    assert ran.peer_reach[MOD] == ("run-b", "run-a")
    lines = ran.detail().splitlines()
    assert lines[:2] == [f"run-a: {MOD}", f"run-b: {MOD}"]
    assert lines[-1].startswith("pause run-a, run-b and commit, or wait until they end; then re-run ")


def test_worktree_and_index_bytes_are_equal_before_and_after(repo: Path) -> None:
    _write(repo, MOD, "VALUE = 2\n")
    _write(repo, "pkg/loose.py", "Z = 1\n")
    before = _tree_bytes(repo)
    ran = _run(repo)
    assert ran.verdict == ltr.PEER_REACH
    assert _tree_bytes(repo) == before


def test_a_timeout_closes_the_tree_and_raises(repo: Path) -> None:
    with pytest.raises(subprocess.TimeoutExpired):
        ltr.run_live(repo, [sys.executable, "-c", "import time; time.sleep(30)"], (), timeout=0.5, env=ENV)


def test_an_unreadable_status_is_a_typed_error(tmp_path: Path) -> None:
    with pytest.raises(ltr.LiveTreeError):
        ltr.run_live(tmp_path / "missing", [sys.executable, "-c", "pass"], (), timeout=10, env=ENV)


def test_a_path_with_backslashes_in_own_is_normalised(repo: Path) -> None:
    _write(repo, MOD, "VALUE = 2\n")
    assert _run(repo, own=["pkg\\mod.py"]).verdict == ltr.RED
