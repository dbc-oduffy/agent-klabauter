"""minted_bound: a stage_wait whose run_end blocker is a minted never-started run past the bound is surfaced to the waiter's owner."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from coordinator_core.ask_spool import drain, minted_bound, notice
from coordinator_core.ops.dispatch_emit import stage_wait
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, record_dir, write_run_stage_at
from coordinator_core.ops.dispatch_emit.tests._git_fixture import write_checkout_head

_REPO_ROOT = Path(__file__).resolve().parents[3]

WAITER = "waiter-run"
BLOCKER = "ask-blocker-run"
OWNER = "sess-owner"
BOUND = drain.MINTED_DISPATCH_DEADLINE_SECONDS


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))
    minted_bound._LAST_TICK.clear()
    repo = tmp_path / "repo"
    write_checkout_head(repo)
    (repo / RECORD_DIR_ROOT / WAITER).mkdir(parents=True)
    write_run_stage_at(record_dir(repo, WAITER), "minted", session_id=OWNER)
    record_dir(repo, BLOCKER).mkdir(parents=True, exist_ok=True)
    write_run_stage_at(record_dir(repo, BLOCKER), "minted", session_id="sess-other")
    stage_wait.park(repo, WAITER, [BLOCKER], [], session_id=OWNER, sizing_rel="state/sizings/w.yaml")
    return repo


def _age_blocker(root: Path, age_s: float) -> None:
    rec = record_dir(root, BLOCKER)
    stamp = time.time() - age_s
    os.utime(rec, (stamp, stamp))


def _unstarted(root: Path) -> list:
    return [n for n in notice._consume_jsonl(notice.notice_path(str(root), OWNER)) if n.get("status") == "unstarted"]


def test_waiter_behind_a_minted_blocker_past_the_bound_gets_one_notice_per_period(root):
    _age_blocker(root, BOUND + 60)
    now = time.time()

    minted_bound._sweep_minted_blocker_waiters(str(root), now)
    minted_bound._sweep_minted_blocker_waiters(str(root), now + 30)

    notes = _unstarted(root)
    assert [n["run_id"] for n in notes] == [BLOCKER]

    minted_bound._sweep_minted_blocker_waiters(str(root), now + BOUND + 5)
    assert [n["run_id"] for n in _unstarted(root)] == [BLOCKER]


def test_blocker_inside_the_bound_gets_no_notice(root):
    _age_blocker(root, BOUND - 120)
    minted_bound._sweep_minted_blocker_waiters(str(root), time.time())
    assert _unstarted(root) == []
    assert [r for r in minted_bound.classify_tree(root, time.time()) if r["action"] == minted_bound.MINTED_BLOCKER_ACTION] == []


def test_a_blocker_past_minted_gets_no_notice(root):
    _age_blocker(root, BOUND + 60)
    write_run_stage_at(record_dir(root, BLOCKER), "staged", session_id="sess-other")
    _age_blocker(root, BOUND + 60)
    minted_bound._sweep_minted_blocker_waiters(str(root), time.time())
    assert _unstarted(root) == []


def test_dry_run_classification_lists_the_waiter(root):
    _age_blocker(root, BOUND + 60)
    rows = [r for r in minted_bound.classify_tree(root, time.time()) if r["action"] == minted_bound.MINTED_BLOCKER_ACTION]
    assert [(r["run_id"], r["witness"]) for r in rows] == [(WAITER, BLOCKER)]


def test_on_idle_tick_appends_the_notice(root):
    _age_blocker(root, BOUND + 60)
    assert minted_bound.on_idle_tick([str(root)], now=time.time()) is True
    assert [n["run_id"] for n in _unstarted(root)] == [BLOCKER]


def test_cli_dry_run_lists_the_waiter(root):
    _age_blocker(root, BOUND + 60)
    env = {**os.environ, "COORDINATOR_SETTINGS_HOME": os.environ["COORDINATOR_SETTINGS_HOME"]}
    out = subprocess.run(
        [sys.executable, "-m", "coordinator_core.ask_spool.minted_bound", "--root", str(root), "--dry-run"],
        cwd=_REPO_ROOT, capture_output=True, text=True, env=env, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert minted_bound.MINTED_BLOCKER_ACTION in out.stdout
    assert _unstarted(root) == []
