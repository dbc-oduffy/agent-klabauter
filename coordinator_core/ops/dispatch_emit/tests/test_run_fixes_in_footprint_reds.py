"""The review recovery re-measures detail-less reds, widens on in-repo scope and continues on no-progress to the cap."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit.self_correction import HALT_FIX_LABEL, HALT_REVERIFY_LABEL, SELF_CORRECTION_CAP

from .test_ask_compose_halt_self_correction import _FOREIGN, _OWN, _OWNED, _drive, _green, _labels, _red

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_NO_DETAIL = "FAILED; pytest printed no exception or assertion detail"


def _scope(*needs: str) -> dict:
    return {"status": "SCOPE", "paths": [], "reason": "needs another path", "needs_paths": list(needs)}


def _done(*paths: str) -> dict:
    return {"status": "DONE", "paths": list(paths), "reason": "ok", "needs_paths": []}


def _measured(red: dict) -> dict:
    return {"test": red, "slices": []}


def test_a_detail_less_owned_red_that_is_green_on_remeasure_runs_no_fix_leg_and_no_halt():
    out = _drive(
        reverify=_red(_OWNED, failing_detail=[{"node_id": _OWNED, "message": _NO_DETAIL}]),
        replies={HALT_REVERIFY_LABEL: [_measured(_green())], HALT_FIX_LABEL: [_done(_OWN)]},
    )

    assert HALT_FIX_LABEL not in _labels(out)
    assert HALT_REVERIFY_LABEL in _labels(out)
    assert out["halted"] is None


def test_an_in_repo_scope_reply_widens_the_footprint_and_continues_to_a_second_leg():
    out = _drive(
        reverify=_red(_OWNED),
        replies={
            HALT_FIX_LABEL: [_scope("src/other.py"), _done(_OWN, "src/other.py")],
            HALT_REVERIFY_LABEL: [_measured(_green())],
        },
    )

    assert _labels(out).count(HALT_FIX_LABEL) == 2
    assert out["halted"] is None


def test_a_protected_needs_path_still_ends_as_scope_after_one_leg():
    out = _drive(reverify=_red(_OWNED), replies={HALT_FIX_LABEL: [_scope("state/x.yaml"), _scope("state/x.yaml")]})

    assert _labels(out) == [HALT_FIX_LABEL]
    sc = out["halted"]["self_correction"]
    assert sc["status"] == "scope" and sc["needs_paths"] == ["state/x.yaml"]


def test_a_no_progress_first_round_runs_a_second_attempt_that_can_close_the_red():
    out = _drive(
        reverify=_red(_OWNED),
        replies={
            HALT_FIX_LABEL: [_done(_OWN), _done(_OWN)],
            HALT_REVERIFY_LABEL: [_measured(_red(_OWNED)), _measured(_green())],
        },
    )

    assert _labels(out).count(HALT_FIX_LABEL) == 2
    assert out["halted"] is None


def test_a_fix_leg_that_makes_no_progress_on_every_attempt_runs_the_cap_and_halts_exhausted():
    stuck = [_measured(_red(_OWNED)) for _ in range(SELF_CORRECTION_CAP)]
    out = _drive(
        reverify=_red(_OWNED),
        replies={HALT_FIX_LABEL: [_done(_OWN) for _ in range(SELF_CORRECTION_CAP)], HALT_REVERIFY_LABEL: stuck},
    )

    assert _labels(out).count(HALT_FIX_LABEL) == SELF_CORRECTION_CAP
    assert out["halted"]["halted"] == "review_blocked"
    assert out["halted"]["self_correction"]["status"] == "exhausted"


def test_a_pre_existing_out_of_footprint_red_is_not_fixed_and_does_not_halt():
    out = _drive(reverify=_red(_FOREIGN, pre_existing=[_FOREIGN]), replies={})

    assert out["calls"] == []
    assert out["halted"] is None


def test_a_fix_that_wrote_paths_but_never_got_a_landed_reverify_halts_tests_not_run():
    out = _drive(
        reverify=_red(_OWNED),
        replies={HALT_FIX_LABEL: [_done(_OWN)], HALT_REVERIFY_LABEL: []},
    )

    halted = out["halted"]
    assert halted["halted"] == "tests_not_run"
    assert [i["id"] for i in halted["blocking_items"]] == [_OWNED]
    assert halted["self_correction"]["unremeasured"] == [_OWNED]


def test_a_detail_less_red_whose_remeasure_never_lands_by_the_cap_halts_tests_not_run():
    out = _drive(
        reverify=_red(_OWNED, failing_detail=[{"node_id": _OWNED, "message": _NO_DETAIL}]),
        replies={HALT_FIX_LABEL: [_done(_OWN)], HALT_REVERIFY_LABEL: []},
    )

    assert HALT_FIX_LABEL not in _labels(out)
    assert _labels(out).count(HALT_REVERIFY_LABEL) == SELF_CORRECTION_CAP
    halted = out["halted"]
    assert halted["halted"] == "tests_not_run"
    assert [i["id"] for i in halted["blocking_items"]] == [_OWNED]
    assert halted["self_correction"]["remeasure"] == [_OWNED]
