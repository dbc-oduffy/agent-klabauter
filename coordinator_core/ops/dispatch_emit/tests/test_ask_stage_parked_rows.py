"""dispatch.ask_stage holds the rows `workflow.revise park_rows` parked, and their dependents, out of the staged rows."""

from __future__ import annotations

from pathlib import Path

from coordinator_core.ops.dispatch_emit import run_park_rows
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.ask_stage import _handler
from coordinator_core.ops.dispatch_emit.tests.test_ask_stage import read_stage_reply

PLAN_REL = "docs/plans/2026-12-17-parked.md"

_PLAN = """---
title: fixture
---
# Fixture

## Tasks

```yaml plan-tasks
- id: C1
  title: free
  change_kind: doc-edit
  surface: docs/a.md
  writes:
    - docs/a.md
- id: C2
  title: parked root
  change_kind: doc-edit
  surface: docs/b.md
  writes:
    - docs/b.md
- id: C3
  title: behind the parked root
  change_kind: doc-edit
  surface: docs/c.md
  writes:
    - docs/c.md
  depends_on:
    - chunk: C2
      gate_kind: output-consumption-runtime
- id: C4
  title: also free
  change_kind: doc-edit
  surface: docs/d.md
  writes:
    - docs/d.md
```
"""

RUN = "warp-2026-12-17-parked-20261217T100000-aaaaaa"


def _seed(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir(exist_ok=True)
    (tmp_path / "docs" / "plans").mkdir(parents=True, exist_ok=True)
    (tmp_path / PLAN_REL).write_text(_PLAN, encoding="utf-8", newline="\n")


def _park(tmp_path: Path, *rows: str) -> None:
    run_park_rows.record(
        record_dir(tmp_path, RUN), [{"row": r, "reason": "waits for the plugin build"} for r in rows], "2026-12-17T10:00:00Z"
    )


def _stage(tmp_path: Path, **extra) -> dict:
    return read_stage_reply(tmp_path, _handler({"run_id": RUN, "plan_path": PLAN_REL, **extra}, repo_root=tmp_path))


def _owed(manifest: dict) -> dict:
    return {o["id"]: o for o in manifest.get("owed") or ()}


def test_a_stage_with_no_park_stages_every_row(tmp_path: Path) -> None:
    _seed(tmp_path)
    manifest = _stage(tmp_path)
    assert "error" not in manifest, manifest
    assert sorted(r["id"] for r in manifest["rows"]) == ["C1", "C2", "C3", "C4"]


def test_a_parked_row_and_its_dependent_are_owed_not_staged(tmp_path: Path) -> None:
    _seed(tmp_path)
    _park(tmp_path, "C2")
    manifest = _stage(tmp_path)
    assert "error" not in manifest, manifest
    assert sorted(r["id"] for r in manifest["rows"]) == ["C1", "C4"]
    owed = _owed(manifest)
    assert owed["C2"]["reason"] == "parked" and "waits for the plugin build" in owed["C2"]["detail"]
    assert owed["C3"]["reason"] == "withheld_by_owed_dependency" and "C2" in owed["C3"]["detail"]
    assert {"C2", "C3"}.isdisjoint(d["id"] for d in manifest.get("dropped_rows") or ())


def test_a_resume_stage_holds_the_parked_rows_out_too(tmp_path: Path) -> None:
    _seed(tmp_path)
    _park(tmp_path, "C2")
    manifest = _stage(tmp_path, only_rows=["C1", "C2", "C3", "C4"])
    assert "error" not in manifest, manifest
    assert sorted(r["id"] for r in manifest["rows"]) == ["C1", "C4"]
    assert sorted(_owed(manifest)) == ["C2", "C3"]


def test_a_park_recorded_after_a_stage_is_honoured_by_the_next_stage(tmp_path: Path) -> None:
    _seed(tmp_path)
    first = _stage(tmp_path)
    assert sorted(r["id"] for r in first["rows"]) == ["C1", "C2", "C3", "C4"]
    _park(tmp_path, "C4")
    again = _stage(tmp_path)
    assert "error" not in again, again
    assert sorted(r["id"] for r in again["rows"]) == ["C1", "C2", "C3"]
    assert sorted(_owed(again)) == ["C4"]
