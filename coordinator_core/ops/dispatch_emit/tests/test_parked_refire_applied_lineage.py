"""A parked halt resumes at plan_review: the refire continues the lineage and never reads as a full pass."""
from __future__ import annotations

from coordinator_core.ops.dispatch_emit.ask_contract import HALT_PARKED
from coordinator_core.ops.dispatch_emit.halt_refire import refire_applied
from coordinator_core.ops.dispatch_emit.phase_ledger import (
    HALT_PHASE,
    PHASES,
    invalidated,
    past_plan_gate,
)


def test_parked_maps_to_plan_review() -> None:
    assert HALT_PHASE[HALT_PARKED] == "plan_review"


def test_refire_applied_names_the_phase_not_a_full_pass() -> None:
    (line,) = refire_applied("run-1", HALT_PARKED, HALT_PHASE.get(HALT_PARKED))
    assert "full pass" not in line
    assert line.endswith("at phase plan_review")


def test_invalidated_keeps_gate_size_and_plan() -> None:
    inv = invalidated(HALT_PARKED)
    assert {"gate", "size", "plan"}.isdisjoint(inv)
    assert inv == frozenset(PHASES[PHASES.index("plan_review"):])


def test_past_plan_gate_stays_false() -> None:
    assert past_plan_gate(HALT_PARKED) is False


def test_an_unlisted_kind_still_invalidates_every_phase() -> None:
    assert invalidated("no-such-halt") == frozenset(PHASES)
    assert "full pass" in refire_applied("run-1", "no-such-halt", HALT_PHASE.get("no-such-halt"))[0]
