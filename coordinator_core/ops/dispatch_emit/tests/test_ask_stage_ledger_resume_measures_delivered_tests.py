"""A ledger resume that stages no row still measures the tests of the rows it dropped as delivered."""

from __future__ import annotations

from pathlib import Path

from coordinator_core.ops.dispatch_emit.ask_stage import stage
from coordinator_core.ops.dispatch_emit.tests.test_ask_stage_resume_added_rows import PLAN_REL, RUN, _plan

_ROWS = (
    "- id: C1\n  title: tC1\n  change_kind: code-edit\n  surface: pkg/mod.py\n"
    "  writes:\n    - pkg/mod.py\n    - tests/test_mod.py\n"
)


def test_zero_row_ledger_resume_keeps_the_delivered_rows_test_scope(tmp_path: Path) -> None:
    _plan(tmp_path, _ROWS)
    m = stage(tmp_path, run_id=RUN, plan_rel=PLAN_REL, only_rows=[], ledger_resume=True)
    assert m.rows == ()
    assert "tests/test_mod.py" in m.test_targets
    assert m.no_test_target is None


def test_resume_staging_nothing_and_dropping_nothing_still_records_no_target(tmp_path: Path) -> None:
    _plan(tmp_path, _ROWS.replace("code-edit", "code-edit").replace("tests/test_mod.py", "pkg/other.py"))
    m = stage(tmp_path, run_id=RUN, plan_rel=PLAN_REL, only_rows=[], ledger_resume=True)
    assert "tests/test_mod.py" not in m.test_targets
