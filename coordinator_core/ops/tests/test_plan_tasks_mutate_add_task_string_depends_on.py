"""add-task normalises a string depends_on edge, refuses a malformed one, and refuses a live peer claim."""

from __future__ import annotations

import asyncio
import json
import subprocess
import time
from pathlib import Path

import yaml

import coordinator_core.ops.plan_tasks_mutate  # noqa: F401 — fires @register_op
from coordinator_core.testing import git_setup
from coordinator_core.frontmatter.body_blocks import locate_fenced_block
from coordinator_core.ops.plan_tasks_mutate import _handler
from coordinator_core.win_portability import no_console_creationflags

_PLAN = """\
---
title: "Test Plan"
status: draft
---

# Test Plan

## Tasks

```yaml plan-tasks
- id: C1
  title: First
  change_kind: script-edit
  surface: x/first.py
  writes: [x/first.py]
  queue_scope: project
  deferred: false
  body: |
    First.
```
"""

_PEER = "warp-peer-aaaaaa-{stamp}-abcdef"


def _repo(tmp_path: Path) -> tuple[Path, Path]:
    repo = tmp_path / "repo"
    (repo / "docs" / "plans").mkdir(parents=True)
    for args in (["init", "-b", "main"], ["config", "user.email", "t@t.test"], ["config", "user.name", "t"]):
        git_setup.run(["git", *args], cwd=repo, capture_output=True, check=True, **no_console_creationflags())
    plan = repo / "docs" / "plans" / "p.md"
    plan.write_text(_PLAN, encoding="utf-8")
    return repo, plan


def _task(**extra) -> dict:
    return {
        "id": "X1", "title": "New chunk", "change_kind": "script-edit", "surface": "a.py",
        "writes": ["a.py"], "queue_scope": "project", "deferred": False, **extra,
    }


def _add(repo: Path, plan: Path, task: dict, **params) -> dict:
    return asyncio.run(_handler(
        {"verb": "add-task", "plan_path": str(plan), "task": task, **params}, repo_root=repo / ".git",
    ))


def _row(plan: Path, row_id: str) -> dict:
    located = locate_fenced_block(plan.read_text(encoding="utf-8"))
    return next(r for r in yaml.safe_load(located.body) if r["id"] == row_id)


def _peer_run(repo: Path, stage: str, writes: list) -> str:
    stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime())
    run_id = _PEER.format(stamp=stamp)
    rec = repo / "state" / "warp" / run_id
    rec.mkdir(parents=True)
    (rec / "manifest.json").write_text(json.dumps({"rows": [{"writes": writes}]}), encoding="utf-8")
    (rec / "run-stage.json").write_text(json.dumps({"stage": stage}), encoding="utf-8")
    return run_id


def _own_run(repo: Path) -> str:
    """The admitting run's record with the sizing its exclusions are read from, and the written file."""
    run_id = "warp-own-bbbbbb-20261201T000000-fedcba"
    rec = repo / "state" / "warp" / run_id
    rec.mkdir(parents=True)
    (rec / "run.json").write_text(json.dumps({"sizing_rel": "sizing.yaml"}), encoding="utf-8")
    (repo / "sizing.yaml").write_text("intent: fix the gap\n", encoding="utf-8")
    (repo / "a.py").write_text("", encoding="utf-8")
    return run_id


def test_string_edge_becomes_chunk_dict(tmp_path: Path) -> None:
    repo, plan = _repo(tmp_path)
    result = _add(repo, plan, _task(depends_on=["C1"]))
    assert result["exit_code"] == 0 and result["applied"], result
    assert _row(plan, "X1")["depends_on"] == [{"chunk": "C1", "gate_kind": "output-consumption-runtime"}]


def test_dict_edge_is_kept(tmp_path: Path) -> None:
    repo, plan = _repo(tmp_path)
    edge = {"chunk": "C1", "gate_kind": "epistemic-premise"}
    assert _add(repo, plan, _task(depends_on=[edge]))["exit_code"] == 0
    assert _row(plan, "X1")["depends_on"] == [edge]


def test_int_edge_is_refused_naming_the_shape(tmp_path: Path) -> None:
    repo, plan = _repo(tmp_path)
    before = plan.read_text(encoding="utf-8")
    result = _add(repo, plan, _task(depends_on=[7]))
    assert result["exit_code"] == 1 and not result["applied"]
    assert "{chunk: <row id>, gate_kind?" in result["error"] and "got 7" in result["error"]
    assert plan.read_text(encoding="utf-8") == before


def test_dict_without_chunk_is_refused(tmp_path: Path) -> None:
    repo, plan = _repo(tmp_path)
    result = _add(repo, plan, _task(depends_on=[{"note": "x"}]))
    assert result["exit_code"] == 1 and "{chunk: <row id>" in result["error"]


def test_admit_run_id_refuses_a_live_peer_claim(tmp_path: Path) -> None:
    repo, plan = _repo(tmp_path)
    peer = _peer_run(repo, "staged", ["a.py"])
    before = plan.read_text(encoding="utf-8")
    result = _add(repo, plan, _task(body="Fix the gap."), admit_run_id=_own_run(repo))
    assert result["exit_code"] == 1 and not result["applied"]
    assert f"a.py: claimed by a live run {peer} (staged)" in result["error"]
    assert result["owners"] == {"a.py": {peer: "staged"}}
    assert plan.read_text(encoding="utf-8") == before


def test_admit_run_id_adds_the_row_when_the_claimant_is_terminal(tmp_path: Path) -> None:
    repo, plan = _repo(tmp_path)
    _peer_run(repo, "halted", ["a.py"])
    result = _add(repo, plan, _task(body="Fix the gap."), admit_run_id=_own_run(repo))
    assert result["exit_code"] == 0 and result["applied"], result
    assert _row(plan, "X1")["id"] == "X1"


def test_no_admit_run_id_ignores_peer_claims(tmp_path: Path) -> None:
    repo, plan = _repo(tmp_path)
    _peer_run(repo, "staged", ["a.py"])
    assert _add(repo, plan, _task())["exit_code"] == 0
