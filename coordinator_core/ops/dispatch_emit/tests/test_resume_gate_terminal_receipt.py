"""Recovery consumes only terminal receipts from the headless driver it owns."""

import json
import os

import pytest

from coordinator_core import session_hub_path
from coordinator_core.ops.dispatch_emit import ask_contract, resume_gate
from coordinator_core.ops.workflow_fire import fire, headless
from coordinator_core.session import liveness


RUN = "run-a"
FIRE = "fire-a"
PID = 70001


@pytest.fixture
def checkpoint(tmp_path, monkeypatch):
    registry = tmp_path / "workflow-fires"
    fire_path = registry / f"{FIRE}.json"
    receipt = registry / "headless" / FIRE / "process.json"
    receipt.parent.mkdir(parents=True)
    record = {
        "fire_id": FIRE, "run_id": RUN, "executor": "headless", "state": "exited",
        "pid": PID, "pid_birth": 123.25, "exit_code": 17, "driver_receipt_path": str(receipt),
        "caller_session_id": "submitter", "usage_owner_session_id": "usage-owner",
    }
    headless._save_record(fire_path, record)
    headless._write_driver_receipt(fire_path, record, PID, 17)
    monkeypatch.setattr(session_hub_path, "hub_for_common", lambda _: tmp_path)
    monkeypatch.setattr(liveness, "session_live_with_basis", lambda *args: (False, "unknown"))
    monkeypatch.setattr(resume_gate, "_boot_epoch", lambda: None)
    monkeypatch.setattr(resume_gate, "_last_activity", lambda *_: None)
    monkeypatch.setattr(fire, "_pid_alive", lambda _: False)
    return tmp_path, fire_path, receipt, record


def test_produced_receipt_allows_default_takeover_of_the_exact_dead_driver(checkpoint):
    root, _, receipt, _ = checkpoint
    stage = ask_contract.record_dir(root, RUN)
    stage.mkdir(parents=True)
    (stage / ask_contract.RUN_STAGE_FILE).write_text(
        json.dumps({"session_id": FIRE, ask_contract.SUBMITTER_FIELD: FIRE, "stage": "commit"}),
        encoding="utf-8",
    )
    previous, result = resume_gate.resolve_resume(root, RUN, "replacement", None)
    assert previous == FIRE
    assert result["liveness_basis"] == resume_gate.TERMINAL_RECEIPT_BASIS
    assert result["evidence"] == {"receipt": str(receipt), "pid": PID, "exit_code": 17}


@pytest.mark.parametrize(("record_update", "receipt_update"), [
    ({}, {"pid": PID + 1}),
    ({"pid": 0}, {"pid": 0}),
    ({"pid": True}, {"pid": True}),
    ({}, {"exit_code": None}),
    ({}, {"exit_code": True}),
    ({"executor": "claude"}, {}),
    ({"state": "running"}, {}),
])
def test_invalid_receipt_identity_or_state_does_not_prove_death(checkpoint, record_update, receipt_update):
    root, fire_path, receipt, record = checkpoint
    fire_path.write_text(json.dumps({**record, **record_update}), encoding="utf-8")
    receipt.write_text(json.dumps({"pid": PID, "exit_code": 17, **receipt_update}), encoding="utf-8")
    assert not resume_gate.driver_verdict(root, FIRE, RUN)["dead"]


@pytest.mark.parametrize("sid", ["submitter", "usage-owner", "foreign"])
def test_a_driver_receipt_does_not_prove_another_session_dead(checkpoint, monkeypatch, sid):
    root, fire_path, _, record = checkpoint
    fire_path.write_text(json.dumps({**record, "driver_session_id": sid}), encoding="utf-8")
    monkeypatch.setattr(resume_gate, "_process_evidence", lambda *_: {
        "stable_pid": str(PID), "stable_pid_start_epoch": "123.25",
    } if sid != "foreign" else {})
    assert not resume_gate.driver_verdict(root, sid, RUN)["dead"]


def test_verified_driver_session_must_match_process_birth(checkpoint, monkeypatch):
    root, fire_path, _, record = checkpoint
    fire_path.write_text(json.dumps({**record, "driver_session_id": "native-driver"}), encoding="utf-8")
    evidence = {"stable_pid": str(PID), "stable_pid_start_epoch": "123.24"}
    monkeypatch.setattr(resume_gate, "_process_evidence", lambda *_: evidence)
    assert not resume_gate.driver_verdict(root, "native-driver", RUN)["dead"]
    evidence["stable_pid_start_epoch"] = "123.25"
    assert resume_gate.driver_verdict(root, "native-driver", RUN)["basis"] == resume_gate.TERMINAL_RECEIPT_BASIS


def test_live_process_and_other_run_never_take_over(checkpoint, monkeypatch):
    root, _, _, _ = checkpoint
    assert not resume_gate.driver_verdict(root, FIRE, "other-run")["dead"]
    assert not resume_gate.driver_verdict(root, FIRE)["dead"]
    monkeypatch.setattr(fire, "_pid_alive", lambda pid: pid == PID)
    assert not resume_gate.driver_verdict(root, FIRE, RUN)["dead"]


def test_receipt_pointer_must_name_the_exact_fire_artifact(checkpoint):
    root, fire_path, receipt, record = checkpoint
    foreign = receipt.with_name("other.json")
    foreign.write_bytes(receipt.read_bytes())
    fire_path.write_text(json.dumps({**record, "driver_receipt_path": str(foreign)}), encoding="utf-8")
    assert not resume_gate.driver_verdict(root, FIRE, RUN)["dead"]


def test_unreadable_receipt_does_not_prove_death(checkpoint):
    root, _, receipt, _ = checkpoint
    receipt.write_text("not json", encoding="utf-8")
    assert not resume_gate.driver_verdict(root, FIRE, RUN)["dead"]


def test_old_terminal_receipt_does_not_override_newest_fire(checkpoint):
    root, fire_path, _, record = checkpoint
    latest = fire_path.with_name("fresh.json")
    latest.write_text(json.dumps({**record, "fire_id": "fresh", "state": "running"}), encoding="utf-8")
    newest = fire_path.stat().st_mtime + 2
    os.utime(latest, (newest, newest))
    assert not resume_gate.driver_verdict(root, FIRE, RUN)["dead"]
