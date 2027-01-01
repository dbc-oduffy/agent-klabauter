"""dispatch.record_halted_run_landed on a head run with no sibling status names the `after` successors it frees."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_fanout_contract as c
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import halted_run_landed as op
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

HEAD = "ask-20261210T164852-0a6e48"
NEXT = "ask-20261210T164852-43cbe2"
PARENT = "ask-parent-20261210T164852-a95933"
NEXT_SIZING = "state/sizings/n.yaml"


def _git(repo: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=str(repo), check=True, capture_output=True, text=True, env=dict(os.environ), **no_console_creationflags(),
    ).stdout.strip()


@pytest.fixture(autouse=True)
def _stub_launch(monkeypatch):
    monkeypatch.setattr(op, "_launch", lambda root, run_id: True)


def _fanout(root: Path, head_marker_status: str) -> None:
    runs = (
        c.SiblingRun(HEAD, "head", (), "state/sizings/h.yaml", c.STATUS_READY),
        c.SiblingRun(NEXT, "next", (HEAD,), NEXT_SIZING, c.STATUS_AFTER),
    )
    record = json.dumps(c.ParentRecord(PARENT, runs).to_json())
    for rel in (c.run_parent_copy_rel(HEAD), c.parent_record_rel(PARENT)):
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(record, encoding="utf-8")
    marker = root / "state" / "warp" / HEAD / "halted.json"
    marker.write_text(
        json.dumps({"status": head_marker_status, "halted": "commit", "sizing_rel": None, "run_artifacts": {"withheld": {"w.md": "r"}}}),
        encoding="utf-8",
    ) if marker.parent.is_dir() else None


@pytest.fixture
def repo(tmp_path):
    _git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "w.md").write_text("w", encoding="utf-8")
    _git(tmp_path, "add", "--", "w.md")
    _git(tmp_path, "commit", "-q", "-m", "w")
    (tmp_path / "state" / "warp" / HEAD).mkdir(parents=True)
    return tmp_path


def test_head_with_no_status_file_names_the_freed_successor(repo):
    _fanout(repo, "halted")
    sha = _git(repo, "rev-parse", "HEAD")
    assert not (repo / c.status_rel(HEAD)).exists()
    out = op._handler({"run_id": HEAD, "sha": sha}, repo)
    assert out["ok"] is True
    assert out["released"] == [f'Workflow({{name: "coordinator:engine-ask", args: {{"sizing": "{NEXT_SIZING}"}}}})']
    assert "Next step" in out["next_action"] and NEXT_SIZING in out["next_action"]


def test_a_dead_halted_head_frees_nothing(repo):
    _fanout(repo, "halted")
    sha = _git(repo, "rev-parse", "HEAD")
    refused = op._handler({"run_id": HEAD, "sha": "0" * 40}, repo)
    assert refused.get("ok") is not True and "released" not in refused
