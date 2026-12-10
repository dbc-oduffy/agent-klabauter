"""A spine writing no testable surface stages a no_test_target record, so the compose gate does not halt."""

from __future__ import annotations

from pathlib import Path

from coordinator_core.ops.dispatch_emit.ask_stage import stage
from coordinator_core.ops.dispatch_emit.tests.test_ask_stage_wave_test_targets import PLAN_REL, _repo


def test_a_spine_with_no_testable_surface_carries_a_no_test_target_record(tmp_path: Path) -> None:
    root = _repo(tmp_path, [("C1", ".gcloudignore", None)])
    m = stage(root, run_id="r1", plan_rel=PLAN_REL)
    assert m.test_targets == ()
    assert m.no_test_target and "no testable surface" in m.no_test_target["reason"]
