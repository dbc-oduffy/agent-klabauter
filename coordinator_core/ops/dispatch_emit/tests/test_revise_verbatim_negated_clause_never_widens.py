"""workflow.revise: a PM verbatim's negated clause ("do not edit X", "X is not a write") never widens a
run's footprint; the un-negated part of the same verbatim still does."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit.tests.test_revise_note_never_widens import OUTSIDE, RUN, _make, _spine_ids

OTHER = "pkg/other.py"


@pytest.mark.parametrize("verbatim", [
    f"do not edit {OUTSIDE}",
    f"Do not add {OUTSIDE} to test_targets.",
    f"{OUTSIDE} is not a write",
    f"never modify {OUTSIDE}; leave it alone",
])
def test_a_negated_verbatim_clause_widens_nothing(tmp_path: Path, verbatim: str) -> None:
    repo = _make(tmp_path)
    reply = rl._handler({"run_id": RUN, "verbatim": verbatim}, repo)
    assert "footprint_widened" not in reply
    assert _spine_ids(repo) == ["C1"]


def test_the_unnegated_part_of_a_verbatim_still_widens(tmp_path: Path) -> None:
    repo = _make(tmp_path)
    (repo / OTHER).write_text("x = 1\n", encoding="utf-8")
    reply = rl._handler({"run_id": RUN, "verbatim": f"fix {OUTSIDE} but do not edit {OTHER}"}, repo)
    assert [p for w in reply["footprint_widened"] for p in w["paths"]] == [OUTSIDE]
