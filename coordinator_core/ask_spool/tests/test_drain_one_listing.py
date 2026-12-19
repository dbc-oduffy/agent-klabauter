"""One drain lists each run-dir root (state/warp, scratch/warp) at most once across its minted sweeps, however many entries it holds."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from coordinator_core.ask_spool import drain
from coordinator_core.ask_spool.tests.test_drain import Engine, _spool
from coordinator_core.ask_spool.tests.test_minted_without_dispatch_deadline import LATE, _marker, _minted_entry
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_DIR_ROOT


@pytest.fixture(autouse=True)
def _isolated_settings_home(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))


def _count_listings(monkeypatch, root: Path) -> dict:
    watched = {os.path.normpath(root / RECORD_DIR_ROOT): 0, os.path.normpath(root / RUN_DIR_ROOT): 0}

    def note(path) -> None:
        if isinstance(path, (str, os.PathLike)):
            key = os.path.normpath(os.fspath(path))
            if key in watched:
                watched[key] += 1

    def wrap(real):
        def counting(path="."):
            note(path)
            return real(path)

        return counting

    def wrap_method(real):
        def counting(self, *args, **kwargs):
            note(self)
            return real(self, *args, **kwargs)

        return counting

    monkeypatch.setattr(os, "scandir", wrap(os.scandir))
    monkeypatch.setattr(os, "listdir", wrap(os.listdir))
    for name in ("glob", "rglob", "iterdir"):
        monkeypatch.setattr(Path, name, wrap_method(getattr(Path, name)))
    return watched


def test_a_drain_with_many_minted_entries_lists_each_run_root_once(tmp_path, monkeypatch):
    runs = []
    engine = Engine(tmp_path)
    for n in range(4):
        _spool(tmp_path, tuid=f"tu{n}")
    drain.run(str(tmp_path), evaluate=engine)
    from coordinator_core.ask_spool import record
    from coordinator_core.ops.dispatch_emit.ask_contract import write_run_stage

    for name in os.listdir(record.spool_dir(str(tmp_path))):
        if name.endswith(record.MINTED_SUFFIX):
            header, _ = record.read_entry(os.path.join(record.spool_dir(str(tmp_path)), name))
            write_run_stage(tmp_path, header["run_id"], "minted")
            runs.append(header["run_id"])
    assert len(runs) >= 3
    listings = _count_listings(monkeypatch, tmp_path)
    drain.run(str(tmp_path), now=time.time() + LATE)
    assert all(_marker(tmp_path, run_id)["halted"] == "minted_without_dispatch" for run_id in runs)
    assert max(listings.values()) <= 1, listings


def test_the_cache_does_not_outlive_the_drain(tmp_path, monkeypatch):
    _, run_id = _minted_entry(tmp_path)
    listings = _count_listings(monkeypatch, tmp_path)
    drain.run(str(tmp_path), now=time.time() + 10)
    first = dict(listings)
    drain.run(str(tmp_path), now=time.time() + 10)
    assert listings[os.path.normpath(tmp_path / RECORD_DIR_ROOT)] > first[os.path.normpath(tmp_path / RECORD_DIR_ROOT)]
    assert _marker(tmp_path, run_id) is None


OWED_PAIRS = 6


class _Fire:
    def __init__(self):
        self.calls = 0

    def __call__(self, repo, run_id):
        self.calls += 1
        return {"fire_id": f"fire-{self.calls}", "state": "running", "execution_started": True}


def _plain_owed_entry(root: Path, n: int) -> str:
    """A minted entry of a plain ask whose first fire failed and whose retry is due."""
    import hashlib
    import json

    from coordinator_core.ask_spool import record
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT as RUNS

    sid = f"b{n:015x}"
    run_id = f"ask-20261130T1000{n:02d}-{n:06x}"
    script = root / RUNS / f"{run_id}.workflow.mjs"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_bytes(b"// plain ask")
    header = {
        "spool_id": sid, "session_id": "sess-plain", "spooled_at": 1.0, "minted_at": 10.0, "minted_here": True,
        "run_id": run_id, "script_path": str(script), "sha256": hashlib.sha256(script.read_bytes()).hexdigest(),
        "fire_attempts": 1, "fire_failed": "RuntimeError: first fire",
    }
    payload = json.dumps({"tool_name": "Workflow", "session_id": "sess-plain", "tool_use_id": f"tu{n}", "tool_input": {"name": "ask", "args": "x"}}).encode()
    path = record.entry_path(str(root), sid, record.MINTED_SUFFIX)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    drain._rewrite(path, header, payload)
    drain._owe_fire(str(root), sid, 0.0)
    return sid


def test_a_pass_with_many_owed_fires_lists_each_run_root_once(tmp_path, monkeypatch):
    from coordinator_core.benchmarks import unclearable_recovery_replay as replay
    from coordinator_core.ops.dispatch_emit import minted_run, pipeline_run

    root = replay.make_root(tmp_path / "repo", monkeypatch)
    for n in range(OWED_PAIRS):
        run_id = f"ask-20261129T2115{n:02d}-d9664c"
        monkeypatch.setattr(replay, "SID", f"a{n:015x}")
        replay.mint_entry(root, monkeypatch, run_id=run_id)
        replay.write_stage(root, run_id, "staged")
        _plain_owed_entry(root, n)
    (root / RECORD_DIR_ROOT).mkdir(parents=True, exist_ok=True)
    seen = {"chained_child": 0, "closed_research_run": 0}
    real_chain, real_closed = minted_run.chained_child, pipeline_run.closed_research_run

    def chain(*args, **kwargs):
        seen["chained_child"] += 1
        return real_chain(*args, **kwargs)

    def closed(*args, **kwargs):
        seen["closed_research_run"] += 1
        return real_closed(*args, **kwargs)

    monkeypatch.setattr(minted_run, "chained_child", chain)
    monkeypatch.setattr(pipeline_run, "closed_research_run", closed)
    assert len(drain._owed_fires(str(root))) == 2 * OWED_PAIRS
    listings = _count_listings(monkeypatch, root)
    drain.run(str(root), fire=_Fire(), now=time.time() + 5)
    assert seen["chained_child"] >= 2 * OWED_PAIRS and seen["closed_research_run"] >= 1, seen
    assert max(listings.values()) <= 1, listings


def test_an_ask_whose_run_a_peer_minted_after_the_listing_is_joined_not_minted_again(tmp_path, monkeypatch):
    from coordinator_core.ask_spool import record
    from coordinator_core.ask_spool.tests.test_drain import _write_submission
    from coordinator_core.ops.dispatch_emit import run_token

    spools = {"sessA": _spool(tmp_path, tuid="tuA", sid="sessA"), "sessB": _spool(tmp_path, tuid="tuB", sid="sessB")}
    peer_run = "ask-20261104T150000-eeeeee"
    engine = Engine(tmp_path)
    joined = []

    def evaluate(payload):
        if engine.calls == 0:
            other = "sessB" if payload["session_id"] == "sessA" else "sessA"
            joined.append(other)
            _write_submission(tmp_path, peer_run, spool_id=spools[other], session_id=other, tool_use_id=f"tu{other[-1]}")
            run_token.mint(tmp_path, peer_run, f"scratch/warp/{peer_run}.workflow.mjs", session_id=other)
        return engine(payload)

    drain.run(str(tmp_path), evaluate=evaluate)
    assert engine.calls == 1
    header, _ = record.read_entry(record.entry_path(str(tmp_path), spools[joined[0]], record.MINTED_SUFFIX))
    assert header["run_id"] == peer_run


def test_a_cached_run_listing_still_yields_a_run_a_peer_minted_after_it_was_taken(tmp_path):
    from coordinator_core.ask_spool.tests.test_drain import _write_submission
    from coordinator_core.ops import warp_run_deliverable as wrd
    from coordinator_core.ops.dispatch_emit import run_token

    (tmp_path / RUN_DIR_ROOT).mkdir(parents=True)
    peer_run = "ask-20261104T150000-eeeeee"
    with wrd.one_listing_per_sweep():
        assert list(drain._submissions(tmp_path, 0.0)) == []
        _write_submission(tmp_path, peer_run, spool_id="s1", session_id="sessB")
        run_token.mint(tmp_path, peer_run, f"scratch/warp/{peer_run}.workflow.mjs", session_id="sessB")
        assert [run for run, _ in drain._submissions(tmp_path, 0.0)] == [peer_run]
    _write_submission(tmp_path, "ask-20261104T150001-ffffff", spool_id="s2")
    assert sorted(run for run, _ in drain._submissions(tmp_path, 0.0)) == [peer_run, "ask-20261104T150001-ffffff"]
