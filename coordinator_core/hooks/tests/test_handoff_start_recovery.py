"""A lost launch grant keeps an explicit route to recovery and never auto-fires."""
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from coordinator_core.agent_pipe.contract import mailbox_path
from coordinator_core.hooks.tests.test_handoff_start import (
    SID, _lost, _owner_start, _sweep, ask_contract, auto_resume_gate, drain, minted_run,
    ordinary, private, ready, repo,  # noqa: F401
)
from coordinator_core.ops.dispatch_emit import handoff_start, staged_stall
from coordinator_core.session.core import session_identity_override, warm_served_request
from coordinator_core.warm import owner_liveness


def _record(root, run_id):
    return ask_contract.record_dir(root, run_id) / handoff_start.RECOVERY


def _age(root, run_id, seconds):
    path = _record(root, run_id)
    state = json.loads(path.read_bytes())
    state["claimed_at"] = time.time() - seconds
    path.write_text(json.dumps(state), encoding="utf-8")


def _notes():
    return [json.loads(line)["content"] for line in mailbox_path(SID).read_bytes().splitlines()]


def _no_fire(*args):
    pytest.fail("the claim must rule out an automatic launch")


def _unknown(root, run_id):
    with warm_served_request(), session_identity_override(None):
        return minted_run._handler({"run_id": run_id, "action": "start"}, root)


@pytest.mark.parametrize("identified", [True, False])
def test_only_the_recorded_owner_can_recover_an_unstarted_call_after_one_minute(repo, ready, identified):
    take = _owner_start if identified else _unknown
    assert take(repo, ready)["ok"]
    _age(repo, ready, 58)
    _lost(_owner_start(repo, ready))
    _age(repo, ready, 61)
    _lost(_unknown(repo, ready))
    with session_identity_override("99999999-9999-4999-8999-999999999999"):
        _lost(minted_run._handler({"run_id": ready, "action": "start"}, repo))
    assert _owner_start(repo, ready)["ok"]
    _lost(_owner_start(repo, ready))


@pytest.mark.parametrize("kind", ["fire", "progress", "launch", "other-driver"])
def test_any_start_evidence_keeps_the_grant_closed(repo, ready, monkeypatch, kind):
    from coordinator_core import warp_live

    assert _owner_start(repo, ready)["ok"]
    _age(repo, ready, 61)
    if kind == "fire":
        monkeypatch.setattr(staged_stall, "fire_records_for_run", lambda *a: [(None, {"fire_id": "proof"})])
    elif kind == "progress":
        monkeypatch.setattr(staged_stall, "fire_progress_epoch", lambda *a: 100.0)
    elif kind == "launch":
        monkeypatch.setattr(warp_live, "_has_launch", lambda *a: True)
    else:
        ask_contract.record_driver_session_at(ask_contract.record_dir(repo, ready), "another")
    before = _notes()
    _lost(_owner_start(repo, ready))
    _sweep(repo, _no_fire, 2000)
    assert _notes() == before


@pytest.mark.parametrize("identified", [True, False])
def test_one_owner_notice_after_15_minutes_and_no_automatic_start(repo, ready, identified):
    take = _owner_start if identified else _unknown
    assert take(repo, ready)["ok"]
    before = _notes()
    _sweep(repo, _no_fire, 898)
    assert _notes() == before
    _sweep(repo, _no_fire, 902)
    _sweep(repo, _no_fire, 3602)
    extra = _notes()[len(before):]
    assert len(extra) == 1 and ready in extra[0] and "dispatch.minted_run" in extra[0]


def test_a_roll_between_claim_and_spawn_cannot_start_it_again(repo, ordinary, monkeypatch):
    class Roll(BaseException):
        pass

    def interrupt(*args):
        raise Roll()

    with pytest.raises(Roll):
        _sweep(repo, interrupt)
    state = json.loads(_record(repo, ordinary).read_bytes())
    assert state["starting"] == "recovery" and state["pid"] == os.getpid()
    assert state["pid_birth"] > 0
    before = _notes()
    _sweep(repo, _no_fire, 1900)
    assert _notes() == before
    monkeypatch.setattr(owner_liveness, "owner_alive", lambda **kwargs: owner_liveness.OwnerVerdict("dead", "pid-gone"))
    _sweep(repo, _no_fire, 1900)
    _sweep(repo, _no_fire, 3700)
    extra = _notes()[len(before):]
    assert len(extra) == 1 and ordinary in extra[0] and "dispatch.minted_run" in extra[0]
    _age(repo, ordinary, 61)
    assert _owner_start(repo, ordinary)["ok"]
    _lost(_owner_start(repo, ordinary))


def test_owner_can_start_during_admission_and_losing_sweep_releases_room(repo, ordinary, monkeypatch):
    released, answers = [], []

    with ThreadPoolExecutor(max_workers=1) as pool:
        def decide(run):
            answers.append(pool.submit(_owner_start, repo, run).result(timeout=2))
            return None

        monkeypatch.setattr(auto_resume_gate, "admit", decide)
        monkeypatch.setattr(auto_resume_gate, "release", released.append)
        _sweep(repo, _no_fire)
    assert len(answers) == 1 and answers[0]["ok"] and released == [ordinary]


def test_an_unrelated_unregistered_session_gets_no_claude_address(repo, private, monkeypatch):
    from coordinator_core.ask_spool import notice

    seen = []
    monkeypatch.setattr(notice, "append_unstarted_notice", lambda *args: seen.append(args) or True)
    assert handoff_start.notify(repo, "other-run", SID, "attempt", "a note")
    assert seen == [(str(repo), SID, "other-run")]
    assert not mailbox_path(SID).exists()


def test_a_live_recovery_and_an_uncertain_spawn_keep_the_start_closed(repo, ready):
    path = _record(repo, ready)
    stage = ask_contract.read_run_stage(repo, ready)
    claim = handoff_start.recovery_claim({}, stage, time.time() - 120)
    for kind in ("recovery", "unknown"):
        path.write_text(json.dumps(dict(claim, starting=kind)), encoding="utf-8")
        _lost(_owner_start(repo, ready))
