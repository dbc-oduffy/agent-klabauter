"""A resume whose recorded driver is a Codex thread id with no harness record clears on a terminal prior fire,
a live Codex registry binding still refuses, and the caller's own running fire never hides the prior one."""

import json
import os

import pytest

from coordinator_core import session_hub_path
from coordinator_core.ops.dispatch_emit import ask_contract, op, resume_gate
from coordinator_core.ops.dispatch_emit.resume_gate import ResumeRefused, TERMINAL_FIRE_BASIS
from coordinator_core.ops.workflow_fire import fire
from coordinator_core.session import host_session_registry, liveness

_REAL_OWN_FIRE = resume_gate._own_fire
RUN = "run-codex"
CODEX_SID = "01a2556f-fdc7-7611-ada6-f822ebe243f0"
PRIOR_PID = 71001
OWN_PID = 71002


def _write_fire(registry, fire_id, state, pid, mtime, run_id=RUN):
    path = registry / f"{fire_id}.json"
    path.write_text(json.dumps({
        "fire_id": fire_id, "run_id": run_id, "executor": "codex", "state": state, "pid": pid, "exit_code": 1,
    }), encoding="utf-8")
    os.utime(path, (mtime, mtime))
    return path


@pytest.fixture
def world(tmp_path, monkeypatch):
    registry = tmp_path / "workflow-fires"
    registry.mkdir()
    rd = ask_contract.record_dir(tmp_path, RUN)
    rd.mkdir(parents=True)
    (rd / ask_contract.RUN_STAGE_FILE).write_text(
        json.dumps({"session_id": CODEX_SID, "stage": "commit"}), encoding="utf-8")
    monkeypatch.setattr(session_hub_path, "hub_for_common", lambda _: tmp_path)
    monkeypatch.setattr(liveness, "session_live_with_basis", lambda *a: (False, "unknown"))
    monkeypatch.setattr(host_session_registry, "lookup", lambda *a, **k: None)
    monkeypatch.setattr(resume_gate, "_boot_epoch", lambda: None)
    monkeypatch.setattr(resume_gate, "_last_activity", lambda *_: None)
    monkeypatch.setattr(fire, "_pid_alive", lambda pid: pid == OWN_PID)
    monkeypatch.setattr(resume_gate, "_own_fire", lambda path, rec: rec.get("pid") == OWN_PID)
    return tmp_path, registry


def _gate(root):
    op._gate_resume(root, RUN, {"session_id": "caller"}, None)


def test_terminal_prior_fire_clears_a_codex_driver_with_unknown_liveness(world):
    root, registry = world
    _write_fire(registry, "prior", "exited", PRIOR_PID, 1000)
    verdict = resume_gate.driver_verdict(root, CODEX_SID, RUN)
    assert verdict["dead"] and verdict["basis"] == TERMINAL_FIRE_BASIS
    assert verdict["evidence"] == {"fire_id": "prior", "pid": PRIOR_PID, "exit_code": 1}
    _gate(root)


def test_callers_own_running_fire_beside_the_terminal_prior_fire_still_clears(world):
    root, registry = world
    _write_fire(registry, "prior", "exited", PRIOR_PID, 1000)
    _write_fire(registry, "own", "running", OWN_PID, 2000)
    assert resume_gate.driver_verdict(root, CODEX_SID, RUN)["basis"] == TERMINAL_FIRE_BASIS
    _gate(root)


def test_unknown_with_a_running_foreign_fire_still_refuses(world):
    root, registry = world
    _write_fire(registry, "prior", "exited", PRIOR_PID, 1000)
    _write_fire(registry, "peer", "running", 71003, 2000)
    assert not resume_gate.driver_verdict(root, CODEX_SID, RUN)["dead"]
    with pytest.raises(ResumeRefused):
        _gate(root)


def test_unknown_without_any_fire_record_refuses(world):
    root, _ = world
    with pytest.raises(ResumeRefused):
        _gate(root)


def test_a_prior_fire_with_a_live_pid_does_not_clear(world, monkeypatch):
    root, registry = world
    _write_fire(registry, "prior", "exited", PRIOR_PID, 1000)
    monkeypatch.setattr(fire, "_pid_alive", lambda pid: True)
    assert not resume_gate.driver_verdict(root, CODEX_SID, RUN)["dead"]


def test_a_live_codex_registry_binding_refuses_despite_a_terminal_fire(world, monkeypatch):
    root, registry = world
    _write_fire(registry, "prior", "exited", PRIOR_PID, 1000)
    monkeypatch.setattr(host_session_registry, "lookup", lambda *a, **k: {"session_id": CODEX_SID, "provider": "codex"})
    verdict = resume_gate.driver_verdict(root, CODEX_SID, RUN)
    assert verdict["live"] is True and not verdict["dead"]
    with pytest.raises(ResumeRefused):
        _gate(root)


def test_a_terminal_fire_of_another_run_is_not_evidence(world):
    root, registry = world
    _write_fire(registry, "prior", "exited", PRIOR_PID, 1000, run_id="other-run")
    assert not resume_gate.driver_verdict(root, CODEX_SID, RUN)["dead"]


def test_the_real_own_fire_check_hides_this_process_fire_and_keeps_a_foreign_running_one(world, monkeypatch):
    root, registry = world
    monkeypatch.setattr(resume_gate, "_own_fire", _REAL_OWN_FIRE)
    monkeypatch.setattr(fire, "_pid_alive", lambda pid: pid == os.getpid())
    _write_fire(registry, "prior", "exited", PRIOR_PID, 1000)
    _write_fire(registry, "own", "running", os.getpid(), 2000)
    assert resume_gate.driver_verdict(root, CODEX_SID, RUN)["basis"] == TERMINAL_FIRE_BASIS
    _write_fire(registry, "peer", "running", 71003, 3000)
    assert not resume_gate.driver_verdict(root, CODEX_SID, RUN)["dead"]


def test_a_live_registry_binding_refuses_before_a_terminal_receipt_is_consulted(world, monkeypatch):
    root, registry = world
    monkeypatch.setattr(resume_gate, "_terminal_receipt_evidence", lambda *a: {"receipt": "r", "pid": 1, "exit_code": 0})
    monkeypatch.setattr(host_session_registry, "lookup", lambda *a, **k: {"session_id": CODEX_SID})
    verdict = resume_gate.driver_verdict(root, CODEX_SID, RUN)
    assert verdict["live"] is True and verdict["basis"] == "host-session-registry" and not verdict["dead"]
