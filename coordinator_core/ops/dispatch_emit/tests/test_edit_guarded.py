"""Tests for the edit-guarded predicate: ordinary edits are never guarded, doctrine is."""

from __future__ import annotations

from pathlib import Path

from coordinator_core.ops.dispatch_emit import edit_guarded
from coordinator_core.ops.dispatch_emit.edit_guarded import is_edit_guarded


def test_ordinary_code_path_is_not_guarded(tmp_path: Path) -> None:
    assert is_edit_guarded("scripts/lib/producer_box.py", tmp_path) is None
    assert is_edit_guarded(str(tmp_path / "docs" / "notes.md")) is None


def test_doctrine_basenames_are_guarded(tmp_path: Path) -> None:
    assert is_edit_guarded("CLAUDE.md", tmp_path) == "doctrine"
    assert is_edit_guarded("sub/dir/AGENTS.md", tmp_path) == "doctrine"


def test_surface_label_wins_over_basename(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(edit_guarded._gem_doctrine_carve_out, "doctrine_surface", lambda p: "rules")
    assert is_edit_guarded("x/CLAUDE.md", tmp_path) == "rules"
    assert is_edit_guarded("x/plain.py", tmp_path) == "rules"


def test_empty_and_non_string_are_not_guarded() -> None:
    assert is_edit_guarded("") is None
    assert is_edit_guarded(None) is None  # type: ignore[arg-type]
