"""inferred_writes reads `writes:` only: the whole-spine schema preflight (pure-Python YAML, ~165ms on a real plan) never runs."""

from __future__ import annotations

from pathlib import Path

from coordinator_core.frontmatter import schema_validate
from coordinator_core.ops.dispatch_emit import sibling_footprint

_PLAN = """---
title: p
---

## Tasks

```yaml plan-tasks
- id: C1
  title: one
  writes:
    - a/b.py
- id: C2
  title: two
  depends_on:
    - chunk: C1
  writes:
    - a/c.py
```
"""


def test_inferred_writes_never_runs_the_schema_preflight(tmp_path: Path, monkeypatch) -> None:
    plans = tmp_path / "docs" / "plans"
    plans.mkdir(parents=True)
    (plans / "p.md").write_text(_PLAN, encoding="utf-8")

    def _boom(*_a, **_k):
        raise AssertionError("schema preflight ran on the footprint read")

    monkeypatch.setattr(schema_validate, "_plan_tasks_spine_rows", _boom)
    monkeypatch.setattr(schema_validate, "check_plan_tasks_source", _boom)
    from coordinator_core.ops.dispatch_emit import spine_read

    monkeypatch.setattr(spine_read, "check_plan_tasks_source", _boom)
    got = sibling_footprint.inferred_writes(tmp_path, {"plan": "docs/plans/p.md"})
    assert got == ("a/b.py", "a/c.py")
