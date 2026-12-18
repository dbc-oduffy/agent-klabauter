"""A warp run driven as a child workflow of an outer ask's fire is matched to that fire, so its exit proves the driver dead."""
from __future__ import annotations

from coordinator_core.ops.dispatch_emit.halted_run import fire_record_matches_run

WARP = "warp-2026-12-17-code-outline-content-refresh-e0a2a6-20261217T234446-3ebd0d"
RECORD = {
    "run_id": "ask-20261217T234315-e0a2a6",
    "script_path": "/r/scratch/warp/ask-20261217T234315-e0a2a6.workflow.mjs",
    "child_workflows": [f"/r/scratch/warp/{WARP}.workflow.mjs", "C:\\r\\scratch\\warp\\other-run.workflow.mjs"],
}


def test_a_child_workflow_run_matches_its_parent_fire():
    assert fire_record_matches_run(RECORD, WARP)
    assert fire_record_matches_run(RECORD, "other-run")
    assert fire_record_matches_run(RECORD, "ask-20261217T234315-e0a2a6")


def test_an_unrelated_run_does_not_match():
    assert not fire_record_matches_run(RECORD, "warp-unrelated")
    assert not fire_record_matches_run({**RECORD, "child_workflows": "not-a-list"}, WARP)
