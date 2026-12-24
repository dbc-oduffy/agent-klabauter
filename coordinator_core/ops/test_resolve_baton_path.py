from __future__ import annotations

import subprocess

import pytest

from coordinator_core.ops.resolve_baton_path import _resolve_baton_path_and_repo
from coordinator_core.testing import git_setup
from coordinator_core.win_portability import (
    no_console_creationflags,
    no_console_passthrough_kwargs,
)
from pathlib import Path

pytestmark = [
    pytest.mark.spawns_process,
    pytest.mark.cadence,
]


def _init_repo(path):
    path.mkdir(parents=True, exist_ok=True)
    git_setup.run(["git", "init", "-q"], cwd=str(path), check=True, **no_console_passthrough_kwargs())
    git_setup.run(
        ["git", "config", "user.email", "t@t"], cwd=str(path), check=True,
        **no_console_passthrough_kwargs(),
    )
    git_setup.run(
        ["git", "config", "user.name", "t"], cwd=str(path), check=True,
        **no_console_passthrough_kwargs(),
    )
    return path


@pytest.fixture
def repo(tmp_path: Path):
    return _init_repo(tmp_path / "repo")


def _rev_parse_toplevel(cwd):
    return subprocess.run(
        ["git", "-C", str(cwd), "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        check=True,
        **no_console_creationflags(),
    ).stdout.rstrip("\n")


def test_baton_in_repo_subdir(repo) -> None:
    baton_dir = repo / "state" / "handoffs"
    baton_dir.mkdir(parents=True)
    baton = baton_dir / "2026-07-22_baton.md"
    baton.write_text("baton\n", encoding="utf-8")

    result = _resolve_baton_path_and_repo({"baton_path": str(baton)})

    assert "error" not in result
    assert result["abs_path"] == str(baton.resolve())
    assert result["repo_root"] == _rev_parse_toplevel(baton_dir)
    assert result["git_relative_path"] == "state/handoffs/2026-07-22_baton.md"


def test_sharded_baton_cited_by_its_flat_path_resolves_to_the_shard(repo) -> None:
    shard = repo / "state" / "handoffs" / "2026-07"
    shard.mkdir(parents=True)
    baton = shard / "2026-07-22_baton.md"
    baton.write_text("baton\n", encoding="utf-8")

    result = _resolve_baton_path_and_repo({"baton_path": str(repo / "state" / "handoffs" / "2026-07-22_baton.md")})

    assert "error" not in result
    assert result["abs_path"] == str(baton.resolve())
    assert result["git_relative_path"] == "state/handoffs/2026-07/2026-07-22_baton.md"


def test_sharded_baton_cited_by_shard_path_is_unchanged(repo) -> None:
    shard = repo / "state" / "handoffs" / "2026-07"
    shard.mkdir(parents=True)
    baton = shard / "2026-07-22_baton.md"
    baton.write_text("baton\n", encoding="utf-8")

    result = _resolve_baton_path_and_repo({"baton_path": str(baton)})

    assert result["git_relative_path"] == "state/handoffs/2026-07/2026-07-22_baton.md"


def test_missing_baton_in_both_places_keeps_the_cited_flat_path(repo) -> None:
    (repo / "state" / "handoffs").mkdir(parents=True)
    ghost = repo / "state" / "handoffs" / "2026-07-22_ghost.md"

    result = _resolve_baton_path_and_repo({"baton_path": str(ghost)})

    assert result["git_relative_path"] == "state/handoffs/2026-07-22_ghost.md"


def test_baton_at_repo_root_empty_prefix(repo) -> None:
    baton = repo / "baton.md"
    baton.write_text("baton\n", encoding="utf-8")

    result = _resolve_baton_path_and_repo({"baton_path": str(baton)})

    assert "error" not in result
    assert result["git_relative_path"] == "baton.md"


def test_relative_path_forms_resolve(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    baton_dir = repo / "docs"
    baton_dir.mkdir()
    baton = baton_dir / "note.md"
    baton.write_text("x\n", encoding="utf-8")
    monkeypatch.chdir(repo)

    result = _resolve_baton_path_and_repo({"baton_path": "docs/note.md"})

    assert "error" not in result
    assert result["abs_path"] == str(baton.resolve())
    assert result["git_relative_path"] == "docs/note.md"


def test_tilde_expansion_applied(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(repo))
    monkeypatch.setenv("USERPROFILE", str(repo))
    baton = repo / "b.md"
    baton.write_text("x\n", encoding="utf-8")

    result = _resolve_baton_path_and_repo({"baton_path": "~/b.md"})

    assert "error" not in result
    assert result["abs_path"] == str(baton.resolve())


def test_outside_any_repo_structured_error(tmp_path: Path) -> None:
    loose = tmp_path / "not-a-repo" / "baton.md"
    loose.parent.mkdir(parents=True)
    loose.write_text("x\n", encoding="utf-8")

    result = _resolve_baton_path_and_repo({"baton_path": str(loose)})

    assert set(result.keys()) == {"error"}
    assert "not inside any git repository" in result["error"]


def test_missing_parent_dir_structured_error(tmp_path: Path) -> None:
    ghost = tmp_path / "no-such-dir" / "baton.md"

    result = _resolve_baton_path_and_repo({"baton_path": str(ghost)})

    assert set(result.keys()) == {"error"}


def test_missing_param_structured_error() -> None:
    assert "error" in _resolve_baton_path_and_repo({})
    assert "error" in _resolve_baton_path_and_repo({"baton_path": ""})
    assert "error" in _resolve_baton_path_and_repo({"baton_path": 42})


def test_double_invocation_identical_result(repo) -> None:
    baton_dir = repo / "state"
    baton_dir.mkdir()
    baton = baton_dir / "baton.md"
    baton.write_text("baton\n", encoding="utf-8")
    params = {"baton_path": str(baton)}

    first = _resolve_baton_path_and_repo(params)
    second = _resolve_baton_path_and_repo(params)

    assert "error" not in first
    assert first == second


def test_registered_under_op_key() -> None:
    from coordinator_core.ipc import get_op_handler

    assert get_op_handler("baton.resolve_path_and_repo") is _resolve_baton_path_and_repo
