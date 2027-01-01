"""A review_blocked halt after a fix leg names only reds remeasured on the current tree, never an absent node id."""

from __future__ import annotations

import json

import pytest

from coordinator_core.ops.dispatch_emit.ask_compose import HALT_TESTS_NOT_RUN
from coordinator_core.ops.dispatch_emit.self_correction import HALT_FIX_LABEL, HALT_REVERIFY_LABEL

from . import test_ask_compose_halt_self_correction as _harness
from .test_ask_compose_halt_self_correction import _OWN, _OWN_TEST, _OWNED, _drive, _done, _green, _labels, _red

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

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


_NO_DETAIL = "FAILED; pytest printed no exception or assertion detail\n= short test summary info ="


@pytest.mark.parametrize("message", ["", _NO_DETAIL], ids=["empty", "pytest-printed-none"])
@pytest.mark.parametrize("still_red", [False, True], ids=["green", "red"])
def test_a_red_without_a_message_is_measured_again_before_any_fix_leg(message, still_red):
    again = _red(_OWNED, failing_detail=[_detail(_OWNED, _POST_MSG)]) if still_red else _green()
    out = _drive(
        reverify=_red(_OWNED, failing_detail=[_detail(_OWNED, message)]),
        replies={
            HALT_FIX_LABEL: [_done(_OWN)],
            HALT_REVERIFY_LABEL: [{"test": again, "slices": []}, {"test": _green(), "slices": []}],
        },
    )

    after = [HALT_FIX_LABEL, HALT_REVERIFY_LABEL] if still_red else []
    assert _labels(out) == [HALT_REVERIFY_LABEL, *after]
    assert out["halted"] is None


def _gone_red(node_id: str, **kw) -> dict:
    return _red(node_id, failing_detail=[_detail(node_id, "ERROR: not found: " + node_id)], **kw)


def test_a_red_whose_test_the_fix_leg_removed_is_unmeasured_and_halts_tests_not_run():
    out = _drive(
        reverify=_red(_OWNED),
        replies={HALT_FIX_LABEL: [_done(_OWN)], HALT_REVERIFY_LABEL: [{"test": _gone_red(_OWNED), "slices": []}] * 3},
    )

    assert out["halted"] is not None
    assert out["halted"]["halted"] == HALT_TESTS_NOT_RUN
    assert [i["id"] for i in out["halted"]["blocking_items"]] == [_OWNED]


_FORMS = [_OWNED, _OWNED.replace("/", "\\")]


@pytest.mark.parametrize("gone", _FORMS, ids=["gone-posix", "gone-windows"])
@pytest.mark.parametrize("red", _FORMS, ids=["red-posix", "red-windows"])
def test_a_removed_red_halts_whichever_path_separator_either_report_used(red, gone):
    out = _drive(
        reverify=_red(red),
        replies={HALT_FIX_LABEL: [_done(_OWN)], HALT_REVERIFY_LABEL: [{"test": _gone_red(gone), "slices": []}] * 3},
    )

    assert out["halted"] is not None
    assert out["halted"]["halted"] == HALT_TESTS_NOT_RUN
    assert [i["id"] for i in out["halted"]["blocking_items"]] == [_OWNED]


@pytest.mark.parametrize("later", _FORMS, ids=["later-posix", "later-windows"])
@pytest.mark.parametrize("prior", _FORMS, ids=["prior-posix", "prior-windows"])
def test_a_carried_pre_existing_red_never_halts_whichever_path_separator_either_report_used(prior, later):
    out = _drive(
        reverify=_red(f"{_OWN_TEST}::test_z", prior, pre_existing=[prior]),
        replies={HALT_FIX_LABEL: [_done(_OWN)] * 3, HALT_REVERIFY_LABEL: [{"test": _red(later), "slices": []}] * 3},
    )

    assert _labels(out)[:2] == [HALT_FIX_LABEL, HALT_REVERIFY_LABEL]
    assert out["halted"] is None


def test_a_missing_node_with_nothing_else_measured_halts_tests_not_run_without_a_fix_leg():
    out = _drive(reverify=_gone_red(_OWNED, tests_run=0), replies={HALT_REVERIFY_LABEL: [{"test": _gone_red(_OWNED, tests_run=0), "slices": []}] * 2})

    assert HALT_FIX_LABEL not in _labels(out)
    assert out["halted"] is not None
    assert out["halted"]["halted"] == HALT_TESTS_NOT_RUN


def test_a_missing_node_never_red_in_this_run_beside_measured_greens_does_not_halt():
    out = _drive(reverify=_gone_red(_OWNED, tests_run=3), replies={})

    assert out["calls"] == []
    assert out["halted"] is None


@pytest.mark.parametrize("after,noted", [(_green(), True), (_red(_OWNED), False)])
def test_a_fix_leg_blocked_on_reds_it_closed_reports_its_reason_and_one_left_red_halts(monkeypatch, after, noted):
    monkeypatch.setattr(
        _harness, "_HARNESS", _harness._HARNESS.replace("wave: _reviewWave }", "wave: _reviewWave, em_followups: _emFollowups }")
    )
    out = _drive(
        reverify=_red(_OWNED),
        replies={
            HALT_FIX_LABEL: [{**_done(_OWN), "status": "BLOCKED", "reason": "the other box must rerun this"}],
            HALT_REVERIFY_LABEL: [{"test": after, "slices": []}],
        },
    )

    assert (out["halted"] is None) is noted
    assert ["the other box must rerun this" in f["line"] for f in out["em_followups"]] == ([True] if noted else [])
    if not noted:
        assert out["halted"]["self_correction"]["status"] == "blocked"
