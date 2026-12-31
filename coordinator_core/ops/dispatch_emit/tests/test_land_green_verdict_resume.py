"""A landing whose green test gate overran its yielded seconds parks with a green-verdict receipt; the next landing consumes it without running the gate."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from coordinator_core import dispatch_abandon
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import land_deadline, land_run, land_resume
from coordinator_core.ops.dispatch_emit import landing_integrity as li
from coordinator_core.warm import breadcrumb

RUN = "warp-2026-12-08-green-gate-aaaaaa-20261208T000000-bbbbbb"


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
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv(breadcrumb.RUNTIME_BASE_ENV, str(tmp_path / "rt"))
    root = tmp_path / "repo"
    root.mkdir()
    for args in (("init", "-q"), ("add", "-A"), ("commit", "-q", "--allow-empty", "-m", "base")):
        git_setup.run(
            ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
            check=True, capture_output=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    land_run._GATE_DONE.clear()
    yield root
    land_run._GATE_DONE.clear()


def _integrity(root: Path) -> list:
    return land_run._integrity(root, {"run_id": RUN}, [], [], None, RUN, None)


def _slow_green_gate(clock: FakeClock, secs: float, calls: list):
    def gate(root, params, run_id, live, collect_unrun=False):
        calls.append(run_id)
        clock.now += secs
        return li.GateFindings(), "pass"

    return gate


def test_green_gate_past_its_yield_parks_with_a_receipt_and_the_next_landing_skips_the_gate(
    clock, repo, monkeypatch
) -> None:
    monkeypatch.setattr(dispatch_abandon, "remaining", lambda: 20.0 + dispatch_abandon.REPLY_MARGIN_SECS)
    calls: list = []
    monkeypatch.setattr(li, "landing_test_gate", _slow_green_gate(clock, 19.5, calls))
    params = {"run_id": RUN}
    with land_deadline.scope():
        land_deadline.check("land_run.integrity")
        with pytest.raises(land_deadline.LandDeadlineExceeded) as parked:
            _integrity(repo)
    assert calls == [RUN]
    assert parked.value.step is True and parked.value.leg == land_run.GATE_LEG
    fields = land_deadline.parked_fields(parked.value)
    assert fields["overrun"]["step"] == land_run.GATE_LEG
    assert fields["overrun"]["delta_secs"] == pytest.approx(19.5 - (20.0 - land_deadline.REVERIFY_RESERVE_SECS))
    receipt = land_run._GATE_DONE[RUN]["receipt"]
    assert receipt["gate"] == "landing_test_gate" and receipt["check"] == "pass"
    assert receipt["head"] and "measured_rev" in receipt and "nodes" in receipt

    assert land_run._queue_for_resume("product", repo, params, parked.value) is True
    assert land_run._GATE_DONE == {}
    monkeypatch.setattr(li, "landing_test_gate", _slow_green_gate(clock, 99.0, calls))
    monkeypatch.setattr(dispatch_abandon, "remaining", lambda: None)
    with land_deadline.scope():
        land_deadline.check("land_run.integrity")
        findings = _integrity(repo)
    assert calls == [RUN]
    assert not findings
    assert land_run._GATE_DONE[RUN]["receipt"] == receipt


def test_a_changed_head_or_landing_runs_the_gate_again(clock, repo, monkeypatch) -> None:
    monkeypatch.setattr(dispatch_abandon, "remaining", lambda: 20.0 + dispatch_abandon.REPLY_MARGIN_SECS)
    calls: list = []
    monkeypatch.setattr(li, "landing_test_gate", _slow_green_gate(clock, 19.5, calls))
    with land_deadline.scope():
        land_deadline.check("land_run.integrity")
        with pytest.raises(land_deadline.LandDeadlineExceeded) as parked:
            _integrity(repo)
    assert land_run._queue_for_resume("product", repo, {"run_id": RUN}, parked.value) is True
    git_setup.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "moved"],
        check=True, capture_output=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    monkeypatch.setattr(dispatch_abandon, "remaining", lambda: None)
    with land_deadline.scope():
        land_deadline.check("land_run.integrity")
        _integrity(repo)
    assert calls == [RUN, RUN]


def test_a_green_gate_inside_its_yield_does_not_park(clock, repo, monkeypatch) -> None:
    monkeypatch.setattr(dispatch_abandon, "remaining", lambda: 20.0 + dispatch_abandon.REPLY_MARGIN_SECS)
    calls: list = []
    monkeypatch.setattr(li, "landing_test_gate", _slow_green_gate(clock, 3.0, calls))
    with land_deadline.scope():
        land_deadline.check("land_run.integrity")
        assert not _integrity(repo)
    assert calls == [RUN]


def test_a_red_gate_past_its_yield_does_not_park_or_leave_a_receipt(clock, repo, monkeypatch) -> None:
    monkeypatch.setattr(dispatch_abandon, "remaining", lambda: 20.0 + dispatch_abandon.REPLY_MARGIN_SECS)

    def red_gate(root, params, run_id, live, collect_unrun=False):
        clock.now += 19.5
        return li.GateFindings([li.Finding("a.py", li.TARGETED_TESTS_FAILED, "red")]), "failed"

    monkeypatch.setattr(li, "landing_test_gate", red_gate)
    with land_deadline.scope():
        land_deadline.check("land_run.integrity")
        findings = _integrity(repo)
    assert [f.reason for f in findings] == [li.TARGETED_TESTS_FAILED]
    assert land_run._GATE_DONE == {}
