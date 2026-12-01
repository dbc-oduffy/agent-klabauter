"""premise-record accepts an optional ``writes`` list and stores it on the premise entry."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.dispatch_emit.premise_gate import read_premise_verdicts
from coordinator_core.ops.plan_tasks_mutate import _premise_record, evidence_sidecar_path

_PLAN = (
    "---\ntitle: p\ncreated: 2026-12-01\n---\n\n# p\n\n## Tasks\n\n```yaml plan-tasks\n"
    "- id: C1\n  title: probe\n  change_kind: doc-edit\n  surface: docs/x/c1.md\n"
    "  writes:\n    - docs/x/c1.md\n```\n"
)


def _plan(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir(exist_ok=True)
    plan = tmp_path / "docs/plans/p.md"
    plan.parent.mkdir(parents=True, exist_ok=True)
    plan.write_text(_PLAN, encoding="utf-8", newline="\n")
    return plan


def _record(tmp_path: Path, plan: Path, **kw) -> dict:
    return _premise_record(str(plan), "C1", "yes", "docs/x/c1.md", tmp_path, tmp_path, **kw)


def test_writes_stored_on_premise_entry(tmp_path: Path) -> None:
    plan = _plan(tmp_path)
    result = _record(tmp_path, plan, writes=["a/b.py", "c.py"])
    assert result.get("applied", True) is not False, result
    assert read_premise_verdicts(plan)["C1"]["writes"] == ["a/b.py", "c.py"]


def test_writes_absent_leaves_entry_without_key(tmp_path: Path) -> None:
    plan = _plan(tmp_path)
    _record(tmp_path, plan)
    assert "writes" not in read_premise_verdicts(plan)["C1"]


@pytest.mark.parametrize(
    "bad",
    ["a.py", {"a": 1}, ["/abs/a.py"], ["../a.py"], ["a/../b.py"], ["pkg/"], ["C:/x.py"], [""], [3]],
)
def test_bad_writes_refused_and_nothing_recorded(tmp_path: Path, bad) -> None:
    plan = _plan(tmp_path)
    result = _record(tmp_path, plan, writes=bad)
    assert "premise-record" in yaml.safe_dump(result)
    assert read_premise_verdicts(plan) == {}
    assert not evidence_sidecar_path(plan).exists()
