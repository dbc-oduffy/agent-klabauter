"""A budget or step land-deadline overrun on a reviewed product landing is flagged and still commits.

Driven through the `dispatch.land_run` handler (the op entry) over the benchmark landing fixture. The
overrun is raised right after the test gate records its green receipt, which is where the gate step
raises it in production. A dispatcher clamp or an unreviewed run keeps the halt.
"""

from __future__ import annotations

from contextlib import ExitStack

import pytest

from coordinator_core.benchmarks import land_run_slow_disk_profile as prof
from coordinator_core.ops.dispatch_emit import land_deadline, land_intent, land_run, run_token
from coordinator_core.ops.dispatch_emit.tests._review_fixture import reviewed
from coordinator_core.warm import dispatch_ack, dispatch_fence

KEY = "321-655"


@pytest.fixture
def landing(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SESSION_ID", prof.SELF)
    monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.setenv("COORDINATOR_INVOCATION_ORIGIN", "benchmark")
    monkeypatch.setattr(land_run, "_launch_close_job", lambda *a, **k: True)
    claim_dir = tmp_path / "svc" / "dispatch-claims"
    claim_dir.mkdir(parents=True)
    dispatch_fence.hold(str(claim_dir), KEY)
    assert dispatch_ack.journal_dir_beside(claim_dir)
    with ExitStack() as stack:
        root, base = prof.build_land_fixture(tmp_path / "fx", mode="clean", tracked=5, chain=2, stack=stack)
        try:
            yield root, base
        finally:
            dispatch_fence.release()
            land_intent._held = None


def _fire(root, base) -> dict:
    token = run_token.mint(root, prof.RUN_ID, prof.SCRIPT, session_id=prof.SELF)
    review = {**reviewed(), "prep": {"run_base_sha": base}}
    return land_run._handler(
        {"script_path": prof.SCRIPT, "incomplete_chunks": [], "inline_review": review,
         "session_id": prof.SELF, "run_id": prof.RUN_ID, "run_token": token},
        repo_root=root / ".git",
    )


def _head(root) -> str:
    return prof._git(["rev-parse", "HEAD"], root).strip()


def _overrun_after_green_gate(monkeypatch, bound_by: str, *, times: int = 1) -> list:
    """The gate records green, then its step overruns `bound_by` the first `times` calls."""
    real = land_run._checkpoint_gate
    seen: list = []

    def checkpoint(*a, **k):
        recorded = real(*a, **k)
        if recorded and len(seen) < times:
            seen.append(bound_by)
            raise land_deadline.LandDeadlineExceeded(
                land_run.GATE_LEG, [], bound_by, step=bound_by == land_deadline.BOUND_STEP,
            )
        return recorded

    monkeypatch.setattr(land_run, "_checkpoint_gate", checkpoint)
    return seen


@pytest.mark.parametrize("bound_by", [land_deadline.BOUND_STEP, land_deadline.BOUND_BUDGET])
def test_a_reviewed_budget_or_step_overrun_commits_and_is_flagged(landing, monkeypatch, bound_by):
    root, base = landing
    before = _head(root)
    seen = _overrun_after_green_gate(monkeypatch, bound_by)

    reply = _fire(root, base)

    assert seen == [bound_by]
    assert reply["committed"] is True and _head(root) != before, reply
    assert reply["land_deadline_overrun"]["leg"] == land_run.GATE_LEG
    assert reply["land_deadline_overrun"]["bound_by"] == bound_by
    assert "spent_by" in reply["land_deadline_overrun"]
    assert "parked" not in reply and reply.get("refused") is None


def test_the_flag_is_recorded_once_a_second_overrun_halts(landing, monkeypatch):
    root, base = landing
    before = _head(root)
    _overrun_after_green_gate(monkeypatch, land_deadline.BOUND_BUDGET, times=2)

    reply = _fire(root, base)

    assert reply["committed"] is False and reply["refused"] == land_deadline.REFUSED, reply
    assert _head(root) == before


def test_an_unreviewed_overrun_still_halts(landing, monkeypatch):
    root, base = landing
    before = _head(root)

    def overrun_before_green(*a, **k):
        raise land_deadline.LandDeadlineExceeded(land_run.GATE_LEG, [], land_deadline.BOUND_BUDGET)

    monkeypatch.setattr(land_run, "_checkpoint_gate", overrun_before_green)

    reply = _fire(root, base)

    assert reply["committed"] is False and reply["refused"] == land_deadline.REFUSED, reply
    assert "land_deadline_overrun" not in reply
    assert _head(root) == before


@pytest.mark.parametrize(
    "bound_by",
    [land_deadline.BOUND_DISPATCHER, land_deadline.BOUND_SERVER_WINDOW, land_deadline.BOUND_WALL_CEILING],
)
def test_an_outer_clamp_overrun_halts_a_reviewed_run(landing, monkeypatch, bound_by):
    root, base = landing
    before = _head(root)
    _overrun_after_green_gate(monkeypatch, bound_by)

    reply = _fire(root, base)

    assert reply["committed"] is False and reply["refused"] == land_deadline.REFUSED, reply
    assert "land_deadline_overrun" not in reply
    assert _head(root) == before


@pytest.mark.parametrize("bound_by", [land_deadline.BOUND_STEP, land_deadline.BOUND_BUDGET])
def test_an_overrun_before_the_byte_gate_admits_keeps_the_outer_catch_halt(landing, monkeypatch, bound_by):
    """The outer catch in `_dispatch` sees overruns raised before any gate receipt is held."""
    root, base = landing
    before = _head(root)

    class _Overrun:
        def __enter__(self):
            raise land_deadline.LandDeadlineExceeded(
                "land_byte_gate.admit", [], bound_by, step=bound_by == land_deadline.BOUND_STEP,
            )

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(land_run.land_byte_gate, "admit", lambda *a, **k: _Overrun())

    reply = _fire(root, base)

    assert reply["committed"] is False, reply
    assert "land_deadline_overrun" not in reply
    assert _head(root) == before
