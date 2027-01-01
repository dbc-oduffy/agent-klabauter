"""Second reading of the native handoff: each test states one way a run starts twice, falls silent or never starts."""
import json
import os
import time

import pytest

from coordinator_core.ask_spool import drain
from coordinator_core.hooks.tests.test_handoff_start import (
    SID, _owner_start, _sweep, ask_contract,
    ordinary, private, ready, repo,  # noqa: F401
)
from coordinator_core.hooks.tests.test_handoff_start_recovery import _notes
from coordinator_core.ask_spool.tests.test_native_handoff_watch import _fires, _grant, _one, _paths, _tick
from coordinator_core.ops.dispatch_emit import handoff_start, run_hold
from coordinator_core.ops.workflow_fire import fire

_REAL_FIRE = fire.fire_workflow


def test_the_recovery_start_passes_the_real_fire_checks(repo, ready, monkeypatch):
    """Only the reservation is replaced: every check of `fire_workflow` before it is the real one."""
    reached = []

    def reserve(script, *args, **kwargs):
        reached.append(script.name)
        raise RuntimeError("stop before the spawn")

    monkeypatch.setattr(fire, "fire_workflow", _REAL_FIRE)
    monkeypatch.setattr(fire, "reserve_fire", reserve)
    _tick(monkeypatch, time.time() + 902)
    state = handoff_start.recovery(ask_contract.record_dir(repo, ready))
    assert reached, state.get("fire_failed")


@pytest.mark.auto_resume_live
@pytest.mark.parametrize("held_for", [7200, 86600])
@pytest.mark.parametrize("kind", ["run", "checkout"])
def test_a_released_run_is_started_or_named_however_long_it_was_held(repo, ready, monkeypatch, kind, held_for):
    marker, _ = _paths(repo, ready)
    rd = marker.parent
    hold = repo / ".coordinator-local/automatic-recovery.hold"
    if kind == "run":
        run_hold.write_hold(rd, run_hold.HeldRun("holder", "fixture", "release"))
    else:
        hold.parent.mkdir(parents=True, exist_ok=True)
        hold.touch()
    before = _notes()
    t0 = time.time()
    fires = _fires(monkeypatch)
    _tick(monkeypatch, t0 + held_for - 100)
    assert before == _notes() and not fires
    if kind == "run":
        run_hold.clear_hold(rd)
        os.utime(rd, (t0 + held_for, t0 + held_for))  # removing the file moves the folder's time
    else:
        hold.unlink()
    for after in (held_for + 902, held_for + 3600, held_for + 7200):
        _tick(monkeypatch, t0 + after)
        _sweep(repo, lambda *a: fires.append(a) or {"fire_id": "x", "state": "running"}, after)
    assert len(_notes()) > len(before) or fires, "released, and nobody starts it or hears of it"


def test_the_superseded_note_does_not_erase_an_owner_claim(repo, ordinary, monkeypatch):
    answers = []

    def owner_wins(*args, **kwargs):
        answers.append(_owner_start(repo, ordinary))
        return "warp-other-run"

    monkeypatch.setattr(drain, "_superseding_run", owner_wins)
    result = _sweep(repo, lambda *a: pytest.fail("superseded"))
    assert answers and answers[0]["ok"]
    state = handoff_start.recovery(ask_contract.record_dir(repo, ordinary))
    stage = ask_contract.read_run_stage(repo, ordinary)["stage"]
    found = (state.get("starting"), result["closed"], stage)
    assert found == ("owner", 0, "minted"), found


def test_a_lost_claim_of_a_dead_owner_without_a_group_em_leaves_a_line(repo, ready, monkeypatch):
    _grant(repo, ready, monkeypatch, "dead")
    monkeypatch.setattr(drain, "_gem_session", lambda: None)
    before = _notes()
    for after in (910, 3600, 86500, 90000):
        _tick(monkeypatch, time.time() + after)
        _sweep(repo, lambda *a: pytest.fail("claimed"), after)
    left = [p for p in repo.rglob("*") if p.is_file() and ("notice" in str(p) or p.name == "housekeeping-failures.log")
            and ready in p.read_text(encoding="utf-8", errors="replace")]
    assert len(_notes()) > len(before) or left
