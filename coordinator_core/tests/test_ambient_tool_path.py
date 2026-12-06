from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

import pytest

from coordinator_core import ambient_tool_path as atp


def test_standard_dirs_posix_shapes_use_forward_slashes() -> None:
    dirs = atp.standard_tool_dirs("darwin", {"HOME": "/h"})
    assert "/opt/homebrew/bin" in dirs and "/h/.local/bin" in dirs
    assert "/snap/bin" in atp.standard_tool_dirs("linux", {})


def test_standard_dirs_windows_shapes_use_backslashes_and_env_roots() -> None:
    env = {
        "ProgramFiles": r"C:\Program Files",
        "LOCALAPPDATA": r"C:\Users\u\AppData\Local",
        "USERPROFILE": r"C:\Users\u",
    }
    dirs = atp.standard_tool_dirs("win32", env)
    assert r"C:\Program Files\GitHub CLI" in dirs
    assert r"C:\Program Files\Git\cmd" in dirs
    assert r"C:\Users\u\AppData\Local\Programs\GitHub CLI" in dirs
    assert r"C:\Users\u\scoop\shims" in dirs
    assert atp.standard_tool_dirs("win32", {}) == []


def test_augmented_path_appends_only_existing_dirs_after_process_entries(tmp_path: Path) -> None:
    present = tmp_path / "present"
    present.mkdir()
    process_dir = tmp_path / "process"
    process_dir.mkdir()
    env = {"PATH": str(process_dir)}

    out = atp.augmented_path(env, candidates=[str(present), str(tmp_path / "absent")])

    assert out.split(os.pathsep) == [str(process_dir), str(present)]


def test_augmented_path_keeps_process_entry_order_and_skips_duplicates(tmp_path: Path) -> None:
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    env = {"PATH": os.pathsep.join([str(b), str(a)])}

    out = atp.augmented_path(env, candidates=[str(a), str(b)])

    assert out.split(os.pathsep) == [str(b), str(a)]


def test_augmented_path_with_no_path_variable_yields_existing_candidates(tmp_path: Path) -> None:
    assert atp.augmented_path({}, candidates=[str(tmp_path)]) == str(tmp_path)


def test_child_env_matches_path_key_case_insensitively(tmp_path: Path) -> None:
    env = {"Path": "x"}

    out = atp.child_env(env, candidates=[str(tmp_path)])

    assert "PATH" not in out
    assert out["Path"].split(os.pathsep) == ["x", str(tmp_path)]


def test_child_env_remote_adds_non_interactive_credentials_and_local_does_not(tmp_path: Path) -> None:
    assert atp.child_env({"PATH": ""}, remote=True, candidates=[])["GIT_TERMINAL_PROMPT"] == "0"
    assert "GIT_TERMINAL_PROMPT" not in atp.child_env({"PATH": ""}, candidates=[])


def test_child_env_does_not_mutate_its_input(tmp_path: Path) -> None:
    env = {"PATH": "x"}
    atp.child_env(env, remote=True, candidates=[str(tmp_path)])
    assert env == {"PATH": "x"}


@pytest.mark.skipif(sys.platform == "win32", reason="posix executable bit")
def test_resolve_argv_finds_program_only_in_the_augmented_path(tmp_path: Path) -> None:
    tool = tmp_path / "gh"
    tool.write_text("#!/bin/sh\n", encoding="utf-8")
    tool.chmod(tool.stat().st_mode | stat.S_IXUSR)
    narrow = {"PATH": "/nonexistent-dir"}

    assert atp.resolve_argv(["gh", "pr"], narrow) == ["gh", "pr"]
    wide = atp.child_env(narrow, candidates=[str(tmp_path)])
    assert atp.resolve_argv(["gh", "pr"], wide) == [str(tool), "pr"]
