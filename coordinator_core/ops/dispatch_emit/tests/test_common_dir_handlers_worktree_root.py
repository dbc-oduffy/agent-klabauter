"""common_dir-scoped dispatch handlers resolve the worktree root, not `<repo>/.git`, through ipc dispatch."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core import ipc
from coordinator_core.testing import git_setup
from coordinator_core.lifecycle import git_common_dir, main_worktree_root
from coordinator_core.ops.dispatch_emit import ask_fanout_contract as c
from coordinator_core.ops.dispatch_emit import run_terminality, sibling_status, stage_receipts  # noqa: F401
from coordinator_core.ops.dispatch_emit import run_truth_contract as rtc

PARENT = "ask-parent-20261203T000000-abcdef"
CHILD = "ask-20261203T000000-c0ffee"


@pytest.fixture
def repo(tmp_path):
    git_setup.run(["git", "init", "-q", str(tmp_path)], check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    (tmp_path / "sub" / "dir").mkdir(parents=True)
    return tmp_path


def _writer_root(origin: Path) -> Path:
    return main_worktree_root(git_common_dir(origin))


def _seed(origin: Path) -> Path:
    root = _writer_root(origin)
    parent = c.ParentRecord(PARENT, (
        c.SiblingRun(CHILD, "child", (), "state/sizings/child.yaml", c.STATUS_READY),
        c.SiblingRun("after-1", "after-1", (CHILD,), "state/sizings/after-1.yaml", c.STATUS_AFTER),
    ))
    rec = root / c.parent_record_rel(PARENT)
    rec.parent.mkdir(parents=True, exist_ok=True)
    rec.write_text(json.dumps(parent.to_json()), encoding="utf-8")
    status = root / c.status_rel(CHILD)
    status.parent.mkdir(parents=True, exist_ok=True)
    status.write_text(json.dumps({"status": c.STATUS_RUNNING, "parent_id": PARENT}), encoding="utf-8")
    return root


def _call(method: str, params: dict, origin: Path) -> dict:
    msg = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params, "_origin_worktree": str(origin)}
    env = asyncio.run(ipc._dispatch_message_impl(msg))
    assert "error" not in env, env
    return env["result"]


@pytest.mark.parametrize("sub", ["", "sub/dir"])
@pytest.mark.parametrize("key", ["parent_id", "run_id"])
def test_sibling_status_reads_writer_root_from_any_origin(repo, sub, key):
    _seed(repo)
    origin = repo / sub if sub else repo
    out = _call("dispatch.sibling_status", {key: PARENT if key == "parent_id" else CHILD}, origin)
    assert out["exit_code"] == 0, out
    assert out["parent_id"] == PARENT
    assert [s["run_id"] for s in out["siblings"]] == [CHILD, "after-1"]
    assert [s["status"] for s in out["siblings"]] == ["running", "after"]


def test_sibling_status_still_refuses_unknown_parent(repo):
    out = _call("dispatch.sibling_status", {"parent_id": "ask-parent-none"}, repo)
    assert out["exit_code"] == 1 and "no parent record" in out["error"]


@pytest.mark.parametrize("sub", ["", "sub/dir"])
def test_write_receipt_lands_under_worktree_state_warp(repo, sub):
    origin = repo / sub if sub else repo
    out = _call(
        "dispatch.write_receipt",
        {"run_id": CHILD, "stage": rtc.STAGE_SIZING, "verdict": "pass", "artifact": None},
        origin,
    )
    assert out["ok"] is True, out
    assert out["path"].startswith("state/warp/")
    assert (repo / out["path"]).is_file()
    assert not (repo / ".git" / "state").exists()


@pytest.mark.parametrize("sub", ["", "sub/dir"])
def test_run_terminality_resolves_run_dir_under_worktree(repo, sub):
    root = _writer_root(repo)
    run_dir = root / "state" / "warp" / CHILD
    run_dir.mkdir(parents=True)
    origin = repo / sub if sub else repo
    out = _call("dispatch.run_terminality", {"run_dir": f"state/warp/{CHILD}"}, origin)
    assert out["ok"] is True, out
    assert out["run_id"] == CHILD
