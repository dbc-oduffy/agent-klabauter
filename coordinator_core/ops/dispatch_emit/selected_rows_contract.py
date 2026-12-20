"""Constants and param contract of the selected-rows stage op `dispatch.stage_selected_rows`."""
from __future__ import annotations

from coordinator_core.ops.dispatch_emit.ask_contract import HALT_PARKED

OP_STAGE_SELECTED_ROWS = "dispatch.stage_selected_rows"
#: Fire outcome of an intentional plan park; the same literal as the halt kind.
OUTCOME_PARKED = HALT_PARKED
#: Receipt key carrying the write fence (the selected rows' declared writes).
FENCE_KEY = "selected_rows_fence"
#: Refusal code for a landing outside the selected rows' declared writes.
REFUSED_OUTSIDE_SELECTED_ROWS = "outside-selected-rows"

#: (name, type, required) of each op param.
PARAMS = (
    ("run_id", "str", True),
    ("plan_path", "str", False),
    ("rows", "str_list", True),
    ("exact_tests", "str_list", False),
)
