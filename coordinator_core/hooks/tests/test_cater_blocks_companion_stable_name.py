"""The no-sidecar blocks companion file is named by its content, so identical blocks share one path."""

from __future__ import annotations

from pathlib import Path

from coordinator_core.hooks import cater_subagent_start as mod


def _resolve(repo: Path, content: str):
    return mod._resolve_blocks_companion_path({"session_id": "s1"}, str(repo), "", content)


def test_same_blocks_same_path_different_blocks_different_path(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    first = _resolve(tmp_path, "alpha blocks")
    again = _resolve(tmp_path, "alpha blocks")
    other = _resolve(tmp_path, "beta blocks")
    assert first is not None and again is not None and other is not None
    assert first[1] == again[1]
    assert first[1] != other[1]


def test_pointer_line_is_the_bare_marker() -> None:
    assert mod._compose_blocks_pointer_text("a/b.md") == "blocks_path: a/b.md"
