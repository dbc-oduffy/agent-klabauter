"""A forced drain runs when the spool, an owed fire or a due held entry changed since the last forced drain ended, never on a clock."""

from __future__ import annotations

import json
import os

import pytest

from coordinator_core.ask_spool import drain, record
from coordinator_core.warm import server


@pytest.fixture
def trigger(tmp_path, monkeypatch):
    runs: list = []
    monkeypatch.setattr(server, "_run_ask_spool_drain", lambda root: runs.append(str(root)))
    monkeypatch.setattr(server, "_spawn_background", lambda fn, *a: fn(*a))
    import coordinator_core.warm.recovery_roots as recovery_roots

    monkeypatch.setattr(recovery_roots, "idle_eligible", lambda root: True)
    clock = [1000.0]
    trig = server._DrainTrigger(clock=lambda: clock[0])
    trig.runs, trig.clock = runs, clock
    return trig


def _write_pending(repo, name: str, header: dict) -> str:
    path = record.entry_path(str(repo), name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(json.dumps({"spool_id": name, **header}) + "\n")
    return path


def _owe_fire(repo, sid: str, at: float) -> None:
    path = os.path.join(record.spool_dir(str(repo)), sid + drain.FIRE_RETRY_SUFFIX)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(json.dumps({"next_attempt_at": at}))


def test_the_cooldown_constant_is_gone():
    assert not hasattr(server, "_FORCED_DRAIN_COOLDOWN_S")


def test_a_forced_drain_with_nothing_changed_does_not_rerun_however_much_time_passes(tmp_path, trigger):
    trigger.maybe_drain(tmp_path, force=True)
    assert len(trigger.runs) == 1
    for _ in range(3):
        trigger.clock[0] += 10_000
        trigger.maybe_drain(tmp_path, force=True)
    assert len(trigger.runs) == 1


def test_a_changed_spool_reruns_at_once(tmp_path, trigger):
    trigger.maybe_drain(tmp_path, force=True)
    _write_pending(tmp_path, "new-entry", {})
    trigger.clock[0] += 1
    trigger.maybe_drain(tmp_path, force=True)
    assert len(trigger.runs) == 2
    trigger.maybe_drain(tmp_path, force=True)
    assert len(trigger.runs) == 2


def test_an_owed_fire_that_is_due_always_drains_and_one_not_yet_due_does_not(tmp_path, trigger):
    trigger.maybe_drain(tmp_path, force=True)
    _owe_fire(tmp_path, "sid1", 5000.0)
    trigger.maybe_drain(tmp_path, force=True)
    assert len(trigger.runs) == 2  # the new owed-fire file changed the key
    trigger.maybe_drain(tmp_path, force=True)
    assert len(trigger.runs) == 2  # unchanged and not due
    trigger.clock[0] = 5001.0
    trigger.maybe_drain(tmp_path, force=True)
    trigger.maybe_drain(tmp_path, force=True)
    assert len(trigger.runs) == 4  # due: each forced drain runs


def test_a_held_entry_whose_retry_time_passes_reruns_once(tmp_path, trigger):
    _write_pending(tmp_path, "held1", {"queued": True, "next_attempt_at": 3000.0})
    trigger.maybe_drain(tmp_path, force=True)
    assert len(trigger.runs) == 1
    trigger.clock[0] = 2000.0
    trigger.maybe_drain(tmp_path, force=True)
    assert len(trigger.runs) == 1
    trigger.clock[0] = 3001.0
    trigger.maybe_drain(tmp_path, force=True)
    assert len(trigger.runs) == 2
    trigger.maybe_drain(tmp_path, force=True)
    assert len(trigger.runs) == 2


def test_a_request_drain_with_a_new_pending_entry_is_not_gated_by_the_forced_key(tmp_path, trigger):
    trigger.maybe_drain(tmp_path, force=True)
    trigger.clock[0] += 1
    _write_pending(tmp_path, "new-entry", {})
    trigger.maybe_drain(tmp_path)
    assert len(trigger.runs) == 2
