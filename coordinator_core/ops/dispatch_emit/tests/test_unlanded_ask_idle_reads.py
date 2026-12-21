"""An unchanged repo costs the unlanded-ask tick no spool read, and a run dir inactive for a day a stat on one tick in ten."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from coordinator_core.ask_spool import record as spool
from coordinator_core.ops.dispatch_emit import unlanded_ask
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

NOW = 1_800_000_000.0


@pytest.fixture(autouse=True)
def _fresh():
    unlanded_ask.reset()
    yield
    unlanded_ask.reset()


def _entry(path: Path, *, reason: str = "unlanded-ask: refire", why: str = "unfireable", run_id: str = "run-a") -> None:
    header = {"spool_id": path.stem, "recovery_event": "e", "reason": reason, "withdraw_reason": why}
    body = {"tool_input": {"args": {"resume_run_id": run_id, "sizing": "state/sizings/a.yaml"}}}
    path.write_bytes(json.dumps(header).encode() + b"\n" + json.dumps(body).encode())


def test_a_spool_entry_is_read_once_until_its_file_changes(tmp_path, monkeypatch):
    mine, other = tmp_path / f"a{spool.WITHDRAWN_SUFFIX}", tmp_path / f"b{spool.WITHDRAWN_SUFFIX}"
    _entry(mine)
    _entry(other, reason="someone else")
    reads = []
    real = spool.read_entry
    monkeypatch.setattr(spool, "read_entry", lambda p: reads.append(os.path.basename(p)) or real(p))

    def ask():
        return unlanded_ask._own_refire_entries(str(tmp_path), spool.WITHDRAWN_SUFFIX)

    assert [(n, f["run_id"], f["withdraw_reason"]) for n, f in ask()] == [(mine.name, "run-a", "unfireable")]
    assert ask() and sorted(reads) == sorted([mine.name, other.name])
    _entry(mine, why="a longer reason", run_id="run-b")
    assert [(f["run_id"], f["withdraw_reason"]) for _, f in ask()] == [("run-b", "a longer reason")]
    assert len(reads) == 3
    mine.unlink()
    assert ask() == []


def _summary(act: float) -> dict:
    return {"st": "halted", "act": act, "fire": None, "hm": None, "m": 1, "sm": 0}


def test_an_old_run_dir_is_statted_once_in_ten_ticks_and_a_young_one_every_tick(tmp_path, monkeypatch):
    base = tmp_path / RECORD_DIR_ROOT
    for name in ("old", "young"):
        (base / name).mkdir(parents=True)
        os.utime(base / name, ns=(1, 1))
    repo = unlanded_ask._Repo(tmp_path)
    repo.runs = {"old": _summary(NOW - 2 * unlanded_ask._YOUNG_S), "young": _summary(NOW - 60)}
    unlanded_ask._scan(repo, NOW)
    statted = []
    real = unlanded_ask._mtime_ns
    monkeypatch.setattr(unlanded_ask, "_mtime_ns", lambda p: statted.append(str(p)) or real(p))

    for _ in range(unlanded_ask.COLD_SCAN_EVERY):
        unlanded_ask._scan(repo, NOW)

    assert statted.count(str(base / "young")) == unlanded_ask.COLD_SCAN_EVERY
    assert statted.count(str(base / "old")) == 1
    assert set(repo.runs) == {"old", "young"}


def test_a_change_in_an_old_run_dir_is_seen_within_ten_ticks(tmp_path):
    base = tmp_path / RECORD_DIR_ROOT
    (base / "old").mkdir(parents=True)
    os.utime(base / "old", ns=(1, 1))
    repo = unlanded_ask._Repo(tmp_path)
    repo.runs = {"old": _summary(NOW - 2 * unlanded_ask._YOUNG_S)}
    unlanded_ask._scan(repo, NOW)
    os.utime(base / "old", ns=(5_000, 5_000))

    for _ in range(unlanded_ask.COLD_SCAN_EVERY):
        unlanded_ask._scan(repo, NOW)

    assert repo.runs["old"]["m"] == 5_000


def test_a_removed_old_run_dir_is_dropped_at_once(tmp_path):
    base = tmp_path / RECORD_DIR_ROOT
    (base / "old").mkdir(parents=True)
    os.utime(base / "old", ns=(1, 1))
    repo = unlanded_ask._Repo(tmp_path)
    repo.runs = {"old": _summary(NOW - 2 * unlanded_ask._YOUNG_S)}
    unlanded_ask._scan(repo, NOW)
    (base / "old").rmdir()
    unlanded_ask._scan(repo, NOW)
    assert "old" not in repo.runs
