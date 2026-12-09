"""`workflow.revise` finds the run's plan when the sizing's `plan:` edge is stale (wrong month folder), so a
`plan.tasks.mutate add-task` row on the real plan covers a note's path; a refusal names the plan it read."""

from __future__ import annotations

import json

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from pathlib import Path

RUN = "warp-2026-11-06-x-75f803-20261106T101437-1e48f4"
SIZING_REL = "state/sizings/2026-11/2026-11-06-x.yaml"
STALE_EDGE = "docs/plans/2026-11/2026-11-06-p.md"
REAL_PLAN = "docs/plans/2026-11-06-p.md"
INSIDE = "pkg/inside.py"
ADDED = "pkg/added.py"

_PLAN = """---
title: p
sizing_object: "state/sizings/2026-11/2026-11-06-x.yaml"
---

# p

## Tasks

```yaml plan-tasks
- id: C1
  title: first
  writes:
    - pkg/inside.py
{extra}```
"""

_C7 = """- id: C7
  title: added
  writes:
    - pkg/added.py
"""


def _make(tmp_path, *, edge=STALE_EDGE, plan_text=None):
    (tmp_path / ".git").mkdir()
    for rel in (INSIDE, ADDED):
        f = tmp_path / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "docs" / "plans").mkdir(parents=True)
    (tmp_path / REAL_PLAN).write_text(plan_text or _PLAN.format(extra=""), encoding="utf-8")
    (tmp_path / SIZING_REL).parent.mkdir(parents=True)
    (tmp_path / SIZING_REL).write_text(
        yaml.safe_dump({"schema": "sizing-object", "intent": "x", "plan": edge}), encoding="utf-8"
    )
    rl.start(tmp_path, RUN)
    rl.bind(tmp_path, RUN, SIZING_REL)
    manifest = {"doc_writes": [], "rows": [{"id": "C1", "writes": [INSIDE], "writes_under": []}]}
    (rl.run_dir(tmp_path, RUN) / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return tmp_path


def _call(repo, **params):
    return rl._handler({"run_id": RUN, **params}, repo)


def test_stale_edge_resolves_to_the_plan_that_names_the_sizing(tmp_path: Path) -> None:
    repo = _make(tmp_path)
    assert rl._sizing_plan(repo, SIZING_REL)[0] == REAL_PLAN


def test_add_task_row_on_the_real_plan_covers_the_note_despite_a_stale_edge(tmp_path: Path) -> None:
    repo = _make(tmp_path, plan_text=_PLAN.format(extra=_C7))
    reply = _call(repo, note=f"add a constant to {ADDED}")
    assert reply["ok"] is True and "note" in reply["applied"]
    assert "footprint_widened" not in reply["applied"] and reply["refused"] == []


def test_stale_edge_add_path_is_widened_through_the_real_plan(tmp_path: Path) -> None:
    repo = _make(tmp_path)
    reply = _call(repo, note=f"add a constant to {ADDED}", add_paths=[ADDED])
    assert "note" in reply["applied"] and "footprint_widened" in reply["applied"]
    assert "Engine-written by workflow.revise" in (repo / REAL_PLAN).read_text(encoding="utf-8")
    assert _call(repo, note=f"add a constant to {ADDED}")["ok"] is True


def test_a_plan_that_does_not_name_the_sizing_is_not_adopted(tmp_path: Path) -> None:
    other = _PLAN.format(extra=_C7).replace("2026-11-06-x.yaml", "other.yaml")
    repo = _make(tmp_path, plan_text=other)
    assert rl._sizing_plan(repo, SIZING_REL)[0] is None
    reply = _call(repo, add_paths=[ADDED])
    assert reply["ok"] is True and reply["footprint_widened"] == [{"row": "revise", "paths": [ADDED]}]
    assert (repo / REAL_PLAN).read_text(encoding="utf-8") == other


def test_an_edit_guarded_add_path_with_no_readable_plan_is_refused(tmp_path: Path) -> None:
    repo = _make(tmp_path)
    (repo / REAL_PLAN).unlink()
    (repo / "CLAUDE.md").write_text("x\n", encoding="utf-8")
    reply = _call(repo, add_paths=["CLAUDE.md"])
    assert "CLAUDE.md" in reply["error"] and "new ask" in reply["error"]


def test_an_edit_guarded_add_path_the_plan_refuses_is_refused_and_the_plan_stays_unmutated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make(tmp_path)
    (repo / "CLAUDE.md").write_text("x\n", encoding="utf-8")
    before = (repo / REAL_PLAN).read_text(encoding="utf-8")
    from coordinator_core.ops import plan_tasks_mutate

    monkeypatch.setattr(plan_tasks_mutate, "_add_task", lambda *a, **k: {"applied": False})
    reply = _call(repo, add_paths=["CLAUDE.md"])
    assert "CLAUDE.md" in reply["error"] and "new ask" in reply["error"]
    assert (repo / REAL_PLAN).read_text(encoding="utf-8") == before
