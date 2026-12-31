"""dispatch.measured_rev, driven through its handler on a run that admitted a path via `add-task`
`admit_run_id`: the admitted, edited path the worker never listed is measured and held by the record
land_run reads; a changed declared path the measure drops is refused naming it; a withheld one is not."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path

import pytest

import coordinator_core.ops.plan_tasks_mutate  # noqa: F401 -- fires @register_op
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import land_run, measured_rev as mr, run_withhold
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.plan_tasks_mutate import _handler as mutate_handler
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

RUN = "warp-admit-e2e-run"
ADMITTED = "pkg/admitted.py"
OTHER = "pkg/other.py"
DECLARED = "pkg/declared.py"
PLAN = """\
---
title: "Test Plan"
status: draft
---

# Test Plan

## Tasks

```yaml plan-tasks
- id: C1
  title: Existing
  change_kind: script-edit
  surface: pkg/other.py
  writes: [pkg/other.py]
  register_rows: [R1]
  queue_scope: project
  deferred: false
  body: |
    Edit other.
```
"""


def _git(root: Path, *args: str) -> str:
    return git_setup.run(
        ["git", *args], cwd=root, check=True, capture_output=True, text=True, **no_console_creationflags(),
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "docs" / "plans").mkdir(parents=True)
    (root / "pkg").mkdir()
    _git(root, "init", "-q", "-b", "main")
    for key, val in (("user.email", "t@example.com"), ("user.name", "t"), ("core.autocrlf", "false")):
        _git(root, "config", key, val)
    (root / "docs" / "plans" / "p.md").write_text(PLAN, encoding="utf-8")
    for rel in (ADMITTED, OTHER, DECLARED):
        (root / rel).write_text("v = 0\n", encoding="utf-8")
    (root / "state" / "warp" / RUN).mkdir(parents=True)
    (root / "state" / "sizings").mkdir(parents=True)
    (root / "state" / "sizings" / "s.yaml").write_text("estimate: S\n", encoding="utf-8")
    (root / "state" / "warp" / RUN / "run.json").write_text('{"sizing_rel": "state/sizings/s.yaml"}', encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "seed")
    return root


def _admit(root: Path, task_id: str, path: str) -> None:
    """The scope-admit leg's call: `add-task` with `admit_run_id` for a task writing *path*."""
    task = {
        "id": task_id, "title": "Admit", "change_kind": "script-edit", "surface": path,
        "writes": [path], "queue_scope": "project", "deferred": False,
        "body": f"Write {path}.",
    }
    out = asyncio.run(mutate_handler(
        {"verb": "add-task", "plan_path": str(root / "docs" / "plans" / "p.md"), "task": task, "admit_run_id": RUN},
        repo_root=root / ".git",
    ))
    assert out["exit_code"] == 0, out


def _measure(root: Path, paths: list[str]) -> dict:
    return mr._handler({"run_id": RUN, "paths": paths}, repo_root=root / ".git")


def test_admitted_path_the_worker_never_listed_is_measured_and_in_the_landing_record(repo: Path) -> None:
    _admit(repo, "scope-1", ADMITTED)
    (repo / ADMITTED).write_text("v = 1\n", encoding="utf-8")
    (repo / OTHER).write_text("v = 1\n", encoding="utf-8")

    out = _measure(repo, [OTHER])

    assert "refused" not in out, out
    assert ADMITTED in out["paths"] and OTHER in out["paths"], out
    assert ADMITTED in json.loads(mr.touched_record_path(repo, RUN).read_text(encoding="utf-8"))
    record = land_run._measured_record(repo, RUN)
    assert ADMITTED in land_run._measured_strs(record, "paths"), record
    assert (record or {}).get("blobs", {}).get(ADMITTED), record


def test_changed_declared_path_dropped_from_the_measure_is_refused_naming_it(
    repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _admit(repo, "scope-1", DECLARED)
    (repo / DECLARED).write_text("v = 1\n", encoding="utf-8")
    (repo / OTHER).write_text("v = 1\n", encoding="utf-8")
    real = mr._drop_unmeasurable
    monkeypatch.setattr(
        mr, "_drop_unmeasurable",
        lambda root, run_id, rels, spine: [r for r in real(root, run_id, rels, spine) if r != DECLARED],
    )

    out = _measure(repo, [OTHER])

    assert out.get("refused") == "measured-rev", out
    assert DECLARED in out["error"], out
    assert not mr.touched_record_path(repo, RUN).exists()


def test_withheld_declared_path_is_excluded_and_not_refused(repo: Path) -> None:
    _admit(repo, "scope-1", DECLARED)
    (repo / DECLARED).write_text("v = 1\n", encoding="utf-8")
    (repo / OTHER).write_text("v = 1\n", encoding="utf-8")
    run_withhold.record(record_dir(repo, RUN), [{"path": DECLARED, "reason": "EM withheld"}], "2026-12-04T00:00:00Z")

    out = _measure(repo, [OTHER])

    assert "refused" not in out, out
    assert DECLARED not in out["paths"] and OTHER in out["paths"], out
