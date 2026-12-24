"""`_fire_minted` leaves no engine-fired entry unstamped: `fired` or a typed `fire_failed`; every minted entry is owed a fire."""

from __future__ import annotations

import json
import time

import pytest

from coordinator_core.ask_spool import drain, record
from coordinator_core.ask_spool.tests.test_drain import Engine, _ScriptingEngine, _spool
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, write_run_stage

LATE = drain.MINTED_DISPATCH_DEADLINE_SECONDS + 60


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))


def _header(root, sid):
    return record.read_entry(record.entry_path(str(root), sid, record.MINTED_SUFFIX))[0]


def _mint_without_firing(root, monkeypatch, engine=None):
    sid = _spool(root)
    monkeypatch.setattr(drain, "_fire_minted", lambda *a, **k: None)
    drain.run(str(root), evaluate=engine or _ScriptingEngine(root))
    monkeypatch.undo()
    return sid


def test_a_non_queued_minted_entry_is_owed_a_fire_at_mint(tmp_path, monkeypatch):
    sid = _mint_without_firing(tmp_path, monkeypatch)
    header = _header(tmp_path, sid)
    assert header["minted_here"] is True and not header.get("queued")
    assert drain._owed_fires(str(tmp_path)) == {sid: 0.0}


def test_an_owed_fire_fires_an_unlaunched_run_once(tmp_path, monkeypatch):
    sid = _mint_without_firing(tmp_path, monkeypatch)
    fires: list = []
    fire = lambda root, run_id: fires.append(run_id) or {"fire_id": "fire-1"}  # noqa: E731
    drain._fire_minted(str(tmp_path), fire, time.time())
    drain._fire_minted(str(tmp_path), fire, time.time() + 1)
    assert len(fires) == 1 and _header(tmp_path, sid)["fired"] == "fire-1"
    assert sid not in drain._owed_fires(str(tmp_path))


def test_an_owed_fire_never_double_fires_a_run_another_driver_launched(tmp_path, monkeypatch):
    sid = _mint_without_firing(tmp_path, monkeypatch)
    run_id = _header(tmp_path, sid)["run_id"]
    write_run_stage(tmp_path, run_id, "staged")
    fires: list = []
    drain._fire_minted(str(tmp_path), lambda root, rid: fires.append(rid) or {"fire_id": "f"}, time.time())
    assert fires == []
    assert not _header(tmp_path, sid).get("fired")


def test_an_unexpected_error_stamps_a_typed_fire_failed_and_keeps_the_fire_owed(tmp_path, monkeypatch):
    sid = _mint_without_firing(tmp_path, monkeypatch)

    def boom(*a, **k):
        raise KeyError("run_id")

    monkeypatch.setattr(drain, "_mint_ready", boom)
    now = time.time()
    drain._fire_minted(str(tmp_path), lambda root, rid: {"fire_id": "f"}, now)
    header = _header(tmp_path, sid)
    assert header["fire_failed"].startswith("fire_preflight_failed: KeyError")
    assert header["fire_attempts"] == 1 and header["next_attempt_at"] > now
    assert not header.get("fired")
    assert sid in drain._owed_fires(str(tmp_path))


def test_an_entry_the_engine_does_not_fire_is_never_stamped(tmp_path, monkeypatch):
    sid = _spool(tmp_path)
    drain.run(str(tmp_path), evaluate=Engine(tmp_path))
    path = record.entry_path(str(tmp_path), sid, record.MINTED_SUFFIX)
    header, payload = record.read_entry(path)
    drain._rewrite(path, {k: v for k, v in header.items() if k != "minted_here"}, payload)
    monkeypatch.setattr(drain, "_mint_ready", lambda *a, **k: 1 / 0)
    drain._fire_minted(str(tmp_path), lambda root, rid: {"fire_id": "f"}, time.time())
    assert "fire_failed" not in _header(tmp_path, sid)


def test_the_sweep_quotes_a_typed_cause_for_a_fire_never_attempted(tmp_path, monkeypatch):
    sid = _spool(tmp_path)
    monkeypatch.setattr(drain, "_fire_minted", lambda *a, **k: None)
    drain.run(str(tmp_path), evaluate=Engine(tmp_path))
    run_id = _header(tmp_path, sid)["run_id"]
    write_run_stage(tmp_path, run_id, "minted")
    monkeypatch.undo()
    drain.run(str(tmp_path), now=time.time() + LATE)
    marker = json.loads((tmp_path / RECORD_DIR_ROOT / run_id / "halted.json").read_text(encoding="utf-8"))
    assert marker["halted"] == "minted_without_dispatch"
    assert "fire_never_attempted" in marker["reason"]
    assert sid not in drain._owed_fires(str(tmp_path))


def _spool_minted_at_stage(root, monkeypatch):
    sid = _spool(root)
    monkeypatch.setattr(drain, "_fire_minted", lambda *a, **k: None)
    drain.run(str(root), evaluate=Engine(root))
    run_id = _header(root, sid)["run_id"]
    write_run_stage(root, run_id, "minted")
    monkeypatch.undo()
    return sid, run_id


def test_the_sweep_skips_a_run_whose_fire_was_attempted_and_is_still_owed(tmp_path, monkeypatch):
    sid, run_id = _spool_minted_at_stage(tmp_path, monkeypatch)
    path = record.entry_path(str(tmp_path), sid, record.MINTED_SUFFIX)
    header, payload = record.read_entry(path)
    drain._rewrite(path, {**header, "fire_failed": "fire_preflight_failed: KeyError", "fire_attempts": 1}, payload)
    drain._owe_fire(str(tmp_path), sid, time.time() + 10 * LATE)
    drain.run(str(tmp_path), now=time.time() + LATE)
    assert not (tmp_path / RECORD_DIR_ROOT / run_id / "halted.json").exists()
    assert sid in drain._owed_fires(str(tmp_path))


def test_a_minted_entry_with_no_script_is_not_owed_a_fire_at_mint(tmp_path, monkeypatch):
    sid = _spool(tmp_path)
    monkeypatch.setattr(drain, "_fire_minted", lambda *a, **k: None)
    monkeypatch.setattr(drain, "_minted_script", lambda *a, **k: tmp_path / "absent.workflow.mjs")
    drain.run(str(tmp_path), evaluate=_ScriptingEngine(tmp_path))
    monkeypatch.undo()
    assert not _header(tmp_path, sid).get("queued")
    assert sid not in drain._owed_fires(str(tmp_path))
