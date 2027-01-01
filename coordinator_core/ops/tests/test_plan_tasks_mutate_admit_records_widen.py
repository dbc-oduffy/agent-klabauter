"""add-task with admit_run_id records the task's writes to the run's widen record; a refused add records nothing."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path

import coordinator_core.ops.plan_tasks_mutate  # noqa: F401 — fires @register_op
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import in_run_widen, measured_rev
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.plan_tasks_mutate import _handler
from coordinator_core.win_portability import no_console_creationflags

_RUN = "warp-test-run-1"
_PLAN = """\
---
title: "Test Plan"
status: draft
---

# Test Plan

## Tasks

```yaml plan-tasks
- id: C3
  title: Existing
  change_kind: script-edit
  surface: x/batch.py
  writes: [x/batch.py]
  register_rows: [R5]
  queue_scope: project
  deferred: false
  body: |
    Create batch.py.
```
"""


def _repo(tmp_path: Path) -> tuple[Path, Path, Path]:
    repo = tmp_path / "repo"
    (repo / "docs" / "plans").mkdir(parents=True)
    for args in (["init", "-b", "main"], ["config", "user.email", "t@t.test"], ["config", "user.name", "t"]):
        git_setup.run(["git", *args], cwd=repo, capture_output=True, check=True, **no_console_creationflags())
    plan = repo / "docs" / "plans" / "p.md"
    plan.write_text(_PLAN, encoding="utf-8")
    rec = repo / "state" / "warp" / _RUN
    rec.mkdir(parents=True)
    (rec / "run.json").write_text(json.dumps({"sizing_rel": "state/sizings/s.yaml"}), encoding="utf-8")
    (repo / "state" / "sizings").mkdir(parents=True)
    (repo / "state" / "sizings" / "s.yaml").write_text("intent: widen the batch\n", encoding="utf-8")
    for rel in ("x/late.py", "y/other.py"):
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text("", encoding="utf-8")
    return repo, plan, rec


def _task(task_id: str = "scope-1", **extra) -> dict:
    return {
        "id": task_id, "title": "Admit", "change_kind": "script-edit", "body": "Fix the gaps.",
        "surface": "x/late.py", "queue_scope": "project", "deferred": False, **extra,
    }


def _add(repo: Path, plan: Path, task: dict, admit: str | None = _RUN) -> dict:
    params = {"verb": "add-task", "plan_path": str(plan), "task": task}
    if admit:
        params["admit_run_id"] = admit
    return asyncio.run(_handler(params, repo_root=repo / ".git"))


def test_admit_persists_each_write_to_widen_record_and_landing_paths(tmp_path: Path) -> None:
    repo, plan, rec = _repo(tmp_path)
    result = _add(repo, plan, _task(writes=["x/late.py", "y/other.py"]))
    assert result["exit_code"] == 0, result
    assert record_dir(repo, _RUN) == rec
    assert in_run_widen.widened_paths(rec) == ["x/late.py", "y/other.py"]
    assert in_run_widen.widened_by_row(rec) == {"scope-1": ["x/late.py", "y/other.py"]}
    landing = measured_rev._run_landing_paths(repo, _RUN)
    assert "x/late.py" in landing and "y/other.py" in landing


def test_no_admit_run_id_records_nothing(tmp_path: Path) -> None:
    repo, plan, rec = _repo(tmp_path)
    assert _add(repo, plan, _task(writes=["x/late.py"]), admit=None)["exit_code"] == 0
    assert in_run_widen.widened_paths(rec) == []


def test_row_validation_refusal_records_nothing(tmp_path: Path) -> None:
    repo, plan, rec = _repo(tmp_path)
    result = _add(repo, plan, _task("C3", writes=["x/late.py"]))
    assert result["exit_code"] != 0, result
    assert in_run_widen.widened_paths(rec) == []


def test_live_peer_claim_refusal_records_nothing(tmp_path: Path, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import halted_record_commit as hrc
    from coordinator_core.ops.dispatch_emit import path_holders

    from coordinator_core.ops.dispatch_emit import path_holders

    monkeypatch.setattr(path_holders, "held_by", lambda *_a, **_k: {"x/late.py": ("warp-peer-run",)})
    repo, plan, rec = _repo(tmp_path)
    monkeypatch.setattr(hrc, "claimant_runs", lambda *_a, **_k: {"x/late.py": {"warp-peer-run": "executing"}})
    monkeypatch.setattr(path_holders, "held_by", lambda *_a, **_k: {"x/late.py": ("warp-peer-run",)})
    result = _add(repo, plan, _task(writes=["x/late.py"]))
    assert result["exit_code"] != 0 and "claimed by a live run" in result["error"], result
    assert in_run_widen.widened_paths(rec) == []
