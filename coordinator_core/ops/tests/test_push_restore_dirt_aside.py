"""push.restore_dirt_aside: lists dirt-aside records and restores one into the worktree."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops import push_restore_dirt_aside as op
from coordinator_core.testing import git_setup
from coordinator_core.ops.ceremony import dirt_aside


def _git(cwd: Path, *args: str) -> str:
    done = git_setup.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=str(cwd), check=True, capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return done.stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    work = tmp_path / "work"
    work.mkdir()
    _git(work, "init", "-q", "-b", "main")
    (work / "plan.md").write_text("one\ntwo\nthree\n", encoding="utf-8")
    _git(work, "add", "plan.md")
    _git(work, "commit", "-q", "-m", "base")
    return work


def _set_aside(repo: Path) -> str:
    old = _git(repo, "rev-parse", "HEAD")
    (repo / "plan.md").write_text("one\ntwo EDITED\nthree\n", encoding="utf-8")
    record_id = dirt_aside.set_aside(repo, ["plan.md"], old, {"plan.md": ["dead-sid"]})
    assert (repo / "plan.md").read_text(encoding="utf-8") == "one\ntwo\nthree\n"
    return record_id


def test_list_returns_records_without_diff(repo: Path) -> None:
    record_id = _set_aside(repo)
    out = op.push_restore_dirt_aside({"list": True}, repo)
    assert [r["record_id"] for r in out["records"]] == [record_id]
    assert "diff" not in out["records"][0]


def test_list_empty_without_records(repo: Path) -> None:
    assert op.push_restore_dirt_aside({"list": True}, repo) == {"records": []}


def test_record_restores_edit_as_unstaged_dirt(repo: Path) -> None:
    record_id = _set_aside(repo)
    out = op.push_restore_dirt_aside({"record": record_id}, repo)
    assert out == {"restored": ["plan.md"], "conflicted": []}
    assert (repo / "plan.md").read_text(encoding="utf-8") == "one\ntwo EDITED\nthree\n"
    assert _git(repo, "diff", "--cached", "--name-only") == ""


def test_unknown_record_is_refused_not_raised(repo: Path) -> None:
    out = op.push_restore_dirt_aside({"record": "no-such-id"}, repo)
    assert out["exit_code"] == 1 and "no-such-id" in out["error"]


def test_no_args_is_refused(repo: Path) -> None:
    assert op.push_restore_dirt_aside({}, repo)["exit_code"] == 1


def test_handler_without_repo_root_refuses() -> None:
    assert asyncio.run(op._handler({"list": True}, None))["exit_code"] == 1


def test_handler_derives_worktree_from_common_dir(repo: Path) -> None:
    record_id = _set_aside(repo)
    out = asyncio.run(op._handler({"list": True}, repo / ".git"))
    assert [r["record_id"] for r in out["records"]] == [record_id]


def test_scope_and_registry_entries() -> None:
    from coordinator_core.op_scopes import _OP_KEY_SCOPE
    from coordinator_core.ops._registry_map import OP_MODULE_MAP

    assert _OP_KEY_SCOPE["push.restore_dirt_aside"] == "common_dir"
    assert OP_MODULE_MAP["push.restore_dirt_aside"] == op.__name__
