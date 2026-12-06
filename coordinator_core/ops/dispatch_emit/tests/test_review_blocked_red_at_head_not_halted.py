"""A review-verify red that review.reverify reports pre_existing (red at HEAD too) never halts review_blocked or feeds the fix leg."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit.self_correction import HALT_FIX_LABEL, HALT_REVERIFY_LABEL

from .test_ask_compose_halt_self_correction import _OWN, _OWNED, _done, _drive, _labels, _red

_HEAD_RED = "other/tests/test_peer.py::test_red_at_head"


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_a_red_at_head_reported_pre_existing_runs_no_halt_and_no_fix_leg():
    out = _drive(reverify=_red(_HEAD_RED, pre_existing=[_HEAD_RED]), replies={})

    assert out["halted"] is None
    assert _labels(out) == []


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_the_same_red_not_reported_pre_existing_still_reaches_the_halt_path():
    out = _drive(
        reverify=_red(_OWNED),
        replies={HALT_FIX_LABEL: [_done(_OWN)], HALT_REVERIFY_LABEL: [{"test": _red(_OWNED), "slices": []}]},
    )

    assert out["halted"]["halted"] == "review_blocked"
    assert HALT_FIX_LABEL in _labels(out)
