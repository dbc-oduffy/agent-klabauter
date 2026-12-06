"""dispatch.ask_gate refuses a writes entry that resolves nowhere in the target repo, naming it."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import ask_gate
from coordinator_core.ops.dispatch_emit.tests.test_ask_run_product_commit import (  # noqa: F401
    SIZING,
    _write,
    repo,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

REFUSAL = "do not resolve in the target repo"


def _gate(root, **params) -> dict:
    return ask_gate._handler({"sizing_path": SIZING, **params}, repo_root=root)


def test_a_bare_subproject_relative_write_is_refused_naming_it(repo):
    _write(repo, "tools/likeness/tests/keep.py", "x = 1\n")
    out = _gate(repo, writes=["tests/test_expression_compare_export.py"])

    assert REFUSAL in str(out), out
    assert "tests/test_expression_compare_export.py" in str(out), out


def test_a_declared_write_is_checked_like_a_write(repo):
    out = _gate(repo, writes=[], declared_writes=["tests/nowhere.py"])

    assert REFUSAL in str(out), out
    assert "tests/nowhere.py" in str(out), out


def test_existing_and_new_under_existing_dir_paths_are_not_refused_for_resolution(repo):
    _write(repo, "pkg/mod.py", "x = 1\n")
    out = _gate(repo, writes=["pkg/mod.py", "pkg/new_file.py", "top_level_new.py", "pkg/*.py"])

    assert REFUSAL not in str(out), out


def test_unresolved_writes_is_a_stat_check_over_relative_entries(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "mod.py").write_text("x = 1\n", encoding="utf-8")

    assert ask_gate.unresolved_writes(
        tmp_path, ["pkg/mod.py", "pkg\\new.py", "pkg/", "tests/a.py", "/abs/elsewhere.py", "C" + ":/x.py", "pkg/*.py", ""]
    ) == ["tests/a.py"]


def test_a_write_resolving_only_in_the_checkout_is_not_refused_when_main_root_differs(repo, tmp_path, monkeypatch):
    main = tmp_path / "main_root"
    main.mkdir()
    _write(repo, "sub/mod.py", "x = 1\n")
    monkeypatch.setattr(ask_gate, "main_worktree_root", lambda _p: main)

    out = _gate(repo, writes=["sub/new.py"])

    assert REFUSAL not in str(out), out


def test_a_write_resolving_in_neither_main_root_nor_checkout_is_refused(repo, tmp_path, monkeypatch):
    main = tmp_path / "main_root"
    main.mkdir()
    monkeypatch.setattr(ask_gate, "main_worktree_root", lambda _p: main)

    out = _gate(repo, writes=["nowhere/new.py"])

    assert REFUSAL in str(out), out
    assert "nowhere/new.py" in str(out), out


def test_new_descendants_under_an_existing_in_repo_dir_resolve_without_creating_anything(tmp_path):
    (tmp_path / "coordinator" / "skills").mkdir(parents=True)

    assert ask_gate.unresolved_writes(
        tmp_path, ["coordinator/skills/new/SKILL.md", "coordinator/skills/new/references/report.md"]
    ) == []
    assert not (tmp_path / "coordinator" / "skills" / "new").exists()


def test_a_bare_root_level_new_dir_write_stays_unresolved(tmp_path):
    assert ask_gate.unresolved_writes(tmp_path, ["tests/a.py/b.py", "tests/sub/a.py"]) == ["tests/a.py/b.py", "tests/sub/a.py"]


def test_dotdot_and_symlink_escapes_stay_unresolved(tmp_path):
    root = tmp_path / "root"
    outside = tmp_path / "outside"
    (root / "pkg").mkdir(parents=True)
    outside.mkdir()
    (root / "link").symlink_to(outside, target_is_directory=True)

    assert ask_gate.unresolved_writes(root, ["pkg/../../outside/x/a.py", "link/x/a.py"]) == [
        "pkg/../../outside/x/a.py",
        "link/x/a.py",
    ]
