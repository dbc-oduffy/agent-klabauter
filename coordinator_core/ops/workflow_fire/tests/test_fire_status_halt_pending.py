"""fire_status reports halt_pending and stage "halting" while a halted run's fire driver is alive, using a real child."""
from __future__ import annotations

import subprocess
import sys

import pytest

from coordinator_core.ops.dispatch_emit import ask_contract, halted_run
from coordinator_core.ops.workflow_fire import fire

RUN = "ask-20261213T000000-bbbbbb"
FIRE = "d" * 32


@pytest.fixture
def registry(tmp_path, monkeypatch):
    registry = tmp_path / "registry"
    registry.mkdir()
    monkeypatch.setattr(fire, "_registry_dir", lambda cwd=None: registry)
    return registry


@pytest.fixture
def child():
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(120)"],
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        yield proc
    finally:
        proc.kill()
        proc.wait()


def _fire(tmp_path, registry, pid, state="running") -> None:
    record = {"fire_id": FIRE, "pid": pid, "pid_birth": fire._pid_birth(pid), "state": state, "run_id": RUN,
              "repo_root": str(tmp_path), "started_at": 1_000_000.0, "status_checked_at": 1_000_000.0}
    fire._write_record(fire._record_path(registry, FIRE), record)


def _halt(tmp_path, **extra) -> None:
    run_dir = tmp_path / ask_contract.RECORD_DIR_ROOT / RUN
    run_dir.mkdir(parents=True, exist_ok=True)
    halted_run._write(run_dir, {"status": halted_run.STATUS_HALTED, "halted": "no_ready_plan",
                                halted_run.HALT_FIRE_FIELD: FIRE, **extra})


def test_halted_marker_with_live_driver_reports_halt_pending(tmp_path, registry, child) -> None:
    _fire(tmp_path, registry, child.pid)
    _halt(tmp_path)

    status = fire.fire_status(FIRE, str(tmp_path))

    assert status["state"] == "running"
    assert status["stage"] == "halting"
    assert status["halt_pending"]["halted"] == "no_ready_plan"
    assert FIRE in status["halt_pending"]["reason"]


def test_no_marker_leaves_the_reply_unchanged(tmp_path, registry, child) -> None:
    _fire(tmp_path, registry, child.pid)

    status = fire.fire_status(FIRE, str(tmp_path))

    assert status["state"] == "running"
    assert "halt_pending" not in status
    assert status.get("stage") != "halting"


def test_halted_marker_after_the_driver_exits_is_not_pending(tmp_path, registry, child) -> None:
    _fire(tmp_path, registry, child.pid)
    _halt(tmp_path)
    child.kill()
    child.wait()

    status = fire.fire_status(FIRE, str(tmp_path))

    assert "halt_pending" not in status
    assert status.get("stage") != "halting"


def test_exited_fire_with_a_halted_marker_is_not_pending(tmp_path, registry, child) -> None:
    _fire(tmp_path, registry, child.pid, state="exited")
    _halt(tmp_path)

    assert "halt_pending" not in fire.fire_status(FIRE, str(tmp_path))


def test_a_non_halted_marker_is_not_pending(tmp_path, registry, child) -> None:
    _fire(tmp_path, registry, child.pid)
    _halt(tmp_path, status=halted_run.STATUS_RESUMED)

    assert "halt_pending" not in fire.fire_status(FIRE, str(tmp_path))


def test_an_unreadable_marker_never_fails_fire_status(tmp_path, registry, child) -> None:
    _fire(tmp_path, registry, child.pid)
    run_dir = tmp_path / ask_contract.RECORD_DIR_ROOT / RUN
    run_dir.mkdir(parents=True)
    (run_dir / halted_run.HALTED_FILE).write_text("{not json", encoding="utf-8")

    status = fire.fire_status(FIRE, str(tmp_path))

    assert status["state"] == "running" and "halt_pending" not in status
