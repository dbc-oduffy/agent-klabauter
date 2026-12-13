"""halt_driver_state joins a halted marker to its fire driver's liveness, using a real child process."""
from __future__ import annotations

import subprocess
import sys

import pytest

from coordinator_core.ops.dispatch_emit import halted_run
from coordinator_core.ops.dispatch_emit.halt_driver_liveness import halt_driver_state
from coordinator_core.ops.workflow_fire import fire, session_runs

RUN = "ask-20261213T000000-aaaaaa"
FIRE = "f" * 32


@pytest.fixture
def registry(tmp_path, monkeypatch):
    registry = tmp_path / "registry"
    registry.mkdir()
    monkeypatch.setattr(fire, "_registry_dir", lambda cwd=None: registry)
    session_runs._FIRE_INDEX.clear()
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


def _write(registry, pid, state="running", fire_id=FIRE, run_id=RUN):
    record = {"fire_id": fire_id, "pid": pid, "pid_birth": fire._pid_birth(pid), "state": state,
              "run_id": run_id, "started_at": 1_000_000.0}
    fire._write_record(fire._record_path(registry, fire_id), record)


def _marker(**extra):
    return {"status": "halted", halted_run.HALT_FIRE_FIELD: FIRE, **extra}


def test_live_child_is_live_then_gone_after_exit(tmp_path, registry, child):
    _write(registry, child.pid)
    live = halt_driver_state(tmp_path, RUN, _marker())
    assert live["state"] == "live" and live["fire_id"] == FIRE
    child.kill()
    child.wait()
    gone = halt_driver_state(tmp_path, RUN, _marker())
    assert gone["state"] == "gone" and gone["fire_id"] == FIRE


def test_terminal_fire_state_is_gone_even_with_a_live_pid(tmp_path, registry, child):
    _write(registry, child.pid, state="exited")
    assert halt_driver_state(tmp_path, RUN, _marker())["state"] == "gone"


def test_marker_without_fire_id_resolves_the_unique_registry_owner(tmp_path, registry, child):
    _write(registry, child.pid)
    answer = halt_driver_state(tmp_path, RUN, {"status": "halted"})
    assert answer["state"] == "live" and answer["fire_id"] == FIRE
    assert "registry scan" in answer["reason"]


def test_no_resolvable_fire_is_unknown(tmp_path, registry):
    answer = halt_driver_state(tmp_path, RUN, {"status": "halted"})
    assert answer["state"] == "unknown" and answer["fire_id"] is None


def test_unreadable_record_is_unknown(tmp_path, registry):
    answer = halt_driver_state(tmp_path, RUN, _marker())
    assert answer["state"] == "unknown" and answer["fire_id"] == FIRE
    assert "unreadable" in answer["reason"]


def test_supplied_record_is_used_without_a_registry_read(tmp_path, registry, child, monkeypatch):
    monkeypatch.setattr(fire, "_read_record", lambda path: pytest.fail("record re-read"))
    record = {"fire_id": FIRE, "pid": child.pid, "pid_birth": fire._pid_birth(child.pid), "state": "running"}
    assert halt_driver_state(tmp_path, RUN, _marker(), record=record)["state"] == "live"


def test_a_probe_exception_is_unknown_naming_the_class(tmp_path, registry, child, monkeypatch):
    _write(registry, child.pid)

    def boom(record):
        raise OSError("denied")

    monkeypatch.setattr(fire, "_driver_live", boom)
    answer = halt_driver_state(tmp_path, RUN, _marker())
    assert answer["state"] == "unknown" and "OSError" in answer["reason"]


def test_non_mapping_marker_never_raises(tmp_path, registry):
    assert halt_driver_state(tmp_path, RUN, None)["state"] == "unknown"  # type: ignore[arg-type]
