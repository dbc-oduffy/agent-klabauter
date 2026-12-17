"""`wait_in_step` polls a probe inside the innermost step on the module's fake-able clock and sleep seams."""

from __future__ import annotations

import pytest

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
    sleeps: list = []

    def fake_sleep(secs: float) -> None:
        sleeps.append(secs)
        fake.now += secs

    fake.sleeps = sleeps  # type: ignore[attr-defined]
    monkeypatch.setattr(land_deadline, "_sleep", fake_sleep)
    return fake


def test_outside_a_step_the_probe_runs_once_and_its_result_returns(clock) -> None:
    calls: list = []

    def probe():
        calls.append(1)
        return None

    assert land_deadline.wait_in_step(probe) is None
    assert calls == [1]
    assert clock.sleeps == []
    assert land_deadline.wait_in_step(lambda: "v") == "v"


def test_returns_the_first_non_none_result_after_sleeping_the_interval(clock) -> None:
    results = iter([None, None, "verdict"])
    with land_deadline.scope(budget_secs=10.0):
        with land_deadline.step("s", cap_secs=5.0):
            got = land_deadline.wait_in_step(lambda: next(results), interval_secs=0.1)
    assert got == "verdict"
    assert clock.sleeps == [0.1, 0.1]


def test_returns_none_once_the_step_is_spent_and_never_sleeps_past_it(clock) -> None:
    calls: list = []

    def probe():
        calls.append(1)
        return None

    with land_deadline.scope(budget_secs=10.0):
        with land_deadline.step("s", cap_secs=0.25):
            assert land_deadline.wait_in_step(probe, interval_secs=0.1) is None
            assert land_deadline.step_remaining() == 0.0
    assert clock.sleeps == [0.1, 0.1, pytest.approx(0.05)]
    assert len(calls) == 4
