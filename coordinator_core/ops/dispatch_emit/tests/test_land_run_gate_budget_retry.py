"""A pre-commit land halt a land gate spent is retried once in the same call with a budget widened by the
gate's measured cost, when the caller's window holds it; otherwise it answers a named `budget_defect`.

Drives the real `land_run._handler`, `land_deadline.scope` and `halt_reply` on one fake clock; only
`_dispatch_mode` is replaced by legs that call `check` and advance the clock. Nothing sleeps.
"""

from __future__ import annotations

import types
from pathlib import Path

import pytest

from coordinator_core import dispatch_abandon
from coordinator_core.ops.dispatch_emit import land_deadline, land_intent, land_run

LAND_BUDGET = land_deadline.LAND_BUDGET_SECS
SCRIPT_READ_SPEND = 8.9
GATE_SPEND = 3.33
WINDOW = 120.0
SHORT_WINDOW = 12.0


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    clock = FakeClock()
    monkeypatch.setattr(land_deadline, "_now", clock)
    monkeypatch.setattr(dispatch_abandon, "time", types.SimpleNamespace(monotonic=clock))
    monkeypatch.setattr("coordinator_core.lifecycle.main_worktree_root", lambda common: tmp_path)
    monkeypatch.setattr(land_intent, "_held", None)
    monkeypatch.setattr(land_run, "_stamp_push_state", lambda root, reply: None)
    calls = []

    def go(attempt, window=WINDOW):
        def fake_mode(mode_, root, repo_root, params):
            calls.append(clock.now)
            return attempt(clock, len(calls))

        monkeypatch.setattr(land_run, "_dispatch_mode", fake_mode)
        monkeypatch.setattr(land_run.contract, "mode_of", lambda params: "product")
        token = dispatch_abandon.DEADLINE.set(None if window is None else clock() + window)
        try:
            return land_run._handler({}, tmp_path / ".git")
        finally:
            dispatch_abandon.DEADLINE.reset(token)

    go.calls = calls
    go.clock = clock
    return go


def _script_read_spends_the_budget(widened_work: float = 0.0):
    """First attempt: script_read takes 8.9s, a later leg 2s, then the next leg is refused (e7dcea).
    A later attempt spends `widened_work` on that later leg, past one plain budget."""

    def attempt(clock, n):
        land_deadline.check("land_run.script_read")
        if n == 1:
            clock.now += SCRIPT_READ_SPEND
            land_deadline.check("land_run.work")
            clock.now += 2.0
        else:
            land_deadline.check("land_run.work")
            clock.now += widened_work
        land_deadline.check("land_run.after")
        return {"committed": True, "sha": "abc"}

    return attempt


def _gate_step_breach(always: bool = False):
    """First attempt: landing_test_gate runs 3.33s past its 1s step cap and raises the step breach (ed8098)."""

    def attempt(clock, n):
        land_deadline.check(land_run.GATE_LEG)
        if n == 1 or always:
            clock.now += GATE_SPEND
            land_deadline.set_cap(land_run.GATE_LEG, 1.0)
            raise land_deadline.LandDeadlineExceeded(
                land_run.GATE_LEG, land_deadline.leg_costs(), land_deadline.BOUND_STEP, step=True, left_secs=1.0,
            )
        return {"committed": True, "sha": "abc"}

    return attempt


def test_a_later_leg_halt_script_read_spent_commits_on_the_retry(run) -> None:
    reply = run(_script_read_spends_the_budget())
    assert reply == {"committed": True, "sha": "abc"}
    assert len(run.calls) == 2


def test_a_landing_test_gate_step_breach_commits_on_the_retry(run) -> None:
    reply = run(_gate_step_breach())
    assert reply == {"committed": True, "sha": "abc"}
    assert len(run.calls) == 2


def test_the_retry_budget_is_widened_by_the_gates_measured_cost(run) -> None:
    widened = LAND_BUDGET + 2.0
    reply = run(_script_read_spends_the_budget(widened_work=widened))
    assert reply == {"committed": True, "sha": "abc"}
    assert len(run.calls) == 2


def test_the_widened_budget_is_not_unbounded(run) -> None:
    reply = run(_script_read_spends_the_budget(widened_work=LAND_BUDGET + SCRIPT_READ_SPEND + 1.0))
    assert reply["refused"] == land_deadline.REFUSED
    assert reply["error"].startswith("land-deadline: leg")
    assert len(run.calls) == 2


def test_a_short_caller_window_answers_the_named_defect_without_a_retry(run) -> None:
    reply = run(_script_read_spends_the_budget(), window=SHORT_WINDOW)
    assert reply["committed"] is False
    assert reply["refused"] == land_deadline.REFUSED
    assert reply["budget_defect"]["gate"] == "land_run.script_read"
    assert reply["error"].startswith("land-budget-defect:")
    assert len(run.calls) == 1


def test_a_short_caller_window_names_the_landing_test_gate(run) -> None:
    reply = run(_gate_step_breach(), window=SHORT_WINDOW)
    assert reply["refused"] == land_deadline.REFUSED
    assert reply["budget_defect"]["gate"] == land_run.GATE_LEG
    assert reply["error"].startswith("land-budget-defect:")
    assert len(run.calls) == 1


def test_a_gate_that_overruns_again_on_the_retry_halts_with_the_defect_after_one_retry(run) -> None:
    reply = run(_gate_step_breach(always=True))
    assert reply["refused"] == land_deadline.REFUSED
    assert reply["budget_defect"]["gate"] == land_run.GATE_LEG
    assert reply["budget_defect"]["budget_secs"] == pytest.approx(LAND_BUDGET + GATE_SPEND)
    assert len(run.calls) == 2


def test_a_halt_after_the_commit_began_is_never_retried(run, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(land_intent, "_held", ("journal", "key", {"phase": land_intent.PHASE_COMMITTING}))
    monkeypatch.setattr("coordinator_core.warm.dispatch_fence.current_dispatch", lambda: ("claim", "key"))
    reply = run(_gate_step_breach())
    assert reply["refused"] == land_deadline.REFUSED
    assert len(run.calls) == 1


def test_a_halt_no_gate_spent_is_not_retried_and_names_no_defect(run) -> None:
    def attempt(clock, n):
        land_deadline.check("land_run.script_read")
        land_deadline.check("land_run.work")
        clock.now += LAND_BUDGET + 1.0
        land_deadline.check("land_run.after")
        return {"committed": True, "sha": "abc"}

    reply = run(attempt)
    assert reply["refused"] == land_deadline.REFUSED
    assert "budget_defect" not in reply
    assert reply["error"].startswith("land-deadline: leg")
    assert len(run.calls) == 1
