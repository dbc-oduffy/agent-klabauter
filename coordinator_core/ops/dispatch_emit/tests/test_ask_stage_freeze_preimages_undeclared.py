"""`ask_stage.stage` over the bc305a plan (a spine carrying an undeclared-writes row) completes."""

from __future__ import annotations

import shutil
from pathlib import Path

from coordinator_core.ops.dispatch_emit.ask_stage import stage
from coordinator_core.ops.dispatch_emit.tests.conftest import write_run_scripts

REPO_ROOT = Path(__file__).resolve().parents[4]
BC305A = "docs/plans/2026-12/2026-12-04-hnd-agy-leg-pending-roster-and-que-bc305a.md"


def test_bc305a_plan_stages_without_a_type_error(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    dest = tmp_path / BC305A
    dest.parent.mkdir(parents=True)
    shutil.copyfile(REPO_ROOT / BC305A, dest)
    write_run_scripts(tmp_path, "r1")
    manifest = stage(tmp_path, run_id="r1", plan_rel=BC305A)
    assert manifest.rows
