"""A spool fire that mints a run never leaves it silently unlaunched: the launch is owed again, and the spool never yields to it."""

from __future__ import annotations

import json
import os
import time

from coordinator_core import warp_live
from coordinator_core.ask_spool import drain, record
from coordinator_core.ask_spool.tests.test_drain import (
    Engine,
    _ScriptingEngine,
    _spool,
    _spool_ask,
    _token_of_ask,
    _withdrawn,
)


def _fired_entry(tmp_path):
    """A minted entry the drain fired once (the fake fire returned a handle); returns (path, fires)."""
    sid = _spool(tmp_path)
    fires: list = []

    def fire(root, run_id):
        fires.append(run_id)
        return {"fire_id": f"fire-{len(fires)}"}

    drain.run(str(tmp_path), evaluate=_ScriptingEngine(tmp_path), fire=fire)
    path = record.entry_path(str(tmp_path), sid, record.MINTED_SUFFIX)
    assert record.read_entry(path)[0].get("fired") == "fire-1"
    return sid, path, fires, fire


def _no_runner(monkeypatch, value):
    monkeypatch.setattr(warp_live, "run_has_no_runner", lambda root, run_id, **kw: value)


def test_a_fired_mint_no_fire_hosts_is_owed_again_and_the_next_pass_launches_it(tmp_path, monkeypatch):
    sid, path, fires, fire = _fired_entry(tmp_path)
    _no_runner(monkeypatch, True)
    now = time.time() + 1
    drain._fire_minted(str(tmp_path), fire, now)
    header, _ = record.read_entry(path)
    assert not header.get("fired") and header["relaunch_owed"] is True
    assert sid in drain._owed_fires(str(tmp_path))
    drain._fire_minted(str(tmp_path), fire, now + 1)
    header, _ = record.read_entry(path)
    assert len(fires) == 2 and header["fired"] == "fire-2"
    assert sid not in drain._owed_fires(str(tmp_path))


def test_the_launch_is_owed_once_a_second_unlaunched_fire_is_left_to_the_sweep(tmp_path, monkeypatch):
    sid, path, fires, fire = _fired_entry(tmp_path)
    _no_runner(monkeypatch, True)
    now = time.time() + 1
    drain._fire_minted(str(tmp_path), fire, now)
    drain._fire_minted(str(tmp_path), fire, now + 1)
    drain._fire_minted(str(tmp_path), fire, now + 2)
    header, _ = record.read_entry(path)
    assert len(fires) == 2 and header["fired"] == "fire-2"
    assert sid not in drain._owed_fires(str(tmp_path))


def test_a_launched_run_owes_nothing(tmp_path, monkeypatch):
    sid, path, fires, fire = _fired_entry(tmp_path)
    _no_runner(monkeypatch, False)
    drain._fire_minted(str(tmp_path), fire, time.time() + 1)
    header, _ = record.read_entry(path)
    assert len(fires) == 1 and header["fired"] == "fire-1" and "relaunch_owed" not in header
    assert sid not in drain._owed_fires(str(tmp_path))


def test_a_run_inside_its_launch_grace_owes_nothing(tmp_path):
    sid, path, fires, fire = _fired_entry(tmp_path)
    drain._fire_minted(str(tmp_path), fire, time.time() + 1)
    header, _ = record.read_entry(path)
    assert len(fires) == 1 and "relaunch_owed" not in header


def _at_stage_minted(root, run_id):
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    rd = record_dir(root, run_id)
    rd.mkdir(parents=True, exist_ok=True)
    (rd / "run-stage.json").write_text(json.dumps({"stage": "minted"}), encoding="utf-8")


def test_an_unlaunched_run_recording_the_same_ask_never_withdraws_the_spool(tmp_path, monkeypatch):
    run_id = "ask-20261104T160030-aaaaaa"
    _token_of_ask(tmp_path, run_id, "fix the drain bug", session="other")
    _at_stage_minted(tmp_path, run_id)
    sid = _spool_ask(tmp_path, "tuU", "fix the drain bug")
    _no_runner(monkeypatch, True)
    engine = Engine(tmp_path)
    counts = drain.run(str(tmp_path), evaluate=engine)
    assert engine.calls == 1 and counts["minted"] == 1 and counts["withdrawn"] == 0, counts
    assert not os.path.exists(record.entry_path(str(tmp_path), sid, record.WITHDRAWN_SUFFIX))


def test_a_launched_run_recording_the_same_ask_still_supersedes_the_spool(tmp_path, monkeypatch):
    run_id = "ask-20261104T160031-bbbbbb"
    _token_of_ask(tmp_path, run_id, "fix the drain bug", session="other")
    _at_stage_minted(tmp_path, run_id)
    sid = _spool_ask(tmp_path, "tuL", "fix the drain bug")
    _no_runner(monkeypatch, False)
    counts = drain.run(str(tmp_path), evaluate=Engine(tmp_path))
    assert counts["withdrawn"] == 1 and _withdrawn(tmp_path, sid)["superseded_by"] == run_id
