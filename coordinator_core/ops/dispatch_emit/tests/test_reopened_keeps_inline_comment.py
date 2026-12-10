from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops import requirement_register as rr


def _open_row() -> dict:
    return {rr.ROW_ID: "R2", rr.ROW_STATUS: "open"}


def test_a_reopened_status_keeps_its_inline_comment_apart() -> None:
    text = "status: shipped  # draft | sized | routed | shipped | declined | superseded\nroute: s\n"
    out = rl._reopened(text, [_open_row()])
    assert out.splitlines()[0] == "status: routed  # draft | sized | routed | shipped | declined | superseded"


def test_a_reopened_status_without_a_comment_is_bare() -> None:
    assert rl._reopened("status: shipped\n", [_open_row()]) == "status: routed\n"
