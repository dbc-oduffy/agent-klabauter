"""Recovery consumes only terminal receipts from the headless driver it owns, and a default refire takes over
a run whose recorded driver has such a receipt and a dead pid."""

import json
import os

import pytest

from coordinator_core import session_hub_path
from coordinator_core.hooks.tests.test_submit_engine_ask_resume_gate import (  # noqa: F401
    dead_pid,
    iso_liveness,
)
from coordinator_core.ops.dispatch_emit import ask_contract, op, resume_gate
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.resume_gate import TAKEOVER_LOG, TERMINAL_FIRE_BASIS, TERMINAL_RECEIPT_BASIS
from coordinator_core.ops.dispatch_emit.tests.test_refire_inherits_halted_base import (  # noqa: F401
    REL,
    WARP,
    _halt,
    composed,
    repo,
)
from coordinator_core.ops.workflow_fire import fire, headless
from coordinator_core.session import liveness
from coordinator_core.session_hub_path import hub_for_common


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
    assert resume_gate.driver_verdict(root, FIRE, RUN)["basis"] != resume_gate.TERMINAL_RECEIPT_BASIS


@pytest.mark.parametrize("sid", ["submitter", "usage-owner", "foreign"])
def test_a_driver_receipt_does_not_prove_another_session_dead(checkpoint, monkeypatch, sid):
    root, fire_path, _, record = checkpoint
    fire_path.write_text(json.dumps({**record, "driver_session_id": sid}), encoding="utf-8")
    monkeypatch.setattr(resume_gate, "_process_evidence", lambda *_: {
        "stable_pid": str(PID), "stable_pid_start_epoch": "123.25",
    } if sid != "foreign" else {})
    assert resume_gate.driver_verdict(root, sid, RUN)["basis"] != resume_gate.TERMINAL_RECEIPT_BASIS


def test_verified_driver_session_must_match_process_birth(checkpoint, monkeypatch):
    root, fire_path, _, record = checkpoint
    fire_path.write_text(json.dumps({**record, "driver_session_id": "native-driver"}), encoding="utf-8")
    evidence = {"stable_pid": str(PID), "stable_pid_start_epoch": "123.24"}
    monkeypatch.setattr(resume_gate, "_process_evidence", lambda *_: evidence)
    assert resume_gate.driver_verdict(root, "native-driver", RUN)["basis"] != resume_gate.TERMINAL_RECEIPT_BASIS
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
    assert resume_gate.driver_verdict(root, FIRE, RUN)["basis"] != resume_gate.TERMINAL_RECEIPT_BASIS


def test_unreadable_receipt_does_not_prove_death(checkpoint):
    root, _, receipt, _ = checkpoint
    receipt.write_text("not json", encoding="utf-8")
    assert resume_gate.driver_verdict(root, FIRE, RUN)["basis"] != resume_gate.TERMINAL_RECEIPT_BASIS


def test_old_terminal_receipt_does_not_override_newest_fire(checkpoint):
    root, fire_path, _, record = checkpoint
    latest = fire_path.with_name("fresh.json")
    latest.write_text(json.dumps({**record, "fire_id": "fresh", "state": "running"}), encoding="utf-8")
    newest = fire_path.stat().st_mtime + 2
    os.utime(latest, (newest, newest))
    assert not resume_gate.driver_verdict(root, FIRE, RUN)["dead"]


DRIVER = "01a24055"


def _integration(test):
    return pytest.mark.complete(pytest.mark.usefixtures("iso_liveness")(test))


def _drive(repo):
    return op._dispatch_emit({"ask": True, "sizing_path": REL, "session_id": "s1"}, repo_root=repo)


def _stage(repo):
    (record_dir(repo, WARP) / "run-stage.json").write_text(
        json.dumps({"stage": "commit", "session_id": DRIVER}), encoding="utf-8")


def _fire(repo, receipt, run_id=WARP, pid=None):
    registry = hub_for_common(repo / ".git") / "workflow-fires"
    home = registry / "headless" / DRIVER
    home.mkdir(parents=True, exist_ok=True)
    if receipt is not None:
        (home / "process.json").write_text(
            receipt if isinstance(receipt, str) else json.dumps(receipt), encoding="utf-8")
    (registry / f"{DRIVER}.json").write_text(json.dumps({
        "fire_id": DRIVER, "run_id": run_id, "executor": "headless", "state": "exited",
        "pid": pid if pid is not None else dead_pid(), "driver_receipt_path": str(home / "process.json"),
    }), encoding="utf-8")


def _rows(repo) -> list:
    path = record_dir(repo, WARP) / TAKEOVER_LOG
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def _halted(repo):
    _halt(repo, WARP, "a" * 40)
    _stage(repo)


@_integration
def test_a_terminal_receipt_with_a_dead_pid_is_taken_over_by_a_default_refire(repo, composed):
    _halted(repo)
    pid = dead_pid()
    _fire(repo, {"pid": pid, "exit_code": 1}, pid=pid)
    assert _drive(repo)["run_id"] == WARP
    (row,) = _rows(repo)
    assert (row["from_session"], row["to_session"], row["automatic"]) == (DRIVER, "s1", True)
    assert row["liveness_basis"] == TERMINAL_RECEIPT_BASIS
    assert row["evidence"]["pid"] == pid and row["evidence"]["exit_code"] == 1
    assert row["evidence"]["receipt"].endswith("process.json")


@_integration
def test_a_live_pid_in_a_terminal_receipt_is_refused(repo, composed):
    _halted(repo)
    _fire(repo, {"pid": os.getpid(), "exit_code": 0}, pid=os.getpid())
    with pytest.raises(ValueError, match="takeover"):
        _drive(repo)
    assert _rows(repo) == []


@_integration
@pytest.mark.parametrize("receipt", [
    {"pid": 0, "exit_code": None},
    {"pid": 0},
    "not json",
    {"exit_code": 0},
    None,
])
def test_a_non_terminal_or_unreadable_receipt_is_refused(repo, composed, receipt):
    _halted(repo)
    pid = dead_pid()
    if isinstance(receipt, dict) and "pid" in receipt:
        receipt = {**receipt, "pid": pid}
    _fire(repo, receipt, pid=pid)
    assert _drive(repo)["run_id"] == WARP
    (row,) = _rows(repo)
    assert row["liveness_basis"] == TERMINAL_FIRE_BASIS != TERMINAL_RECEIPT_BASIS


@_integration
def test_a_receipt_of_another_run_is_not_evidence(repo, composed):
    _halted(repo)
    pid = dead_pid()
    _fire(repo, {"pid": pid, "exit_code": 1}, run_id="warp-other", pid=pid)
    with pytest.raises(ValueError, match="could not be proven dead"):
        _drive(repo)
    assert _rows(repo) == []


@_integration
def test_driver_verdict_without_a_run_id_never_reads_a_receipt(repo, composed):
    _halted(repo)
    pid = dead_pid()
    _fire(repo, {"pid": pid, "exit_code": 1}, pid=pid)
    assert resume_gate.driver_verdict(repo, DRIVER)["dead"] is False
    verdict = resume_gate.driver_verdict(repo, DRIVER, WARP)
    assert verdict["dead"] is True and verdict["basis"] == TERMINAL_RECEIPT_BASIS
