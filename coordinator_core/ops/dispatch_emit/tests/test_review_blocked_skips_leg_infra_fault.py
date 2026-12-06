"""A red the review leg lists under `leg_infra_fault` (it passed in place) never halts review_blocked or feeds the fix leg."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit.self_correction import HALT_FIX_LABEL, HALT_REVERIFY_LABEL

from .test_ask_compose_halt_self_correction import _OWN, _OWNED, _done, _drive, _labels, _red

_OTHER = "pkg/tests/test_mod.py::test_b"


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_a_red_listed_as_leg_infra_fault_runs_no_halt_and_no_fix_leg():
    out = _drive(reverify=_red(_OWNED, leg_infra_fault=[_OWNED]), replies={})

    assert out["halted"] is None
    assert _labels(out) == []


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_a_leg_infra_fault_record_form_is_filtered_too():
    out = _drive(reverify=_red(_OWNED, leg_infra_fault=[{"node_id": _OWNED}]), replies={})

    assert out["halted"] is None
    assert _labels(out) == []


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_a_red_beside_a_leg_infra_fault_still_halts_with_only_the_real_red():
    out = _drive(
        reverify=_red(_OWNED, _OTHER, leg_infra_fault=[_OWNED]),
        replies={HALT_FIX_LABEL: [_done(_OWN)], HALT_REVERIFY_LABEL: [{"test": _red(_OTHER), "slices": []}]},
    )

    assert out["halted"]["halted"] == "review_blocked"
    assert [t["node_id"] for t in out["halted"]["failing"]] == [_OTHER]
    assert _OWNED not in out["calls"][0]["prompt"]


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_the_same_red_without_leg_infra_fault_still_halts():
    out = _drive(
        reverify=_red(_OWNED),
        replies={HALT_FIX_LABEL: [_done(_OWN)], HALT_REVERIFY_LABEL: [{"test": _red(_OWNED), "slices": []}]},
    )

    assert out["halted"]["halted"] == "review_blocked"
    assert HALT_FIX_LABEL in _labels(out)
