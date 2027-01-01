"""Reverify selects Pester ``*.Tests.ps1`` targets and keeps only own-write or HEAD-present selections."""

from __future__ import annotations

import subprocess
from pathlib import Path

from coordinator_core.ops import review_reverify as rr
from coordinator_core.testing import git_setup
from coordinator_core.ops.reverify_scope import existing_at_head, select_for_paths


def _git(root: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=root, capture_output=True, text=True, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.strip()


def _write(root: Path, rel: str, text: str = "x\n") -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def test_a_ps1_source_selects_its_pester_test_and_a_pester_test_is_owned(tmp_path: Path) -> None:
    _write(tmp_path, "scripts/Foo.ps1")
    _write(tmp_path, "scripts/Foo.Tests.ps1")
    _write(tmp_path, "scripts/Bar.ps1")
    from_source = select_for_paths(
        tmp_path, ["scripts/Foo.ps1"], [("scripts/Foo.Tests.ps1", b"Describe 'Foo' {}")]
    )
    assert from_source["owned"] == ["scripts/Foo.Tests.ps1"]
    touched = select_for_paths(tmp_path, ["scripts/Foo.Tests.ps1"], [])
    assert touched["owned"] == ["scripts/Foo.Tests.ps1"]
    other = select_for_paths(
        tmp_path, ["scripts/Bar.ps1"], [("scripts/Foo.Tests.ps1", b"Describe 'Foo' {}")]
    )
    assert "scripts/Foo.Tests.ps1" not in other["owned"]


def test_existing_at_head_names_only_committed_blobs(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q")
    _write(tmp_path, "a/Foo.Tests.ps1")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "base")
    _write(tmp_path, "a/New.Tests.ps1")
    assert existing_at_head(tmp_path, ["a/Foo.Tests.ps1", "a/New.Tests.ps1", "a/Gone.Tests.ps1"]) == {
        "a/Foo.Tests.ps1"
    }
    assert existing_at_head(tmp_path, []) == set()


def test_selection_outside_own_paths_and_head_is_dropped(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q")
    _write(tmp_path, "t/test_head.py")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "base")
    picked = {
        "owned": ["t/test_head.py", "t/test_own_new.py", "t/test_phantom.py"],
        "tripwires": ["t/test_phantom2.py"],
        "notice": "n",
    }
    out = rr._only_existing_targets(tmp_path, picked, ["t/test_own_new.py"])
    assert out["owned"] == ["t/test_head.py", "t/test_own_new.py"]
    assert out["tripwires"] == []
    assert out["notice"] == "n"
