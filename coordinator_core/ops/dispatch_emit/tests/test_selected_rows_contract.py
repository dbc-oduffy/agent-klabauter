"""Pins the selected-rows contract constants."""
from __future__ import annotations

from coordinator_core.ops.dispatch_emit import selected_rows_contract as c
from coordinator_core.ops.dispatch_emit.ask_contract import HALT_PARKED


def test_constants() -> None:
    assert c.OP_STAGE_SELECTED_ROWS == "dispatch.stage_selected_rows"
    assert c.OUTCOME_PARKED == "parked" == HALT_PARKED
    assert c.FENCE_KEY == "selected_rows_fence"
    assert c.REFUSED_OUTSIDE_SELECTED_ROWS == "outside-selected-rows"


def test_params() -> None:
    assert c.PARAMS == (
        ("run_id", "str", True), ("plan_path", "str", False), ("rows", "str_list", True),
        ("exact_tests", "str_list", False),
    )
