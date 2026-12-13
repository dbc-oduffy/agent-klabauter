"""A refire by the session that claimed the run's baton is an automatic `pickup-claim` takeover unless another
fire of the run is live; an unstamped running or pending fire counts as live."""

import json

import pytest

from coordinator_core import session_hub_path
from coordinator_core.ops.dispatch_emit import ask_contract, resume_gate
from coordinator_core.ops.dispatch_emit.resume_gate import REFUSE_FOREIGN_DRIVER, ResumeRefused, TAKEOVER_LOG
from coordinator_core.ops.workflow_fire import fire
from coordinator_core.session import host_session_registry, liveness

RUN = "run-pickup"
PRIOR = "prior-driver"
CALLER = "claimer"
BATON = "state/handoffs/pickup-baton.md"
LIVE_PID = 81001
DEAD_PID = 81002


def _write_fire(registry, fire_id, state, pid="absent"):
    record = {"fire_id": fire_id, "run_id": RUN, "executor": "headless", "state": state}
    if pid != "absent":
        record["pid"] = pid
    (registry / f"{fire_id}.json").write_text(json.dumps(record), encoding="utf-8")


def _baton(root, claimed_by):
    path = root / BATON
    path.parent.mkdir(parents=True, exist_ok=True)
    claim = f"claimed_by: {claimed_by}\n" if claimed_by else ""
    path.write_text(f"---\ntitle: baton\n{claim}---\nbody\n", encoding="utf-8")


@pytest.fixture
def world(tmp_path, monkeypatch):
    registry = tmp_path / "workflow-fires"
    registry.mkdir()
    rd = ask_contract.record_dir(tmp_path, RUN)
    rd.mkdir(parents=True)
    (rd / ask_contract.RUN_STAGE_FILE).write_text(
        json.dumps({"session_id": PRIOR, "stage": "commit"}), encoding="utf-8")
    ask_contract.write_run_baton(tmp_path, RUN, BATON)
    _baton(tmp_path, CALLER)
    monkeypatch.setattr(session_hub_path, "hub_for_common", lambda _: tmp_path)
    monkeypatch.setattr(liveness, "session_live_with_basis", lambda *a: (False, "unknown"))
    monkeypatch.setattr(host_session_registry, "lookup", lambda *a, **k: None)
    monkeypatch.setattr(resume_gate, "_boot_epoch", lambda: None)
    monkeypatch.setattr(resume_gate, "_last_activity", lambda *_: None)
    monkeypatch.setattr(resume_gate, "_own_fire", lambda path, rec: False)
    monkeypatch.setattr(fire, "_pid_alive", lambda pid: pid == LIVE_PID)
    return tmp_path, registry


def _rows(root):
    path = ask_contract.record_dir(root, RUN) / TAKEOVER_LOG
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def test_a_claimed_run_with_an_unknown_liveness_driver_is_taken_over_by_pickup(world):
    root, _ = world
    resume_gate.gate_resume(root, RUN, CALLER, {}, None)
    (row,) = _rows(root)
    assert (row["from_session"], row["to_session"]) == (PRIOR, CALLER)
    assert row["automatic"] is True and row["liveness_basis"] == "pickup-claim"
    assert row["evidence"] == {"baton": BATON, "claimed_by": CALLER}


def test_a_claimed_run_with_a_dead_driver_is_accepted(world, monkeypatch):
    root, _ = world
    monkeypatch.setattr(liveness, "session_live_with_basis", lambda *a: (False, "stable-pid"))
    prior, auto = resume_gate.resolve_resume(root, RUN, CALLER, None)
    assert prior == PRIOR and auto is not None


def test_a_dead_fire_record_does_not_block_pickup(world):
    root, registry = world
    _write_fire(registry, "old", "running", DEAD_PID)
    _write_fire(registry, "older", "exited", DEAD_PID)
    prior, auto = resume_gate.resolve_resume(root, RUN, CALLER, None)
    assert prior == PRIOR and auto["liveness_basis"] == "pickup-claim"


def test_a_running_fire_with_a_live_pid_refuses_even_when_claimed(world):
    root, registry = world
    _write_fire(registry, "peer", "running", LIVE_PID)
    with pytest.raises(ResumeRefused) as err:
        resume_gate.gate_resume(root, RUN, CALLER, {}, None)
    assert err.value.reason == REFUSE_FOREIGN_DRIVER
    assert _rows(root) == []


@pytest.mark.parametrize("state", ["pending", "running"])
@pytest.mark.parametrize("pid", ["absent", None, 0, "12"])
def test_an_unstamped_fire_counts_as_live_and_refuses(world, state, pid):
    root, registry = world
    _write_fire(registry, "unstamped", state, pid)
    with pytest.raises(ResumeRefused) as err:
        resume_gate.resolve_resume(root, RUN, CALLER, None)
    assert err.value.reason == REFUSE_FOREIGN_DRIVER


def test_an_unclaimed_caller_with_an_unknown_driver_is_still_refused(world):
    root, _ = world
    _baton(root, "someone-else")
    with pytest.raises(ResumeRefused) as err:
        resume_gate.resolve_resume(root, RUN, CALLER, None)
    assert err.value.reason == REFUSE_FOREIGN_DRIVER


def test_a_baton_with_no_claim_or_no_baton_is_not_a_pickup(world):
    root, _ = world
    _baton(root, "")
    assert not resume_gate._pickup_claim(root, RUN, CALLER)
    assert not resume_gate._pickup_claim(root, "no-such-run", CALLER)


def test_a_fire_of_this_process_is_not_a_live_fire(world, monkeypatch):
    root, registry = world
    _write_fire(registry, "own", "running", LIVE_PID)
    monkeypatch.setattr(resume_gate, "_own_fire", lambda path, rec: True)
    assert not resume_gate._live_fire(root, RUN)


def test_a_claim_transfers_the_run_from_a_live_registered_driver_when_no_fire_is_live(world, monkeypatch):
    root, _ = world
    monkeypatch.setattr(liveness, "session_live_with_basis", lambda *a: (True, "harness-registry"))
    prior, auto = resume_gate.resolve_resume(root, RUN, CALLER, None)
    assert prior == PRIOR and auto["liveness_basis"] == "pickup-claim"


def test_an_unreadable_fire_registry_counts_as_a_live_fire(world, monkeypatch):
    from coordinator_core.ops.dispatch_emit import staged_stall

    root, _ = world

    def boom(*_a, **_k):
        raise OSError("unreadable")

    monkeypatch.setattr(staged_stall, "fire_records_for_run", boom)
    assert resume_gate._live_fire(root, RUN)
