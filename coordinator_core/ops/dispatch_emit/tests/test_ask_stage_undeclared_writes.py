"""dispatch.ask_stage stages a plan whose epistemic-premise row omits writes, and freezes them once declared."""

from __future__ import annotations

from pathlib import Path

from coordinator_core.ops.dispatch_emit.ask_stage import _handler, _declared_writes
from coordinator_core.ops.dispatch_emit.spine_read import UNDECLARED
from coordinator_core.ops.dispatch_emit.tests.test_ask_stage import read_stage_reply

PLAN_REL = "docs/plans/2026-12-04-undeclared.md"

_PLAN = """---
title: fixture
---
# Fixture

## Tasks

```yaml plan-tasks
- id: C1
  title: investigation
  change_kind: doc-edit
  surface: docs/a.md
  writes:
    - docs/a.md
  disposition: coded
  disposition_ref: abc1234
- id: C2
  title: premise-gated
  change_kind: doc-edit
  surface: docs/b.md
{c2_writes}  depends_on:
    - chunk: C1
      gate_kind: epistemic-premise
      note: C1 names the file
```
"""


def _stage(tmp_path: Path, run_id: str, c2_writes: str) -> dict:
    (tmp_path / ".git").mkdir(exist_ok=True)
    (tmp_path / "docs" / "plans").mkdir(parents=True, exist_ok=True)
    (tmp_path / PLAN_REL).write_text(_PLAN.format(c2_writes=c2_writes), encoding="utf-8", newline="\n")
    return read_stage_reply(tmp_path, _handler({"run_id": run_id, "plan_path": PLAN_REL}, repo_root=tmp_path))


def test_undeclared_epistemic_premise_row_stages_with_no_baseline_paths(tmp_path: Path) -> None:
    reply = _stage(tmp_path, "r1", "")
    assert "error" not in reply, reply
    assert [r["id"] for r in reply["rows"]] == ["C2"]
    assert "docs/b.md" not in reply.get("write_baseline", {})


def test_the_row_paths_are_frozen_once_declared(tmp_path: Path) -> None:
    reply = _stage(tmp_path, "r2", "  writes:\n    - docs/b.md\n")
    assert "error" not in reply, reply
    assert "docs/b.md" in reply["write_baseline"]


def test_write_baseline_collector_skips_an_undeclared_row_and_freezes_it_once_declared(tmp_path: Path) -> None:
    from types import SimpleNamespace

    from coordinator_core.ops.dispatch_emit.ask_stage import _stage_write_baseline

    undeclared = SimpleNamespace(id="C2", adopts_stranded=False, writes=UNDECLARED)
    declared = SimpleNamespace(id="C2", adopts_stranded=False, writes=("docs/b.md",))
    assert _stage_write_baseline(tmp_path, [undeclared]) == {}
    assert _stage_write_baseline(tmp_path, [declared]) == {"docs/b.md": None}


def test_declared_writes_reads_the_sentinel_as_no_paths() -> None:
    class _Row:
        writes = UNDECLARED

    class _Declared:
        writes = ["a.py"]

    assert _declared_writes(_Row) == []
    assert _declared_writes(_Declared) == ["a.py"]
