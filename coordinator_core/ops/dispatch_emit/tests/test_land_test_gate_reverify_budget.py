"""A landing whose test gate spends its whole window still has reverify_on_mismatch's time: the gate runs
under `land_deadline.excepted()` and never draws down the reverify step's budget, with or without an outer
clamp; a reverify parked for want of a verdict is resumed by the next landing from the verdict file without
the gate or the overlay running again."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from coordinator_core import dispatch_abandon
from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.ops.dispatch_emit import land_deadline, land_run

BUDGET = land_deadline.LAND_BUDGET_SECS
RESERVE = land_deadline.RESERVE_SECS
GATE_LEG = "land_run._integrity.landing_test_gate"


class FakeClock:
    def __init__(self, now: float) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    fake = FakeClock(1000.0)
    monkeypatch.setattr(land_deadline, "_now", fake)

    def fake_sleep(secs: float) -> None:
        fake.now += secs

    monkeypatch.setattr(land_deadline, "_sleep", fake_sleep)
    return fake


@pytest.fixture
def cpu(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    fake = FakeClock(0.0)
    monkeypatch.setattr(land_deadline, "_cpu", fake)
    return fake


def _stale() -> tuple:
    return {"sha": "0" * 40}, cov.OverlayVerdict("mismatch", "stale", ("tests/test_a.py",))


def _run_gate(clock: FakeClock, secs: float) -> None:
    """The landing's own gate call shape: checked as a leg, then the test run excepted from the budget."""
    land_deadline.check(GATE_LEG)
    with land_deadline.excepted():
        clock.now += secs


def test_gate_using_the_full_window_leaves_reverify_its_step(clock, cpu, monkeypatch, tmp_path) -> None:
    seen: dict = {}

    def fake_check_verdict(root, run_id, measured, git_root):
        seen["remaining"] = land_deadline.step_remaining()
        return cov.OverlayVerdict("green", "seam", ("tests/test_a.py",))

    monkeypatch.setattr(cov, "check_verdict", fake_check_verdict)
    measured, stale = _stale()
    with land_deadline.scope():
        land_deadline.check("land_run.integrity")
        _run_gate(clock, BUDGET + RESERVE + 5.0)
        verdict = cov.reverify_on_mismatch(tmp_path, "run-1", measured, stale)
        land_deadline.check("land_run.commit")
    assert verdict.verdict == "green"
    assert seen["remaining"] > 0.5


def test_gate_under_an_outer_clamp_leaves_reverify_the_held_back_tail(clock, cpu, monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(dispatch_abandon, "remaining", lambda: 20.0 + dispatch_abandon.REPLY_MARGIN_SECS)
    seen: dict = {}

    def fake_check_verdict(root, run_id, measured, git_root):
        seen["remaining"] = land_deadline.step_remaining()
        return cov.OverlayVerdict("green", "seam", ("tests/test_a.py",))

    monkeypatch.setattr(cov, "check_verdict", fake_check_verdict)
    measured, stale = _stale()
    with land_deadline.scope():
        land_deadline.check("land_run.integrity")
        land_deadline.check(GATE_LEG)
        with land_deadline.excepted() as window:
            assert window is not None
            clock.now += window
        verdict = cov.reverify_on_mismatch(tmp_path, "run-1", measured, stale)
    assert verdict.verdict == "green"
    assert seen["remaining"] >= land_deadline.REVERIFY_RESERVE_SECS - 0.01


def test_gate_time_is_not_charged_to_the_budget_a_later_leg_checks(clock, cpu) -> None:
    with land_deadline.scope():
        land_deadline.check("land_run.script_read")
        _run_gate(clock, BUDGET * 3)
        clock.now += 1.0
        land_deadline.check("peer_hunk_gate.co_declared_peer_holds")


def test_parked_reverify_is_resumed_from_its_verdict_file_without_rerunning_the_gate(
    clock, cpu, monkeypatch, tmp_path
) -> None:
    gate_runs = {"n": 0}
    spawns = {"n": 0}
    verdicts: list = []

    def fake_check_verdict(root, run_id, measured, git_root):
        return verdicts[-1] if verdicts else cov.OverlayVerdict("mismatch", "stale", ("tests/test_a.py",))

    def fake_spawn(*_a, **_k):
        spawns["n"] += 1
        return True

    monkeypatch.setattr(cov, "check_verdict", fake_check_verdict)
    monkeypatch.setattr(cov, "_claim_inflight", lambda root, run_id: True)
    measured, stale = _stale()

    with land_deadline.scope():
        land_deadline.check("land_run.integrity")
        gate_runs["n"] += 1
        _run_gate(clock, BUDGET + RESERVE + 5.0)
        with pytest.raises(land_deadline.LandDeadlineExceeded) as parked:
            cov.reverify_on_mismatch(tmp_path, "run-1", measured, stale, spawn=fake_spawn)
    assert parked.value.step is True and parked.value.leg == cov.REVERIFY_STEP
    assert spawns["n"] == 1

    verdicts.append(cov.OverlayVerdict("green", "child", ("tests/test_a.py",)))
    with land_deadline.scope():
        land_deadline.check("land_run.integrity")
        resumed = cov.reverify_on_mismatch(tmp_path, "run-1", measured, stale, spawn=fake_spawn)
    assert resumed.verdict == "green"
    assert spawns["n"] == 1
    assert gate_runs["n"] == 1


def test_landing_gate_call_sits_inside_the_excepted_block() -> None:
    source = Path(land_run.__file__).read_text(encoding="utf-8")
    block = re.search(
        r'land_deadline\.check\("land_run\._integrity\.landing_test_gate"\)\n(?:.*\n)*?\s+with land_deadline\.excepted\(\)(?: as \w+)?:\n'
        r'(?P<body>(?:\s{8,}.*\n)+)',
        source,
    )
    assert block is not None
    assert "li.landing_test_gate(" in block.group("body")
    assert "clean_overlay_verify.reverify_on_mismatch" not in block.group("body")
