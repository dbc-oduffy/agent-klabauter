"""A fire record unreadable or owner-field-poor at warm restart never settles a live PID+birth dead."""
from __future__ import annotations

import json
import os
from pathlib import Path

import psutil
import pytest

from coordinator_core.ops.dispatch_emit import halted_run
from coordinator_core.ops.workflow_fire import fire, headless, notify
from coordinator_core.warm import live_runs, owner_liveness

FID = "f1"
RUN_ID = "run-1"


@pytest.fixture(autouse=True)
def _world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.setattr(fire, "_registry_dir", lambda cwd=None: tmp_path / "fires")
    monkeypatch.setattr(owner_liveness, "_live_descendant", lambda pid: False)


def _running_fire(tmp_path: Path, **extra) -> Path:
    log = tmp_path / "fires" / "logs" / f"{FID}.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("worker log line\n", encoding="utf-8")
    os.utime(log, (1_000_000.0, 1_000_000.0))
    path = tmp_path / "fires" / f"{FID}.json"
    record = {"executor": "headless", "fire_id": FID, "run_id": RUN_ID, "state": "running", "pid": os.getpid(),
              "pid_birth": psutil.Process().create_time(), "log_path": str(log), "reserved_at": 1.0,
              "started_at": 1.0, **extra}
    headless._save_record(path, record)
    return path


def _never_dead(path: Path) -> None:
    stored = fire._read_record(path)
    assert stored is None or stored.get("outcome_basis") != notify.DEAD_OWNER_BASIS


def test_reread_returns_none_after_the_first_read_keeps_a_live_owner_running(tmp_path, monkeypatch) -> None:
    path = _running_fire(tmp_path)
    real = fire._read_record
    calls = {"n": 0}

    def flaky(p):
        calls["n"] += 1
        return real(p) if calls["n"] == 1 else None

    monkeypatch.setattr(fire, "_read_record", flaky)
    assert fire.fire_status(FID)["state"] == "running"
    monkeypatch.setattr(fire, "_read_record", real)
    _never_dead(path)


def test_reread_raising_oserror_keeps_a_live_owner_running(tmp_path, monkeypatch) -> None:
    path = _running_fire(tmp_path)
    real = fire._read_record
    calls = {"n": 0}

    def flaky(p):
        calls["n"] += 1
        if calls["n"] == 1:
            return real(p)
        raise OSError("sharing violation")

    monkeypatch.setattr(fire, "_read_record", flaky)
    try:
        status = fire.fire_status(FID)
    except OSError:
        status = None
    assert status is None or status["state"] == "running"
    monkeypatch.setattr(fire, "_read_record", real)
    _never_dead(path)


def test_record_without_notify_owner_fields_reads_the_recorded_pid_and_birth(tmp_path) -> None:
    path = _running_fire(tmp_path)
    record = fire._read_record(path)
    assert "notify_owner_pid" not in record and "notify_owner_birth" not in record
    assert notify._headless_owner_verdict(record) == "live"
    assert fire.fire_status(FID)["state"] == "running"
    _never_dead(path)


def test_truncated_json_is_not_found_never_a_dead_settle(tmp_path) -> None:
    path = _running_fire(tmp_path)
    text = path.read_text(encoding="utf-8")
    path.write_text(text[: len(text) // 2], encoding="utf-8")
    assert fire.fire_status(FID) is None
    assert "headless owner exited" not in path.read_text(encoding="utf-8")


def test_stale_dead_owner_settle_on_a_live_pid_birth_is_retracted(tmp_path) -> None:
    path = _running_fire(tmp_path, state="exited", outcome="failed", exit_code=None,
                         outcome_basis=notify.DEAD_OWNER_BASIS)
    status = fire.fire_status(FID)
    assert status["state"] == "running"
    _never_dead(path)


def _stage(monkeypatch, fires) -> None:
    monkeypatch.setattr(live_runs, "_read_stage", lambda rec: {"stage": "build"})
    monkeypatch.setattr(live_runs, "_minted_without_fire_past_grace", lambda *a: False)
    monkeypatch.setattr(halted_run, "_fire_records", lambda root: fires)


def test_run_owner_holds_a_readable_live_pid_birth(tmp_path, monkeypatch) -> None:
    path = _running_fire(tmp_path)
    _stage(monkeypatch, [fire._read_record(path)])
    assert live_runs.run_owner_holds(tmp_path, RUN_ID) is True
    assert live_runs.run_owner_basis(tmp_path, RUN_ID) == "pid+birth"


@pytest.mark.parametrize("unreadable", [None, True, "raise"])
def test_unreadable_fire_registry_is_never_a_dead_owner(tmp_path, monkeypatch, unreadable) -> None:
    _running_fire(tmp_path)
    if unreadable == "raise":
        def boom(root):
            raise OSError("registry unreadable")
        _stage(monkeypatch, [])
        monkeypatch.setattr(halted_run, "_fire_records", boom)
    else:
        _stage(monkeypatch, unreadable)
    state, _ = live_runs._owner_state(tmp_path, RUN_ID, {"stage": "build"})
    assert state != "dead"
    held, basis = live_runs.run_holds_paths(tmp_path, RUN_ID)
    assert held is True and basis != "owner-dead"


def test_pid_without_a_birth_in_the_registry_is_never_dead(tmp_path, monkeypatch) -> None:
    path = _running_fire(tmp_path)
    record = {k: v for k, v in fire._read_record(path).items() if k != "pid_birth"}
    _stage(monkeypatch, [record])
    state, _ = live_runs._owner_state(tmp_path, RUN_ID, {"stage": "build"})
    assert state != "dead"


def test_a_real_dead_pid_still_settles_dead(tmp_path, monkeypatch) -> None:
    path = _running_fire(tmp_path, pid_birth=psutil.Process().create_time() - 100.0)
    status = fire.fire_status(FID)
    assert status["state"] == "exited" and status["outcome_basis"] == notify.DEAD_OWNER_BASIS
    assert fire._read_record(path)["outcome_basis"] == notify.DEAD_OWNER_BASIS
    assert json.loads(path.read_text(encoding="utf-8"))["state"] == "exited"
