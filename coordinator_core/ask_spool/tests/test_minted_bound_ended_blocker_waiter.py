"""minted_bound: a parked-halted stage waiter is exempt from the minted bound only while its blocker is live."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from coordinator_core.ask_spool import drain, minted_bound
from coordinator_core.ops.dispatch_emit import blocker_check, halted_run, run_token, stage_wait
from coordinator_core.ops.dispatch_emit.ask_contract import HALT_PARKED, RECORD_DIR_ROOT, record_dir, write_run_stage

from coordinator_core.ops.dispatch_emit.tests._git_fixture import write_checkout_head

RUN = "waiter-run"
BLOCKER = "blocker-run"
LATE = drain.MINTED_DISPATCH_DEADLINE_SECONDS + 60


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))
    minted_bound._LAST_TICK.clear()
    repo = tmp_path / "repo"
    write_checkout_head(repo)
    (repo / RECORD_DIR_ROOT / RUN).mkdir(parents=True)
    write_run_stage(repo, RUN, "minted")
    halted_run.write_halt_marker(record_dir(repo, RUN), halted=HALT_PARKED, sizing_rel="state/sizings/w.yaml", reason="parked", waits_on=[BLOCKER])
    stage_wait.park(repo, RUN, [BLOCKER], [], session_id="sess-1", sizing_rel="state/sizings/w.yaml")
    return repo


def _verdict(monkeypatch: pytest.MonkeyPatch, state: str) -> None:
    monkeypatch.setattr(blocker_check, "evaluate", lambda r, b: blocker_check.Verdict(state, {}))


def _marker(root: Path) -> dict:
    return json.loads((root / RECORD_DIR_ROOT / RUN / "halted.json").read_text(encoding="utf-8"))


def _rows(root: Path, now: float) -> list:
    return [r for r in minted_bound.classify_tree(root, now) if r["run_id"] == RUN]


def test_a_waiter_behind_a_live_blocker_stays_exempt(root, monkeypatch):
    _verdict(monkeypatch, blocker_check.LIVE)
    now = time.time() + LATE
    assert _rows(root, now) == []
    minted_bound._sweep_ended_blocker_waiters(str(root), now)
    assert _marker(root)["halted"] == HALT_PARKED


def test_a_waiter_whose_blocker_ended_is_classified(root, monkeypatch):
    _verdict(monkeypatch, blocker_check.CLEARED)
    rows = _rows(root, time.time() + LATE)
    assert [r["action"] for r in rows] == ["woken_or_surfaced"]


def test_an_ended_blocker_waiter_the_sweep_cannot_start_surfaces_minted_without_dispatch(root, monkeypatch):
    _verdict(monkeypatch, blocker_check.CLEARED)
    monkeypatch.setattr(run_token, "sweep_terminal_waiters", lambda r: [])
    now = time.time() + LATE
    minted_bound._sweep_ended_blocker_waiters(str(root), now)
    assert _marker(root)["halted"] == HALT_PARKED
    minted_bound._sweep_ended_blocker_waiters(str(root), now + drain.MINTED_DISPATCH_DEADLINE_SECONDS + 1)
    assert _marker(root)["halted"] == drain.MINTED_WITHOUT_DISPATCH


def test_an_ended_blocker_waiter_is_started_first_and_given_the_bound(root, monkeypatch):
    _verdict(monkeypatch, blocker_check.CLEARED)
    now = time.time() + LATE
    started: list = []

    def start(r):
        started.append(r)
        record = stage_wait.read(r, RUN)
        stage_wait._write(stage_wait._path(r, RUN), {**record, "started": True, "started_at": now})
        return [record]

    monkeypatch.setattr(run_token, "sweep_terminal_waiters", start)
    minted_bound._sweep_ended_blocker_waiters(str(root), now)
    assert started and _marker(root)["halted"] == HALT_PARKED
    minted_bound._sweep_ended_blocker_waiters(str(root), now + drain.MINTED_DISPATCH_DEADLINE_SECONDS + 1)
    assert _marker(root)["halted"] == drain.MINTED_WITHOUT_DISPATCH


def test_a_pending_blocker_keeps_the_waiter_exempt(root, monkeypatch):
    _verdict(monkeypatch, blocker_check.PENDING)
    assert _rows(root, time.time() + LATE) == []
