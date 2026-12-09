"""A land-deadline halt carries a timed leg receipt naming the step that overran its bound."""

from __future__ import annotations

import pytest

from coordinator_core import dispatch_abandon
from coordinator_core.ops.dispatch_emit import land_deadline


class FakeClock:
    def __init__(self, now: float) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    fake = FakeClock(1000.0)
    monkeypatch.setattr(land_deadline, "_now", fake)
    return fake


def test_forced_step_overrun_is_named_with_its_delta(clock) -> None:
    with land_deadline.scope(budget_secs=10.0):
        land_deadline.check("land_run.dirty_scan")
        clock.now += 0.5
        with pytest.raises(land_deadline.LandDeadlineExceeded) as raised:
            with land_deadline.step("land_run.foreign_withheld_scan", cap_secs=2.0):
                clock.now += 2.75
                land_deadline.step_check()
    reply = land_deadline.parked_fields(raised.value)
    assert reply["overrun"]["step"] == "land_run.foreign_withheld_scan"
    assert reply["overrun"]["cap_secs"] == pytest.approx(2.0)
    assert reply["overrun"]["measured_secs"] == pytest.approx(2.75)
    assert reply["overrun"]["delta_secs"] == pytest.approx(0.75)
    assert "land_run.foreign_withheld_scan" in reply["error"] and "over by 0.75s" in reply["error"]
    row = next(r for r in reply["leg_receipt"] if r["leg"] == "land_run.foreign_withheld_scan")
    assert row["start_secs"] == pytest.approx(0.5) and row["end_secs"] == pytest.approx(3.25)
    assert row["over_by_secs"] == pytest.approx(0.75)
    assert {"process_time_ms", "spawns", "cap_secs"} <= set(row)


def test_halt_reply_carries_the_receipt_after_the_scope_unwinds(clock) -> None:
    with pytest.raises(land_deadline.LandDeadlineExceeded) as raised:
        with land_deadline.scope(budget_secs=1.0):
            land_deadline.check("land_run.slow")
            clock.now += 5.0
            land_deadline.check("land_run.later")
    reply = land_deadline.halt_reply(raised.value)
    assert reply["refused"] == land_deadline.REFUSED
    assert reply["overrun"]["step"] == "land_run.slow"
    assert reply["overrun"]["delta_secs"] is None
    assert reply["overrun"]["measured_secs"] == pytest.approx(5.0)
    assert [r["leg"] for r in reply["leg_receipt"]][-1] == "land_run.slow"
    assert "land_run.slow" in reply["error"]


def test_the_named_step_is_the_one_that_overran_not_a_cheaper_neighbour(clock) -> None:
    with pytest.raises(land_deadline.LandDeadlineExceeded) as raised:
        with land_deadline.scope(budget_secs=10.0):
            with land_deadline.step("a.fast", cap_secs=1.0):
                clock.now += 0.5
            with land_deadline.step("b.slow", cap_secs=1.0):
                clock.now += 4.0
                land_deadline.step_check()
    assert land_deadline.parked_fields(raised.value)["overrun"] == {
        "step": "b.slow", "cap_secs": pytest.approx(1.0), "measured_secs": pytest.approx(4.0),
        "delta_secs": pytest.approx(3.0),
    }


def test_a_test_gate_using_the_whole_window_leaves_reverify_its_step(clock, monkeypatch) -> None:
    monkeypatch.setattr(dispatch_abandon, "remaining", lambda: None)
    land_deadline.set_queue_wait(1.0, 30.0)
    try:
        with land_deadline.scope(budget_secs=10.0):
            land_deadline.check("land_run.integrity")
            land_deadline.check("land_run._integrity.landing_test_gate")
            with land_deadline.excepted() as gate_secs:
                assert gate_secs is not None
                clock.now += gate_secs
            with land_deadline.step(land_deadline.REVERIFY_LEG, cap_secs=5.0) as secs:
                assert secs is not None and secs >= land_deadline.REVERIFY_RESERVE_SECS - 1e-9
    finally:
        land_deadline.set_queue_wait(0.0, None)


def test_spent_by_names_the_leg_with_the_most_cpu_not_the_longest_wall(clock, monkeypatch) -> None:
    children = [0.0]
    monkeypatch.setattr(land_deadline, "_child_cpu", lambda: children[0])
    with pytest.raises(land_deadline.LandDeadlineExceeded) as raised:
        with land_deadline.scope(budget_secs=1.0):
            land_deadline.check("a.waits_on_peers")
            clock.now += 0.8
            land_deadline.check("b.spawns_a_child")
            clock.now += 0.1
            children[0] += 0.4
            clock.now += 0.2
            land_deadline.check("c.late")
    exc = raised.value
    assert exc.spent_by == "b.spawns_a_child"
    row = next(r for r in land_deadline.halt_reply(exc)["leg_receipt"] if r["leg"] == "b.spawns_a_child")
    assert row["child_cpu_ms"] == pytest.approx(400.0)
    longest_wall = max(exc.legs, key=lambda e: e["elapsed_secs"])["leg"]
    assert longest_wall == "a.waits_on_peers"


def test_each_land_attempt_is_recorded_and_never_overwrites_the_last(tmp_path) -> None:
    from coordinator_core.ops.dispatch_emit import land_leg_record

    run = "warp-attempts"
    assert land_leg_record.attempts(tmp_path, run) == {"available": False, "attempts": []}
    first = land_leg_record.write(tmp_path, run, outcome=land_leg_record.OUTCOME_HALT, leg="x", bound_by="budget",
                                  legs=[{"leg": "x", "child_cpu_ms": 1.0}])
    second = land_leg_record.write(tmp_path, run, outcome=land_leg_record.OUTCOME_HALT, leg="y", bound_by="budget",
                                   legs=[{"leg": "y", "child_cpu_ms": 2.0}])
    assert first and first == second
    found = land_leg_record.attempts(tmp_path, run)
    assert found["available"] is True
    assert [a["leg"] for a in found["attempts"]] == ["x", "y"]
    assert len({a["attempt_id"] for a in found["attempts"]}) == 2
    assert all(a["recorded_at"] for a in found["attempts"])
