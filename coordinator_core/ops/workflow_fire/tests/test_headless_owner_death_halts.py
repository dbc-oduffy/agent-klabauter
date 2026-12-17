"""A headless fire whose owner dies before its terminal checkpoint settles failed, halts its run and retires the minted stage."""
from __future__ import annotations

import json
import os
from pathlib import Path

import psutil
import pytest

from coordinator_core.ops.dispatch_emit import failed_fire_halt, halted_run
from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage, record_dir
from coordinator_core.ops.workflow_fire import completion, fire, headless, notify

RUN = "warp-2026-12-12-owner-death-fixture-aaaaaa-20261212T000000-bbbbbb"
DEAD_PID = 2**22 + 12345
COMMITS: list = []


@pytest.fixture(autouse=True)
def _world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.setattr(halted_run, "_schedule_resume_build", lambda *_a, **_k: None)
    monkeypatch.setattr(halted_run, "find_split_trees", lambda *_a, **_k: [])
    monkeypatch.setattr(fire, "_registry_dir", lambda cwd=None: tmp_path / "fires")
    monkeypatch.setattr(completion, "recipient_ended", lambda target: False)
    COMMITS.clear()

    def commit(root, run_id, prior, reason, halted="run_failed", action=None):
        COMMITS.append((run_id, halted))
        return {"committed": True, "sha": "abc"}

    monkeypatch.setattr(failed_fire_halt, "_commit", commit)


def _stage(root: Path, stage: str = "minted") -> Path:
    rd = record_dir(root, RUN)
    rd.mkdir(parents=True, exist_ok=True)
    (rd / "run-stage.json").write_text(json.dumps({"stage": stage, "last_activity_at": "2020-01-01T00:00:00Z",
                                                   "session_id": "7a0a9cce-19da-4784-a4f7-5483c1d7fd87"}), encoding="utf-8")
    return rd


def _fire(root: Path, **extra) -> tuple:
    artifacts = root / "fires" / "headless" / "f1"
    artifacts.mkdir(parents=True, exist_ok=True)
    log = root / "fires" / "logs" / "f1.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("worker log line\n", encoding="utf-8")
    path = root / "fires" / "f1.json"
    record = {"executor": "headless", "fire_id": "f1", "state": "running", "pid": DEAD_PID, "pid_birth": 1.0,
              "repo_root": str(root), "run_id": RUN, "log_path": str(log), "reserved_at": 1.0, "started_at": 1.0,
              "driver_receipt_path": str(artifacts / "process.json"), **extra}
    headless._save_record(path, record)
    return path, record, artifacts


def test_dead_owner_with_checkpointed_child_exit_halts_the_run_and_retires_the_stage(tmp_path: Path) -> None:
    _stage(tmp_path)
    path, record, artifacts = _fire(tmp_path, runtime_exit_code=7, runtime_stderr_path=str(tmp_path / "fires" / "headless" / "f1" / "runtime.stderr"))
    (artifacts / "runtime.stderr").write_text("Execute(rm) is not an allowed token\n", encoding="utf-8")

    out = notify.refresh_record(path, record)

    assert out["state"] == "exited" and out["exit_code"] == 7 and "exit_code_unrecoverable" not in out
    assert "Execute(rm)" in out["stderr_tail"]
    assert out["outcome"] in failed_fire_halt.UNLANDED_OUTCOMES and out["outcome"] != "unknown"
    marker = halted_run._read(record_dir(tmp_path, RUN))
    assert marker["status"] == "halted"
    assert read_run_stage(tmp_path, RUN)["stage"] == "halted"
    failed_fire_halt.join_commits()
    assert COMMITS == [(RUN, marker["halted"])]
    assert fire._read_record(path)["unlanded_halt"]["runs"] == [RUN]

    before = (record_dir(tmp_path, RUN) / "halted.json").read_bytes()
    notify.refresh_record(path, fire._read_record(path))
    failed_fire_halt.join_commits()
    assert (record_dir(tmp_path, RUN) / "halted.json").read_bytes() == before
    assert COMMITS == [(RUN, marker["halted"])]


def test_dead_owner_without_a_child_checkpoint_reports_unrecoverable_and_reads_the_worker_log(tmp_path: Path) -> None:
    _stage(tmp_path)
    path, record, _ = _fire(tmp_path)

    out = notify.refresh_record(path, record)

    assert out["exit_code"] is None and out["exit_code_unrecoverable"]
    assert out["stderr_tail"] == "worker log line"
    assert out["outcome"] == "failed"
    assert halted_run._read(record_dir(tmp_path, RUN))["status"] == "halted"
    assert read_run_stage(tmp_path, RUN)["stage"] == "halted"


def test_dead_owner_exit_code_falls_back_to_the_driver_receipt(tmp_path: Path) -> None:
    _stage(tmp_path)
    path, record, artifacts = _fire(tmp_path)
    (artifacts / "process.json").write_text(json.dumps({"pid": DEAD_PID, "exit_code": 3}), encoding="utf-8")

    out = notify.refresh_record(path, record)

    assert out["exit_code"] == 3 and "exit_code_unrecoverable" not in out


def test_the_refresh_read_view_writes_nothing(tmp_path: Path) -> None:
    rd = _stage(tmp_path)
    path, record, _ = _fire(tmp_path, runtime_exit_code=2)
    before = path.read_bytes()

    view = notify._refresh_headless(record)

    assert view["exit_code"] == 2 and view["outcome"] == "failed"
    assert path.read_bytes() == before
    assert halted_run._read(rd) is None and read_run_stage(tmp_path, RUN)["stage"] == "minted"


def test_a_live_owner_is_left_untouched(tmp_path: Path) -> None:
    _stage(tmp_path)
    path, record, _ = _fire(tmp_path, pid=os.getpid(), pid_birth=psutil.Process().create_time())
    before = path.read_bytes()

    assert notify.refresh_record(path, record) == record
    assert path.read_bytes() == before
    assert halted_run._read(record_dir(tmp_path, RUN)) is None
    assert read_run_stage(tmp_path, RUN)["stage"] == "minted"


def test_a_record_with_a_terminal_checkpoint_is_not_rewritten_or_halted(tmp_path: Path) -> None:
    _stage(tmp_path)
    path, record, _ = _fire(tmp_path, state="exited", exit_code=0, outcome="clean",
                            outcome_basis="headless workflow returned and terminal action accepted")
    before = path.read_bytes()

    out = notify.refresh_record(path, record)

    assert out["outcome"] == "clean" and out["exit_code"] == 0
    assert path.read_bytes() == before
    assert halted_run._read(record_dir(tmp_path, RUN)) is None
    assert read_run_stage(tmp_path, RUN)["stage"] == "minted"


def test_a_non_unlanded_headless_exit_is_not_halted_by_the_dead_owner_admit(tmp_path: Path) -> None:
    _stage(tmp_path)
    path, record, _ = _fire(tmp_path, state="exited", exit_code=1, outcome="failed",
                            outcome_basis="headless executor error")

    notify.refresh_record(path, record)

    assert halted_run._read(record_dir(tmp_path, RUN)) is None
    assert read_run_stage(tmp_path, RUN)["stage"] == "minted"


def _artifacts_dir(root: Path) -> Path:
    d = root / "fires" / "headless" / "f1"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _journal(artifacts: Path, at: float) -> Path:
    journal = artifacts / "journal.jsonl"
    journal.write_text('{"type": "started"}\n', encoding="utf-8")
    os.utime(journal, (at, at))
    return journal


def test_replay_c5c24bdb_an_in_flight_warm_op_on_the_retired_server_keeps_the_restart_clause(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _stage(tmp_path)
    artifacts = _artifacts_dir(tmp_path)
    path, record, _ = _fire(tmp_path, journal_path=str(_journal(artifacts, 1_000_000.0)))
    (artifacts / "warm_route.json").write_text(
        json.dumps({"op": "dispatch.terminal_commit", "route": "in-flight", "started_at": 1_000_100.0}), encoding="utf-8")
    monkeypatch.setattr(notify, "_warm_start_epoch", lambda: 1_000_600.0)

    out = notify.refresh_record(path, record)

    marker = halted_run._read(record_dir(tmp_path, RUN))
    assert f"owner pid {DEAD_PID} gone" in marker["reason"]
    assert "warm server restarted at 1970-01-12T13:56:40Z" in marker["reason"]
    assert out["owner_death_cause"]["warm_restart_at"] == "1970-01-12T13:56:40Z"


def test_replay_03410a8c_a_later_warm_boot_with_no_in_flight_op_is_not_blamed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _stage(tmp_path)
    artifacts = _artifacts_dir(tmp_path)
    path, record, _ = _fire(tmp_path, journal_path=str(_journal(artifacts, 1_000_000.0)))
    monkeypatch.setattr(notify, "_warm_start_epoch", lambda: 1_000_600.0)

    out = notify.refresh_record(path, record)

    reason = halted_run._read(record_dir(tmp_path, RUN))["reason"]
    assert f"owner pid {DEAD_PID} gone" in reason and "warm server restarted" not in reason
    assert "warm_restart_at" not in out["owner_death_cause"]


def test_a_settled_warm_route_is_not_an_in_flight_op(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    artifacts = _artifacts_dir(tmp_path)
    (artifacts / "warm_route.json").write_text(json.dumps({"route": "warm", "started_at": 1_000_100.0}), encoding="utf-8")
    monkeypatch.setattr(notify, "_warm_start_epoch", lambda: 1_000_600.0)

    cause = notify.owner_death_cause({"pid": 1, "driver_receipt_path": str(artifacts / "process.json")})

    assert "warm_restart_at" not in cause


def test_an_in_flight_op_begun_after_the_warm_boot_is_not_blamed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    artifacts = _artifacts_dir(tmp_path)
    (artifacts / "warm_route.json").write_text(json.dumps({"route": "in-flight", "started_at": 1_000_700.0}), encoding="utf-8")
    monkeypatch.setattr(notify, "_warm_start_epoch", lambda: 1_000_600.0)

    cause = notify.owner_death_cause({"pid": 1, "driver_receipt_path": str(artifacts / "process.json")})

    assert "warm_restart_at" not in cause


def test_a_signal_exit_at_or_after_the_retire_keeps_the_clause_and_an_earlier_one_names_its_reason(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    artifacts = _artifacts_dir(tmp_path)
    receipt = artifacts / "process.json"
    record = {"pid": 1, "driver_receipt_path": str(receipt)}
    monkeypatch.setattr(notify, "_warm_start_epoch", lambda: 1_000_600.0)

    receipt.write_text(json.dumps({"exit_reason": {"kind": "signal", "detail": "SIGTERM", "at": 1_000_601.0}}), encoding="utf-8")
    assert "warm_restart_at" in notify.owner_death_cause(record)

    receipt.write_text(json.dumps({"exit_reason": {"kind": "signal", "detail": "SIGTERM", "at": 1_000_500.0}}), encoding="utf-8")
    cause = notify.owner_death_cause(record)
    assert "warm_restart_at" not in cause and "exit reason signal: SIGTERM" in cause["text"]

    receipt.write_text(json.dumps({"exit_reason": {"kind": "exception", "detail": "boom", "at": 1_000_700.0}}), encoding="utf-8")
    cause = notify.owner_death_cause(record)
    assert "warm_restart_at" not in cause and "exit reason exception: boom" in cause["text"]


def test_dead_owner_halt_does_not_blame_a_warm_restart_that_predates_the_last_event(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _stage(tmp_path)
    path, record, _ = _fire(tmp_path, journal_path=str(_journal(_artifacts_dir(tmp_path), 1_000_000.0)))
    monkeypatch.setattr(notify, "_warm_start_epoch", lambda: 999_000.0)

    notify.refresh_record(path, record)

    reason = halted_run._read(record_dir(tmp_path, RUN))["reason"]
    assert f"owner pid {DEAD_PID} gone" in reason and "warm server restarted" not in reason


def test_dead_owner_halt_always_carries_a_next_action_without_a_resolvable_sizing(tmp_path: Path) -> None:
    _stage(tmp_path)
    path, record, _ = _fire(tmp_path)

    notify.refresh_record(path, record)

    action = halted_run._read(record_dir(tmp_path, RUN))["next_action"]
    assert action and RUN in json.dumps(action)


def test_dead_owner_halt_carries_the_refire_next_action_with_a_resolvable_sizing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rd = _stage(tmp_path)
    monkeypatch.setattr(failed_fire_halt, "_token_sizing", lambda _root, _run: "state/sizings/2026-12/fixture.yaml")
    path, record, _ = _fire(tmp_path)

    notify.refresh_record(path, record)

    action = halted_run._read(rd)["next_action"]
    assert action and "state/sizings/2026-12/fixture.yaml" in json.dumps(action)
