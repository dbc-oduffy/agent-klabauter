"""A land-deadline halt whose budget a land gate spent answers a named `budget_defect`; any other halt keeps the generic reply."""

from __future__ import annotations

import types

import pytest

from coordinator_core import dispatch_abandon
from coordinator_core.ops.dispatch_emit import land_deadline

GATE = "land_run._integrity.landing_test_gate"


class FakeClock:
    def __init__(self, now: float) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    fake = FakeClock(1000.0)
    monkeypatch.setattr(land_deadline, "_now", fake)
    monkeypatch.setattr(dispatch_abandon, "time", types.SimpleNamespace(monotonic=fake))
    return fake


def _gate_step_breach(clock: FakeClock) -> land_deadline.LandDeadlineExceeded:
    with pytest.raises(land_deadline.LandDeadlineExceeded) as raised:
        with land_deadline.scope(budget_secs=10.0):
            land_deadline.check("land_run.script_read")
            with land_deadline.step(GATE, cap_secs=3.0):
                clock.now += 3.33
                land_deadline.step_check()
    return raised.value


def _spent_by_leg(clock: FakeClock, leg: str) -> land_deadline.LandDeadlineExceeded:
    with pytest.raises(land_deadline.LandDeadlineExceeded) as raised:
        with land_deadline.scope(budget_secs=1.0):
            land_deadline.check(leg)
            clock.now += 5.0
            land_deadline.check("land_run.later")
    return raised.value


@pytest.mark.parametrize(
    "leg",
    ["land_run.script_read", "land_run.script_read.parse", "land_run.integrity", "land_run._integrity.since_base", GATE],
)
def test_is_gate_leg_matches_each_gate_and_its_sub_legs(leg: str) -> None:
    assert land_deadline.is_gate_leg(leg)


@pytest.mark.parametrize("leg", ["land_run.commit", "land_run.dirty_scan", "land_run.script_reader", "land_run.integrity_x", ""])
def test_is_gate_leg_refuses_every_other_leg(leg: str) -> None:
    assert not land_deadline.is_gate_leg(leg)


def test_a_gate_step_breach_names_the_gate_in_halt_reply_and_parked_fields(clock) -> None:
    exc = _gate_step_breach(clock)
    for reply in (land_deadline.halt_reply(exc), land_deadline.parked_fields(exc)):
        assert reply["budget_defect"]["gate"] == GATE
        assert reply["budget_defect"]["measured_secs"] == pytest.approx(3.33)
        assert reply["budget_defect"]["budget_secs"] == land_deadline.LAND_BUDGET_SECS
        assert reply["budget_defect"]["caller_left_secs"] is None
        assert reply["error"].startswith(f"land-budget-defect: gate {GATE} consumed 3.33s of the 10s land budget")
        assert "caller window left unbounded" in reply["error"]
    assert land_deadline.halt_reply(exc)["refused"] == land_deadline.REFUSED


def test_a_halt_spent_by_script_read_names_it_and_the_caller_window(clock) -> None:
    clock.now = 1000.0
    dispatch_abandon.DEADLINE.set(clock.now + 20.0)
    try:
        reply = land_deadline.halt_reply(_spent_by_leg(clock, "land_run.script_read"))
    finally:
        dispatch_abandon.DEADLINE.set(None)
    assert reply["refused"] == land_deadline.REFUSED
    assert reply["budget_defect"]["gate"] == "land_run.script_read"
    assert reply["budget_defect"]["caller_left_secs"] == pytest.approx(15.0)
    assert reply["error"].startswith("land-budget-defect: gate land_run.script_read consumed 5.00s")
    assert "(caller window left 15.00s)" in reply["error"]
    assert "land-deadline: leg land_run.later did not start" in reply["error"]


def test_a_halt_spent_by_a_non_gate_leg_keeps_the_generic_reply(clock) -> None:
    exc = _spent_by_leg(clock, "land_run.dirty_scan")
    reply = land_deadline.halt_reply(exc)
    assert "budget_defect" not in reply
    assert reply["error"].startswith("land-deadline: leg land_run.later did not start")
    assert land_deadline.budget_defect(exc) is None
    assert reply["refused"] == land_deadline.REFUSED


def test_a_non_gate_step_breach_keeps_the_generic_parked_reply(clock) -> None:
    with pytest.raises(land_deadline.LandDeadlineExceeded) as raised:
        with land_deadline.scope(budget_secs=10.0):
            with land_deadline.step("land_run.foreign_withheld_scan", cap_secs=1.0):
                clock.now += 2.0
                land_deadline.step_check()
    reply = land_deadline.parked_fields(raised.value)
    assert "budget_defect" not in reply
    assert reply["error"].startswith("land-deadline: step land_run.foreign_withheld_scan")


def test_a_halt_with_no_started_leg_has_no_defect() -> None:
    assert land_deadline.budget_defect(land_deadline.LandDeadlineExceeded("land_run.script_read")) is None


def _reverify_park(clock: FakeClock) -> land_deadline.LandDeadlineExceeded:
    """Small gates spend ~1.2s of the 10s budget, then the reverify step parks on its own cap."""
    with pytest.raises(land_deadline.LandDeadlineExceeded) as raised:
        with land_deadline.scope(budget_secs=10.0):
            land_deadline.check("land_run.script_read")
            clock.now += 0.40
            with land_deadline.step(GATE, cap_secs=3.0):
                clock.now += 0.78
            with land_deadline.step(land_deadline.REVERIFY_LEG, cap_secs=0.5):
                clock.now += 0.6
                land_deadline.step_check()
    return raised.value


def test_a_reverify_step_park_after_small_gates_carries_no_budget_defect(clock) -> None:
    exc = _reverify_park(clock)
    assert exc.leg == land_deadline.REVERIFY_LEG and exc.step and exc.bound_by == land_deadline.BOUND_STEP
    assert land_deadline.budget_defect(exc) is None
    for reply in (land_deadline.halt_reply(exc), land_deadline.parked_fields(exc)):
        assert "budget_defect" not in reply
        assert not reply["error"].startswith("land-budget-defect")


def test_a_reverify_step_breach_names_the_overlay_wait_not_an_earlier_leg() -> None:
    """Example-Game-Repo 367ea1: the reverify step waited 8s on the detached overlay; the reply blamed a 0.47s gate leg."""
    exc = land_deadline.LandDeadlineExceeded(
        land_deadline.REVERIFY_LEG, [{"leg": "peer_hunk_gate.holds_resolve", "elapsed_secs": 0.47}],
        land_deadline.BOUND_STEP, step=True, left_secs=8.0,
    )
    reply = land_deadline.parked_fields(exc)
    assert reply["waiting_on"] == "overlay" and reply["parked"] is True
    assert "overlay" in reply["error"] and "holds_resolve" not in reply["error"]
