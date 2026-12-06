"""A post_land_proof owed row round-trips kind and recheck and renders a re-check line."""

from __future__ import annotations

from pathlib import Path

from coordinator_core.ops.dispatch_emit.owed_leg_queue import (
    open_owed_legs,
    render_owed_legs,
    write_owed_legs,
)

PLAN = "docs/plans/missing.md"
PROOF = {
    "id": "C5-post-land-proof",
    "reason": "post-land-proof",
    "detail": "prove on the installed build",
    "kind": "post_land_proof",
    "recheck": "python -m pytest x/test_y.py -q",
}
PLAIN = {"id": "E1", "reason": "em-performed", "detail": "wire it"}


def test_kind_and_recheck_round_trip(tmp_path: Path) -> None:
    write_owed_legs(tmp_path, "run-1", PLAN, [PROOF])
    (row,) = open_owed_legs(tmp_path)
    assert row["kind"] == "post_land_proof"
    assert row["recheck"] == "python -m pytest x/test_y.py -q"


def test_render_prints_recheck_line(tmp_path: Path) -> None:
    write_owed_legs(tmp_path, "run-1", PLAN, [PROOF])
    lines = render_owed_legs(open_owed_legs(tmp_path)).splitlines()
    assert lines[0].startswith("OWED run-1 C5-post-land-proof (post-land-proof)")
    assert lines[1].strip() == "re-check: python -m pytest x/test_y.py -q"


def test_row_without_kind_renders_as_before(tmp_path: Path) -> None:
    write_owed_legs(tmp_path, "run-1", PLAN, [PLAIN])
    (row,) = open_owed_legs(tmp_path)
    assert "kind" not in row and "recheck" not in row
    assert render_owed_legs([row]) == f"OWED run-1 E1 (em-performed) {PLAN}"
