"""The idle unlanded-ask pass reads nothing while the inputs it recorded are unchanged, and runs again on each change."""

from __future__ import annotations

import builtins
import io
import json
import os
import subprocess
import time
from pathlib import Path

import pytest

from coordinator_core.ask_spool import record as spool
from coordinator_core.ops.dispatch_emit import stranded_wait, unlanded_ask
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.tests._git_fixture import write_checkout_head
from coordinator_core.warm import idle_watch

LANDED_RUN = "ask-20261221T000000-aaaaaa"
HALTED_RUN = "ask-20261221T000100-bbbbbb"
STEP = unlanded_ask.TICK_INTERVAL_S + 1.0


@pytest.fixture(autouse=True)
def _fresh():
    unlanded_ask.reset()
    idle_watch.GATE.reset_for_test()
    yield
    unlanded_ask.reset()
    idle_watch.GATE.reset_for_test()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    write_checkout_head(root)
    (root / ".git" / "refs" / "heads").mkdir(parents=True)
    (root / ".git" / "refs" / "heads" / "main").write_text("a" * 40 + "\n", encoding="ascii")
    _run(root, LANDED_RUN, {"stage": "complete"})
    _age(root)
    return root


def _run(root: Path, run_id: str, stage: dict) -> Path:
    directory = root / RECORD_DIR_ROOT / run_id
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "run-stage.json").write_text(json.dumps(stage), encoding="utf-8")
    return directory


def _age(root: Path, secs: float = 600.0) -> None:
    """Back-date every file and folder so no stat reads as freshly written."""
    stamp = time.time() - secs
    for dirpath, dirnames, filenames in os.walk(root):
        for name in [*dirnames, *filenames]:
            os.utime(os.path.join(dirpath, name), (stamp, stamp))
    os.utime(root, (stamp, stamp))


def _bodies(monkeypatch) -> list:
    calls: list = []
    real = unlanded_ask._tick_body
    monkeypatch.setattr(unlanded_ask, "_tick_body", lambda root, now: calls.append(now) or real(root, now))
    return calls


def _pass(repo: Path, tick: int) -> bool:
    return stranded_wait._unlanded_pass([str(repo)], 1000.0 + tick * STEP)


def _settle(repo: Path) -> int:
    """Two passes: the first writes the ledger, the second reads nothing new; returns the next tick number."""
    _pass(repo, 0)
    _pass(repo, 1)
    return 2


def test_an_unchanged_second_pass_opens_no_file_lists_no_directory_and_spawns_no_process(repo, monkeypatch):
    bodies = _bodies(monkeypatch)
    tick = _settle(repo)
    assert len(bodies) == 2
    touched: list = []

    def spy(owner, name):
        real = getattr(owner, name)
        monkeypatch.setattr(owner, name, lambda *a, **k: touched.append(name) or real(*a, **k))

    for owner, name in (
        (builtins, "open"), (io, "open"), (os, "scandir"), (os, "listdir"), (subprocess, "Popen"),
        (Path, "read_text"), (Path, "read_bytes"), (unlanded_ask, "run_git"),
    ):
        spy(owner, name)
    assert _pass(repo, tick) is False
    assert touched == []
    assert len(bodies) == 2


def test_a_pass_with_a_candidate_is_never_skipped(repo, monkeypatch):
    bodies = _bodies(monkeypatch)
    _run(repo, HALTED_RUN, {"stage": "halted"})
    (repo / RECORD_DIR_ROOT / HALTED_RUN / "halted.json").write_text(
        json.dumps({"status": "halted", "halted": "review_blocked"}), encoding="utf-8"
    )
    evaluated: list = []
    real = unlanded_ask._fresh_stop
    monkeypatch.setattr(unlanded_ask, "_fresh_stop", lambda *a: evaluated.append(a[1]) or real(*a))
    for tick in range(3):
        _age(repo)
        _pass(repo, tick)
    assert len(bodies) == 3
    assert evaluated


@pytest.mark.parametrize("change", ["new-run-dir", "run-dir-touched", "spool-entry", "head-moved", "ref-moved"])
def test_changing_each_recorded_input_makes_the_next_pass_run(repo, monkeypatch, change):
    bodies = _bodies(monkeypatch)
    tick = _settle(repo)
    assert _pass(repo, tick) is False
    assert len(bodies) == 2
    run_dir = repo / RECORD_DIR_ROOT / LANDED_RUN
    if change == "new-run-dir":
        _run(repo, "ask-20261221T000200-cccccc", {"stage": "complete"})
    elif change == "run-dir-touched":
        os.utime(run_dir, None)
    elif change == "spool-entry":
        directory = Path(spool.spool_dir(str(repo)))
        directory.mkdir(parents=True, exist_ok=True)
        (directory / f"x{spool.PENDING_SUFFIX}").write_text("{}", encoding="utf-8")
    elif change == "head-moved":
        (repo / ".git" / "HEAD").write_text("ref: refs/heads/other\n", encoding="ascii")
    else:
        (repo / ".git" / "refs" / "heads" / "main").write_text("b" * 40 + "\n", encoding="ascii")
    _pass(repo, tick + 1)
    assert len(bodies) == 3


def test_a_quiet_run_ageing_past_its_window_makes_the_pass_run(repo, monkeypatch):
    bodies = _bodies(monkeypatch)
    now = time.time()
    _run(repo, HALTED_RUN, {"stage": "running", "last_activity_at": time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(now))})
    _age(repo)
    quiet = unlanded_ask._quiet_after()
    stranded_wait._unlanded_pass([str(repo)], now)
    stranded_wait._unlanded_pass([str(repo)], now + STEP)
    ran = len(bodies)
    stranded_wait._unlanded_pass([str(repo)], now + 2 * STEP)
    assert len(bodies) == ran
    stranded_wait._unlanded_pass([str(repo)], now + quiet + 3 * STEP)
    assert len(bodies) == ran + 1


def test_a_pass_whose_body_raised_runs_again_on_the_next_tick(repo, monkeypatch):
    attempts: list = []

    def boom(root, now):
        attempts.append(now)
        raise RuntimeError("boom")

    monkeypatch.setattr(unlanded_ask, "_tick_body", boom)
    assert _pass(repo, 0) is False
    assert _pass(repo, 1) is False
    assert _pass(repo, 2) is False
    assert len(attempts) == 3
