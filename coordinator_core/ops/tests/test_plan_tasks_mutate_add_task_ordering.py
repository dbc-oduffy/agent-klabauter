"""add-task orders rows sharing a write path and flags duplicate open register claims; prep_gate flags the latter."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path

import yaml

import coordinator_core.ops.plan_tasks_mutate  # noqa: F401 — fires @register_op
from coordinator_core.testing import git_setup
from coordinator_core.frontmatter.body_blocks import locate_fenced_block
from coordinator_core.ops.plan_tasks_mutate import _handler
from coordinator_core.roadmap.prep_gate import duplicate_open_register_claims, evaluate_plan
from coordinator_core.win_portability import no_console_creationflags

_PLAN = """\
---
title: "Test Plan"
status: draft
---

# Test Plan

## Tasks

```yaml plan-tasks
- id: C3
  title: Creates batch
  change_kind: script-edit
  surface: x/batch.py
  writes: [x/batch.py]
  register_rows: [R5]
  queue_scope: project
  deferred: false
  body: |
    Create batch.py.
- id: C4
  title: Finished work
  change_kind: script-edit
  surface: x/done.py
  writes: [x/done.py]
  register_rows: [R7]
  queue_scope: project
  deferred: false
  disposition: wont_do
  body: |
    Closed.
```
"""


def _repo(tmp_path: Path) -> tuple[Path, Path]:
    repo = tmp_path / "repo"
    (repo / "docs" / "plans").mkdir(parents=True)
    for args in (["init", "-b", "main"], ["config", "user.email", "t@t.test"], ["config", "user.name", "t"]):
        git_setup.run(["git", *args], cwd=repo, capture_output=True, check=True, **no_console_creationflags())
    plan = repo / "docs" / "plans" / "p.md"
    plan.write_text(_PLAN, encoding="utf-8")
    return repo, plan


def _task(task_id: str = "C6", **extra) -> dict:
    return {
        "id": task_id, "title": "Late chunk", "change_kind": "script-edit",
        "surface": "x/late.py", "queue_scope": "project", "deferred": False, **extra,
    }


def _add(repo: Path, plan: Path, task: dict) -> dict:
    return asyncio.run(_handler(
        {"verb": "add-task", "plan_path": str(plan), "task": task}, repo_root=repo / ".git",
    ))


def _row(plan: Path, row_id: str) -> dict:
    located = locate_fenced_block(plan.read_text(encoding="utf-8"))
    return next(r for r in yaml.safe_load(located.body) if r["id"] == row_id)


def test_same_write_path_derives_edge_on_open_creator(tmp_path: Path) -> None:
    repo, plan = _repo(tmp_path)
    result = _add(repo, plan, _task(writes=["x/batch.py"]))
    assert result["exit_code"] == 0, result
    assert "C3" in result["message"] and "x/batch.py" in result["message"]
    edges = _row(plan, "C6")["depends_on"]
    assert [e["chunk"] for e in edges] == ["C3"]
    assert edges[0]["gate_kind"] == "output-consumption-runtime"


def test_separator_and_dot_prefix_still_match(tmp_path: Path) -> None:
    repo, plan = _repo(tmp_path)
    assert _add(repo, plan, _task(writes=["./x\\batch.py"]))["exit_code"] == 0
    assert [e["chunk"] for e in _row(plan, "C6")["depends_on"]] == ["C3"]


def test_edge_already_named_is_not_duplicated_and_others_kept(tmp_path: Path) -> None:
    repo, plan = _repo(tmp_path)
    declared = [{"chunk": "C3", "gate_kind": "epistemic-premise"}]
    assert _add(repo, plan, _task(writes=["x/batch.py"], depends_on=declared))["exit_code"] == 0
    assert _row(plan, "C6")["depends_on"] == declared


def test_distinct_paths_add_no_edge(tmp_path: Path) -> None:
    repo, plan = _repo(tmp_path)
    assert _add(repo, plan, _task(writes=["x/other.py"]))["exit_code"] == 0
    assert "depends_on" not in _row(plan, "C6")


def test_closed_row_shares_path_but_never_orders(tmp_path: Path) -> None:
    repo, plan = _repo(tmp_path)
    assert _add(repo, plan, _task(writes=["x/done.py"]))["exit_code"] == 0
    assert "depends_on" not in _row(plan, "C6")


def test_closed_new_row_gets_no_edge(tmp_path: Path) -> None:
    repo, plan = _repo(tmp_path)
    result = _add(repo, plan, _task(writes=["x/batch.py"], disposition="coded", disposition_detail="shipped", disposition_ref="abc1234"))
    assert result["exit_code"] == 0, result
    assert "depends_on" not in _row(plan, "C6")


def test_duplicate_open_register_claim_is_flagged_not_refused(tmp_path: Path) -> None:
    repo, plan = _repo(tmp_path)
    result = _add(repo, plan, _task(register_rows=["R5", "R9"]))
    assert result["exit_code"] == 0 and result["applied"] is True, result
    assert any("R5" in w and "C3" in w for w in result["warnings"]), result
    assert not any("R9" in w for w in result["warnings"])
    assert _row(plan, "C6")["register_rows"] == ["R5", "R9"]


def test_register_claim_on_closed_row_is_not_flagged(tmp_path: Path) -> None:
    repo, plan = _repo(tmp_path)
    result = _add(repo, plan, _task(register_rows=["R7"]))
    assert result["exit_code"] == 0, result
    assert not any("R7" in w for w in result.get("warnings", []))


def test_prep_gate_flags_duplicate_open_claim_naming_both_rows(tmp_path: Path) -> None:
    repo, plan = _repo(tmp_path)
    assert _add(repo, plan, _task(register_rows=["R5"]))["exit_code"] == 0
    report = evaluate_plan(
        plan, root_names=frozenset(), siblings=(), repo_root=repo,
    )
    assert report["register_duplicates"] == {"R5": ["C3", "C6"]}
    assert "register row R5 is claimed by open rows C3, C6" in report["message"]


def test_prep_gate_reports_nothing_without_duplicates(tmp_path: Path) -> None:
    repo, plan = _repo(tmp_path)
    report = evaluate_plan(plan, root_names=frozenset(), siblings=(), repo_root=repo)
    assert report["register_duplicates"] == {}
    assert duplicate_open_register_claims(
        [{"id": "A", "register_rows": ["R1"]}, {"id": "B", "register_rows": ["R1"], "disposition": "voided"}]
    ) == {}
