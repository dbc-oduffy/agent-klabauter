"""The spool drain admits an entry on verified clearance however many attempts preceded it; an uncleared entry is held, noticed, and paced by backoff."""

from __future__ import annotations

import json
import time

import pytest

from coordinator_core.ask_spool import drain, record
from coordinator_core.ask_spool.tests.test_drain import _ScriptingEngine, _spool
from coordinator_core.ask_spool.tests.test_drain_held import (  # noqa: F401 - fixtures
    Engine, _isolated, _read, recovery_entry,
)
from coordinator_core.ops.workflow_fire.fire import ChildSpawnFailedError
from coordinator_core.warm import live_runs

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_GEM = "gem-sess"


def _entry(root, sid):
    return record.entry_path(str(root), sid, record.MINTED_SUFFIX)


def _held_notices(root, session=_GEM):
    path = root / ".coordinator-local" / "ask-spool" / "notices" / f"{session}.jsonl"
    lines = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
    return [n for n in lines if n.get("status") == "held"]


def test_a_recovery_entry_with_verified_clearance_fires_on_a_fourth_attempt(recovery_entry):
    root, sid, _ = recovery_entry
    engine = Engine(root)
    now = time.time()

    def failing(repo, run_id):
        raise ChildSpawnFailedError("no child")

    drain.run(str(root), evaluate=engine, fire=failing, now=now)
    path = _entry(root, sid)
    header, payload = record.read_entry(path)
    assert not header.get("fired")
    drain._rewrite(path, {**header, "fire_attempts": 3, "next_attempt_at": 0}, payload)

    fired = []

    def fire(repo, run_id):
        fired.append(run_id)
        return {"fire_id": "fire-4", "state": "running", "execution_started": True}

    drain.run(str(root), evaluate=engine, fire=fire, now=now + drain.FIRE_RETRY_FIRST_S)
    assert fired == [_read(root, sid, record.MINTED_SUFFIX)["run_id"]]
    assert _read(root, sid, record.MINTED_SUFFIX)["fired"] == "fire-4"


def test_a_recovery_entry_whose_fire_failed_five_times_fires_on_the_sixth_once_clear(recovery_entry):
    root, sid, _ = recovery_entry
    engine = Engine(root)
    now = time.time()
    fires = []
    outcome = {"fail": True}

    def fire(repo, run_id):
        fires.append(run_id)
        if outcome["fail"]:
            raise ChildSpawnFailedError("no child")
        return {"fire_id": "fire-6", "state": "running", "execution_started": True}

    for attempt in range(1, 6):
        drain.run(str(root), evaluate=engine, fire=fire, now=now)
        header = _read(root, sid, record.MINTED_SUFFIX)
        assert header["fire_attempts"] == attempt and not header.get("fired")
        now = float(header["next_attempt_at"])
    outcome["fail"] = False
    drain.run(str(root), evaluate=engine, fire=fire, now=now)
    assert len(fires) == 6
    assert _read(root, sid, record.MINTED_SUFFIX)["fired"] == "fire-6"


def test_a_plain_minted_entry_whose_fire_failed_five_times_fires_on_the_sixth_once_clear(tmp_path):
    sid = _spool(tmp_path)
    engine = _ScriptingEngine(tmp_path)
    now = time.time()
    fires = []
    outcome = {"fail": True}

    def fire(root, run_id):
        fires.append(run_id)
        if outcome["fail"]:
            raise RuntimeError("no child")
        return {"fire_id": "fire-6", "state": "running"}

    for attempt in range(1, 6):
        drain.run(str(tmp_path), evaluate=engine, fire=fire, now=now)
        header = _read(tmp_path, sid, record.MINTED_SUFFIX)
        assert header["fire_attempts"] == attempt and not header.get("fired")
        assert float(header["next_attempt_at"]) > now
        drain.run(str(tmp_path), evaluate=engine, fire=fire, now=now + 1)
        assert len(fires) == attempt
        now = float(header["next_attempt_at"])
    outcome["fail"] = False
    drain.run(str(tmp_path), evaluate=engine, fire=fire, now=now)
    assert len(fires) == 6
    assert _read(tmp_path, sid, record.MINTED_SUFFIX)["fired"] == "fire-6"


def test_an_uncleared_recovery_entry_is_held_noticed_once_per_period_and_never_looped(recovery_entry, monkeypatch):
    root, sid, predecessor = recovery_entry
    monkeypatch.setattr(drain, "_gem_session", lambda: _GEM)
    monkeypatch.setattr(drain, "_gem_serves", lambda repo: True)
    monkeypatch.setattr(live_runs, "run_owner_holds", lambda repo, run_id: run_id == predecessor.name)
    engine = Engine(root)
    fires = []
    now = time.time()

    def fire(repo, run_id):
        fires.append(run_id)
        return {"fire_id": "fire", "state": "running"}

    drain.run(str(root), evaluate=engine, fire=fire, now=now)
    held = record.read_entry(record.entry_path(str(root), sid))[0]
    assert held["recovery_wait"] == {"owner": predecessor.name, "cause": "owner"}
    assert float(held["next_attempt_at"]) >= now + drain.FIRE_RETRY_FIRST_S
    assert len(_held_notices(root)) == 1

    drain.run(str(root), evaluate=engine, fire=fire, now=now + 1)
    assert len(_held_notices(root)) == 1 and engine.calls == 0

    for _ in range(12):
        header = record.read_entry(record.entry_path(str(root), sid))[0]
        now = float(header["next_attempt_at"])
        drain.run(str(root), evaluate=engine, fire=fire, now=now)
    assert len(_held_notices(root)) == 1
    assert fires == [] and engine.calls == 0
    assert record.list_pending(str(root)) == [sid]

    drain.run(str(root), evaluate=engine, fire=fire, now=now + drain.HELD_NOTICE_PERIOD_S)
    assert len(_held_notices(root)) == 2
    assert fires == [] and record.list_pending(str(root)) == [sid]


def test_an_entry_whose_run_dir_never_appears_is_held_not_withdrawn_and_admitted_when_it_does(tmp_path):
    sid = _spool(tmp_path)
    now = time.time()
    present = {"dir": False}

    class Dirless(_ScriptingEngine):
        def __call__(self, payload):
            if not present["dir"]:
                self.calls += 1
                return {
                    "hookSpecificOutput": {
                        "permissionDecision": "allow",
                        "updatedInput": {"scriptPath": "x"},
                        "permissionDecisionReason": "Submitted to the engine as run ask-20261104T140000-aaaaaa.",
                    }
                }
            return super().__call__(payload)

    engine = Dirless(tmp_path)
    for attempt in range(1, 6):
        counts = drain.run(str(tmp_path), evaluate=engine, now=now)
        assert counts["failed"] == 1 and counts["withdrawn"] == 0
        header = record.read_entry(record.entry_path(str(tmp_path), sid))[0]
        assert header["attempts"] == attempt and "has no run dir" in header["last_error"]
        now = float(header["next_attempt_at"])
    notice_files = list((tmp_path / ".coordinator-local" / "ask-spool" / "notices").glob("*.jsonl"))
    notices = [json.loads(line) for f in notice_files for line in f.read_text().splitlines()]
    assert len(notices) == 1 and "has no run dir" in notices[0]["error"]
    present["dir"] = True
    counts = drain.run(str(tmp_path), evaluate=engine, now=now)
    assert counts["minted"] == 1 and counts["withdrawn"] == 0
