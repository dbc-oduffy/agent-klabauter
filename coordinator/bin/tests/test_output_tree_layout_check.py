"""Checker-level tests: a clean tree yields no violations, a stray fails, an unverifiable root raises."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "lib"))
import output_tree_layout as otl  # noqa: E402


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, text=True, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.strip()


@pytest.fixture()
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    r = tmp_path.resolve() / "w"
    (r / "docs" / "plans" / "2026-01").mkdir(parents=True)
    (r / "docs" / "plans" / "2026-01" / "2026-01-02-a.md").write_text("a", encoding="utf-8")
    (r / "docs" / "plans" / "2025-12-31-legacy.md").write_text("l", encoding="utf-8")
    _git(r, "init", "-q")
    _git(r, "add", "-A")
    _git(r, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base")
    monkeypatch.setattr(otl, "PLAN_LEAF_BASE", _git(r, "rev-parse", "HEAD"))
    return r


def test_sharded_and_pinned_tree_is_clean(root: Path) -> None:
    assert otl.layout_violations(root) == []


def test_exempt_root_names_are_not_violations(root: Path) -> None:
    (root / "docs" / "plans" / "REDIRECTS.md").write_text("r", encoding="utf-8")
    (root / "docs" / "plans" / "README.md").write_text("r", encoding="utf-8")
    assert otl.layout_violations(root) == []


def test_undated_root_file_is_a_violation(root: Path) -> None:
    (root / "docs" / "plans" / "notes.md").write_text("n", encoding="utf-8")
    assert otl.layout_violations(root) == ["docs/plans/notes.md"]


def test_unverifiable_pin_fails_enforcement(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(otl, "PLAN_LEAF_BASE", "f" * 40)
    with pytest.raises(otl.LayoutCheckError, match="do not advance the pin"):
        otl.layout_violations(root)
