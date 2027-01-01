"""A terminal run is no stage-wait blocker: it does not park a stage, and a park naming it wakes."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from coordinator_core import warp_live
from coordinator_core.ops.dispatch_emit import ask_stage, blocker_check, co_tenant_owner, halted_run, live_run_index, run_token, stage_wait
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.tests.split_overlap_fixture import restamp_claim

pytestmark = pytest.mark.complete

BLOCKER = "ask-20261216T140000-c176e4"
WAITER = "ask-20261216T153300-f3e1de"
SIZING = "state/sizings/x.yaml"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    record_dir(root, BLOCKER).mkdir(parents=True)
    record_dir(root, WAITER).mkdir(parents=True)
    run_token.mint(root, BLOCKER, "ask.mjs", session_id=None)
    run_token.mint(root, WAITER, "ask.mjs", session_id=None)
    monkeypatch.setattr(live_run_index, "claim", lambda r, rid, writes: {BLOCKER: ["a.py"]})
    monkeypatch.setattr(co_tenant_owner, "producers_dead", lambda r, rid: False)
    monkeypatch.setattr(halted_run, "fire_live", lambda r, rid, since=None: False)
    return root


def _mark(root: Path, **fields: object) -> None:
    halted_run._write(record_dir(root, BLOCKER), {"sizing_rel": SIZING, **fields})


TERMINAL = {
    "closed": {"status": halted_run.STATUS_CLOSED},
    "landed": {"status": halted_run.STATUS_LANDED, "sha": "a" * 40},
    "superseded": {"status": halted_run.STATUS_SUPERSEDED},
    "cancelled": {"status": halted_run.STATUS_HALTED, "halted": "cancelled"},
    "abandoned_at_minted": {"status": halted_run.STATUS_HALTED, "halted": "abandoned_at_minted"},
    "criterion_not_met": {"status": halted_run.STATUS_HALTED, "halted": "criterion_not_met"},
}


@pytest.mark.parametrize("kind", sorted(TERMINAL))
def test_overlap_with_only_a_terminal_run_does_not_park(repo, kind) -> None:
    assert run_token.is_live(repo, BLOCKER)
    _mark(repo, **TERMINAL[kind])
    assert ask_stage._refuse_live_write_overlap(repo, WAITER, ["a.py"]) is None
    assert stage_wait.read(repo, WAITER) is None


def test_overlap_with_a_live_run_still_parks(repo) -> None:
    parked = ask_stage._refuse_live_write_overlap(repo, WAITER, ["a.py"])
    assert parked is not None
    assert BLOCKER in (stage_wait.read(repo, WAITER) or {}).get("blockers", ())


def test_a_halted_run_with_a_live_fire_still_parks(repo, monkeypatch) -> None:
    _mark(repo, **TERMINAL["cancelled"])
    monkeypatch.setattr(halted_run, "fire_live", lambda r, rid, since=None: True)
    assert ask_stage._refuse_live_write_overlap(repo, WAITER, ["a.py"]) is not None


def test_a_plain_halt_is_not_terminal(repo) -> None:
    _mark(repo, status=halted_run.STATUS_HALTED, halted="review_blocked")
    assert ask_stage._refuse_live_write_overlap(repo, WAITER, ["a.py"]) is not None


def _land(root: Path, *, age: float = 60.0) -> None:
    """Move BLOCKER's token to a claim past its deadline, held by a live pid."""
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - age))
    (record_dir(root, BLOCKER) / "run-stage.json").write_text(
        json.dumps({"stage": "staged", "session_id": "s1", "last_activity_at": stamp}), encoding="utf-8"
    )
    token = run_token.mint(root, BLOCKER, "ask.mjs", session_id=None)
    assert run_token.redeem(root, BLOCKER, token, "ask.mjs", budget_secs=600.0)
    restamp_claim(root, BLOCKER)


def test_a_park_on_a_landing_blocker_stays_in_the_sweep(repo, resumed, monkeypatch) -> None:
    monkeypatch.setattr(warp_live, "_owner_exited", lambda sid, m: True)
    assert stage_wait.park(repo, WAITER, [BLOCKER], ["a.py"], sizing_rel=SIZING) is not None
    _land(repo)
    assert blocker_check._run_end(repo, BLOCKER).state == blocker_check.LIVE
    assert stage_wait.sweep_terminal(repo) == []
    assert resumed == []


@pytest.mark.parametrize("dead_holder, age", [(True, 60.0), (False, live_run_index.STALE_RUN_SECONDS + 3600)])
def test_a_dead_or_stale_claim_is_no_blocker(repo, monkeypatch, dead_holder, age) -> None:
    monkeypatch.setattr(warp_live, "_owner_exited", lambda sid, m: True)
    _land(repo, age=age)
    if dead_holder:
        monkeypatch.setattr(run_token, "_holder_alive", lambda pid: False)
    assert blocker_check._run_end(repo, BLOCKER).state == blocker_check.CLEARED


@pytest.fixture
def resumed(monkeypatch: pytest.MonkeyPatch) -> list:
    seen: list = []
    monkeypatch.setattr(run_token, "_resume_woken", lambda root, waiters, ended: seen.extend(w["run_id"] for w in waiters))
    return seen


@pytest.mark.parametrize("kind", ["closed", "cancelled", "abandoned_at_minted"])
def test_a_park_on_a_terminal_blocker_wakes_in_the_sweep(repo, resumed, kind) -> None:
    assert stage_wait.park(repo, WAITER, [BLOCKER], ["a.py"], sizing_rel=SIZING) is not None
    _mark(repo, **TERMINAL[kind])
    assert [w["run_id"] for w in stage_wait.sweep_terminal(repo)] == [WAITER]


def test_a_park_on_a_live_blocker_stays_in_the_sweep(repo) -> None:
    assert stage_wait.park(repo, WAITER, [BLOCKER], ["a.py"], sizing_rel=SIZING) is not None
    assert stage_wait.sweep_terminal(repo) == []


def test_a_blocker_end_sweeps_parks_on_other_terminal_blockers(repo, resumed) -> None:
    other = "ask-20261216T140100-aaaaaa"
    record_dir(repo, other).mkdir(parents=True)
    assert stage_wait.park(repo, WAITER, [BLOCKER], ["a.py"], sizing_rel=SIZING) is not None
    _mark(repo, **TERMINAL["closed"])
    run_token._wake_stage_waiters(repo, other)
    assert resumed == [WAITER]
