"""A slow earlier integrity leg cannot spend the share of the landing deadline held for reverify_on_mismatch."""

from __future__ import annotations

import pytest

from coordinator_core import dispatch_abandon
from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.ops.dispatch_emit import land_deadline

BUDGET = land_deadline.LAND_BUDGET_SECS
RESERVE = land_deadline.RESERVE_SECS
CARVE = land_deadline.REVERIFY_RESERVE_SECS
STEP = 0.25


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


@pytest.fixture
def cpu(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    fake = FakeClock(0.0)
    monkeypatch.setattr(land_deadline, "_cpu", fake)
    return fake


def _stale_inputs() -> tuple:
    return {"sha": "0" * 40}, cov.OverlayVerdict("mismatch", "stale", ("tests/test_a.py",))


def test_reserve_is_carved_out_of_the_integrity_reserve() -> None:
    assert 0 < CARVE < RESERVE
    assert cov.REVERIFY_STEP == land_deadline.REVERIFY_LEG


def test_slow_earlier_integrity_leg_still_leaves_reverify_its_reserved_time(clock, cpu, monkeypatch, tmp_path) -> None:
    seen: dict = {}

    def fake_check_verdict(root, run_id, measured, git_root):
        seen["remaining"] = land_deadline.step_remaining()
        return cov.OverlayVerdict("green", "seam", ("tests/test_a.py",))

    monkeypatch.setattr(cov, "check_verdict", fake_check_verdict)
    measured, stale = _stale_inputs()
    with land_deadline.scope():
        land_deadline.check("land_run.integrity")
        refused = None
        for _ in range(int((BUDGET + RESERVE) / STEP) + 4):
            clock.now += STEP
            cpu.now += STEP
            try:
                land_deadline.check("land_run._integrity.halted_residue")
            except land_deadline.LandDeadlineExceeded as exc:
                refused = exc
                break
        assert refused is not None and refused.bound_by == land_deadline.BOUND_BUDGET
        verdict = cov.reverify_on_mismatch(tmp_path, "run-1", measured, stale)
    assert verdict.verdict == "green"
    assert seen["remaining"] >= CARVE


def test_wall_burn_into_the_tail_refuses_other_reserved_check_and_step_but_not_reverify(clock, cpu) -> None:
    with land_deadline.scope():
        land_deadline.check("land_run.integrity")
        clock.now += BUDGET + RESERVE - CARVE + 0.25
        with pytest.raises(land_deadline.LandDeadlineExceeded):
            land_deadline.check("land_run._integrity.halted_residue")
        with pytest.raises(land_deadline.LandDeadlineExceeded) as exc:
            with land_deadline.step("land_run._integrity.other_step", 5.0):
                pass
        assert exc.value.step is True
        with land_deadline.step(land_deadline.REVERIFY_LEG, cov.REVERIFY_STEP_SECS) as secs:
            assert secs == pytest.approx(CARVE - 0.25)
            land_deadline.check("clean_overlay_verify.check_verdict")


def test_other_reserved_step_stops_short_of_the_reverify_tail(clock, cpu) -> None:
    with land_deadline.scope():
        land_deadline.check("land_run.integrity")
        with land_deadline.step("land_run._integrity.other_step", 60.0) as secs:
            assert secs == pytest.approx(BUDGET + RESERVE - CARVE)


def test_reverify_step_takes_the_whole_hard_deadline_up_to_its_cap(clock, cpu) -> None:
    with land_deadline.scope():
        land_deadline.check("land_run.integrity")
        with land_deadline.step(land_deadline.REVERIFY_LEG, 60.0) as secs:
            assert secs == pytest.approx(BUDGET + RESERVE)
        with land_deadline.step(land_deadline.REVERIFY_LEG, 2.0) as secs:
            assert secs == pytest.approx(2.0)


def test_cpu_inside_the_carve_refuses_other_legs_only(clock, cpu) -> None:
    with land_deadline.scope():
        land_deadline.check("land_run.integrity")
        cpu.now += BUDGET + RESERVE - CARVE
        with pytest.raises(land_deadline.LandDeadlineExceeded):
            land_deadline.check("land_run.commit")
        with land_deadline.step(land_deadline.REVERIFY_LEG, cov.REVERIFY_STEP_SECS):
            land_deadline.check("clean_overlay_verify.check_verdict")


def test_commit_after_reverify_exits_keeps_its_pre_carve_bound(clock, cpu) -> None:
    with land_deadline.scope():
        land_deadline.check("land_run.integrity")
        with land_deadline.step(land_deadline.REVERIFY_LEG, cov.REVERIFY_STEP_SECS):
            pass
        cpu.now += BUDGET + RESERVE - CARVE
        land_deadline.check("land_run.commit")
        cpu.now += CARVE
        with pytest.raises(land_deadline.LandDeadlineExceeded):
            land_deadline.check("land_run.commit")


def test_server_window_still_ends_the_reverify_step(clock, cpu) -> None:
    land_deadline.set_queue_wait(5.0, window_secs=5.0 + 2.0 + dispatch_abandon.REPLY_MARGIN_SECS)
    try:
        with land_deadline.scope():
            land_deadline.check("land_run.integrity")
            clock.now += 2.5
            with pytest.raises(land_deadline.LandDeadlineExceeded):
                with land_deadline.step(land_deadline.REVERIFY_LEG, cov.REVERIFY_STEP_SECS):
                    pass
    finally:
        land_deadline.set_queue_wait(0.0, None)


def test_carve_does_not_apply_under_an_outer_clamp(clock, cpu, monkeypatch) -> None:
    monkeypatch.setattr(dispatch_abandon, "remaining", lambda: 2.0 + dispatch_abandon.REPLY_MARGIN_SECS)
    with land_deadline.scope():
        land_deadline.check("land_run.integrity")
        clock.now += 1.0
        land_deadline.check("land_run._integrity.halted_residue")
