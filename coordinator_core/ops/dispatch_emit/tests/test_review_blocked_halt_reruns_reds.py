"""A review_blocked halt after a fix leg names only reds remeasured on the current tree, never an absent node id."""

from __future__ import annotations

import json

import pytest

from coordinator_core.ops.dispatch_emit.ask_compose import HALT_TESTS_NOT_RUN
from coordinator_core.ops.dispatch_emit.self_correction import HALT_FIX_LABEL, HALT_REVERIFY_LABEL

from .test_ask_compose_halt_self_correction import _OWN, _OWNED, _drive, _done, _green, _labels, _red

pytestmark = [pytest.mark.pending_fix, pytest.mark.spawns_process, pytest.mark.cadence]

_WIDENED_TEST = "widened/tests/test_w.py"
_GONE = f"{_WIDENED_TEST}::test_renamed_away"
_PRE_MSG = "AssertionError: pre-fix value"
_POST_MSG = "AssertionError: post-fix value"


def _detail(node_id: str, message: str) -> dict:
    return {"node_id": node_id, "message": message}


def _reverify_calls(out: dict) -> int:
    return _labels(out).count(HALT_REVERIFY_LABEL)


def test_a_fix_leg_whose_first_reverify_returns_nothing_is_remeasured_and_a_green_remeasure_runs_no_halt():
    out = _drive(
        reverify=_red(_OWNED, failing_detail=[_detail(_OWNED, _PRE_MSG)]),
        replies={HALT_FIX_LABEL: [_done(_OWN)], HALT_REVERIFY_LABEL: [{}, {"test": _green(), "slices": []}]},
    )

    assert _labels(out) == [HALT_FIX_LABEL, HALT_REVERIFY_LABEL, HALT_REVERIFY_LABEL]
    assert out["halted"] is None


def test_a_fix_leg_never_remeasured_halts_tests_not_run_and_never_review_blocked_with_the_pre_fix_id():
    out = _drive(
        reverify=_red(_OWNED, failing_detail=[_detail(_OWNED, _PRE_MSG)]),
        replies={HALT_FIX_LABEL: [_done(_OWN)], HALT_REVERIFY_LABEL: [{}, {}]},
    )

    assert out["halted"] is not None
    assert out["halted"]["halted"] == HALT_TESTS_NOT_RUN
    assert _PRE_MSG not in json.dumps(out["halted"].get("failing"))
    assert _reverify_calls(out) == 2


def test_a_not_found_node_in_a_widened_test_file_never_reaches_the_halt():
    gone_detail = _detail(_GONE, "ERROR: not found: " + _GONE)
    red = _red(
        _OWNED, _GONE,
        failing_detail=[_detail(_OWNED, _PRE_MSG), gone_detail],
        passed_at_base=[_GONE],
    )
    out = _drive(
        reverify=red,
        replies={
            HALT_FIX_LABEL: [_done(_OWN)],
            HALT_REVERIFY_LABEL: [{"test": {**red, "failing_detail": [_detail(_OWNED, _PRE_MSG), gone_detail]}, "slices": []}],
        },
    )

    halted = out["halted"]
    assert halted["halted"] == "review_blocked"
    assert [t["node_id"] for t in halted["failing"]] == [_OWNED]
    assert _GONE not in json.dumps(halted["blocking_items"])
    assert _GONE not in json.dumps(halted["gaps"])


def test_a_red_that_reproduces_after_the_fix_halts_review_blocked_with_the_post_fix_message():
    out = _drive(
        reverify=_red(_OWNED, failing_detail=[_detail(_OWNED, _PRE_MSG)]),
        replies={
            HALT_FIX_LABEL: [_done(_OWN)],
            HALT_REVERIFY_LABEL: [
                {"test": _red(_OWNED, failing_detail=[_detail(_OWNED, _POST_MSG)]), "slices": []}
            ],
        },
    )

    halted = out["halted"]
    assert halted["halted"] == "review_blocked"
    assert [t["node_id"] for t in halted["failing"]] == [_OWNED]
    assert halted["failing"][0]["message"] == _POST_MSG
    assert _POST_MSG in json.dumps(halted["self_correction"]["gaps"])
    assert _PRE_MSG not in json.dumps(halted["self_correction"]["gaps"])


def test_a_fix_leg_that_writes_then_returns_blocked_is_still_remeasured_once_before_the_halt():
    blocked = {**_done(_OWN), "status": "BLOCKED"}
    out = _drive(
        reverify=_red(_OWNED, failing_detail=[_detail(_OWNED, _PRE_MSG)]),
        replies={HALT_FIX_LABEL: [blocked], HALT_REVERIFY_LABEL: [{"test": _green(), "slices": []}]},
    )

    assert _labels(out) == [HALT_FIX_LABEL, HALT_REVERIFY_LABEL]
    assert out["halted"] is None
