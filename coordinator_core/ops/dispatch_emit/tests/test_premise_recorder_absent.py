"""A premise row never goes PARTIAL for a recorder it was not given."""
from __future__ import annotations

from coordinator_core.ops.dispatch_emit import premise_gate as pg


def test_premise_brief_line_finishes_done_when_the_recorder_is_not_exposed() -> None:
    line = pg.PREMISE_RECORD_BRIEF_LINE
    assert "not exposed" in line and "finish DONE" in line
    assert "\n" not in line
