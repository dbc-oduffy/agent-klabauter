"""
coordinator_core.cartography.tests.test_tree

Unit tests for the helpers in coordinator_core.cartography.tree.

Coverage:
  (a) _lang_for  — known + unknown extension mapping
  (b) _loc_for   — newline count (with/without trailing newline), binary file -> None
  (c) list_tracked_files — tmp_path git fixture, tracked files only (untracked excluded)

Spec backlink: pln-agent-klabauter-cartography-substrate-a-26eb2e § C2
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from coordinator_core.testing import git_setup
from coordinator_core.cartography.tree import (
    _lang_for,
    _loc_for,
    list_tracked_files,
)
from coordinator_core.win_portability import no_console_creationflags

# Spawns a real external process; runs at cadence gates, not per-commit.
# Spawn ratchet: coordinator_core/tests/test_no_new_spawning_tests.py
pytestmark = [
    pytest.mark.spawns_process,
    pytest.mark.cadence,
]


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def git_repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()

    def _git(*args: str) -> None:
        git_setup.run(
            ["git", *args],
            cwd=str(root),
            capture_output=True,
            check=True,
        **no_console_creationflags())

    _git("init", "-b", "main")
    _git("config", "user.email", "cartography-test@agent-klabauter.test")
    _git("config", "user.name", "Cartography Test")
    _git("config", "commit.gpgsign", "false")

    (root / "a.py").write_text("line1\nline2\nline3\n", encoding="utf-8")
    (root / "b.md").write_text("# heading\nno trailing newline", encoding="utf-8")
    (root / "sub").mkdir()
    (root / "sub" / "c.js").write_text("console.log(1);\n", encoding="utf-8")
    (root / "unknown_ext.xyz").write_text("mystery\n", encoding="utf-8")

    _git("add", "-A")
    _git("commit", "-m", "seed")

    # Untracked file — must NOT appear in list_tracked_files.
    (root / "untracked.py").write_text("ghost\n", encoding="utf-8")

    return root


# ---------------------------------------------------------------------------
# _lang_for
# ---------------------------------------------------------------------------


def test_lang_for_known_extension():
    assert _lang_for(Path("foo.py")) == "python"
    assert _lang_for(Path("foo.md")) == "markdown"
    assert _lang_for(Path("foo.JS")) == "javascript"


def test_lang_for_unknown_extension():
    assert _lang_for(Path("foo.xyz")) == "unknown"
    assert _lang_for(Path("foo")) == "unknown"


# ---------------------------------------------------------------------------
# _loc_for
# ---------------------------------------------------------------------------


def test_loc_for_trailing_newline(tmp_path):
    f = tmp_path / "f.txt"
    f.write_text("line1\nline2\nline3\n", encoding="utf-8")
    assert _loc_for(f) == 3


def test_loc_for_no_trailing_newline(tmp_path):
    f = tmp_path / "f.txt"
    f.write_text("line1\nline2", encoding="utf-8")
    assert _loc_for(f) == 2


def test_loc_for_empty_file(tmp_path):
    f = tmp_path / "f.txt"
    f.write_text("", encoding="utf-8")
    assert _loc_for(f) == 0


def test_loc_for_binary_file_returns_none(tmp_path):
    f = tmp_path / "f.bin"
    f.write_bytes(b"\xff\xfe\x00\x01binary\x80\x81")
    assert _loc_for(f) is None


def test_loc_for_missing_file_returns_none(tmp_path):
    assert _loc_for(tmp_path / "does-not-exist.txt") is None


# ---------------------------------------------------------------------------
# list_tracked_files
# ---------------------------------------------------------------------------


def test_list_tracked_files_excludes_untracked(git_repo):
    tracked = list_tracked_files(git_repo)
    assert "a.py" in tracked
    assert "b.md" in tracked
    assert "sub/c.js" in tracked
    assert "unknown_ext.xyz" in tracked
    assert "untracked.py" not in tracked


def test_list_tracked_files_raises_outside_git_worktree(tmp_path):
    not_a_repo = tmp_path / "plain"
    not_a_repo.mkdir()
    with pytest.raises(RuntimeError):
        list_tracked_files(not_a_repo)


def test_list_tracked_files_scope_narrows_enumeration(git_repo):
    scoped = list_tracked_files(git_repo, scope=["sub"])
    assert scoped == ["sub/c.js"]
