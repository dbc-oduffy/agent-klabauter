"""`ask_stage.stage` completes on a row whose writes are UNDECLARED (derived later from an epistemic premise)."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit.ask_stage import stage
from coordinator_core.ops.dispatch_emit.tests.conftest import write_run_scripts

PLAN_REL = "docs/plans/p.md"


def _row(rid: str, kind: str, writes: str = "", deps: str = "", disposition: str = "open") -> str:
    body = f"- id: {rid}\n  title: t{rid}\n  change_kind: {kind}\n  surface: src/{rid}.py\n"
    return body + (f"  writes: {writes}\n" if writes else "") + deps + f"  disposition: {disposition}\n"


_PREMISE_EDGE = "  depends_on:\n    - chunk: C1\n      gate_kind: epistemic-premise\n      note: n\n"


def _plan(tmp_path: Path, rows: list[str]) -> None:
    (tmp_path / ".git").mkdir(exist_ok=True)
    plan = tmp_path / PLAN_REL
    plan.parent.mkdir(parents=True, exist_ok=True)
    plan.write_text(
        f"---\ntitle: p\n---\n\n# p\n\n## Tasks\n\n```yaml plan-tasks\n{''.join(rows)}```\n",
        encoding="utf-8",
        newline="\n",
    )
    write_run_scripts(tmp_path, "r1")


@pytest.mark.parametrize("kind", ["code-edit", "doc-edit", "script-edit"])
def test_row_with_undeclared_writes_behind_an_open_premise_stages_without_a_type_error(tmp_path: Path, kind: str) -> None:
    _plan(tmp_path, [_row("C1", "doc-edit", writes="[src/a.md]"), _row("C2", kind, deps=_PREMISE_EDGE)])
    manifest = stage(tmp_path, run_id="r1", plan_rel=PLAN_REL)
    assert [r.id for r in manifest.rows] == ["C1"]
    assert "C2" not in {r.id for r in manifest.rows}
    assert "C2" in {d["id"] for d in manifest.remaining_rows}


@pytest.mark.parametrize("kind", ["code-edit", "doc-edit", "script-edit"])
def test_row_with_undeclared_writes_behind_a_closed_premise_does_not_crash(tmp_path: Path, kind: str) -> None:
    premise = _row("C1", "doc-edit", writes="[src/a.md]", disposition="coded\n  disposition_ref: abc1234")
    _plan(tmp_path, [premise, _row("C2", kind, deps=_PREMISE_EDGE)])
    manifest = stage(tmp_path, run_id="r1", plan_rel=PLAN_REL)
    if kind == "code-edit":
        assert manifest.rows == ()
        assert [(o.id, o.reason) for o in manifest.owed] == [("C2", "writes-undeclared-at-dispatch")]
    else:
        assert [r.id for r in manifest.rows] == ["C2"]
        assert manifest.rows[0].writes == ()


def test_declared_writes_row_still_stages(tmp_path: Path) -> None:
    _plan(tmp_path, [_row("C1", "doc-edit", writes="[src/a.md]")])
    manifest = stage(tmp_path, run_id="r1", plan_rel=PLAN_REL)
    assert [r.id for r in manifest.rows] == ["C1"]
