"""fire_status reports a live run's step (run-stage `phase`) as `stage`, for the emitted run when the fire has one."""

from __future__ import annotations

import json
import os

import pytest

from coordinator_core.ops.dispatch_emit.ask_contract import (
    record_dir,
    stamp_run_fire,
    stamp_run_phase_at,
    write_run_stage_at,
)
from coordinator_core.ops.workflow_fire import fire

RUN = "ask-20261222T000000-aaaaaa"
EMITTED = "warp-2026-12-22-emitted-bbbbbb"
FIRE = "e" * 32


@pytest.fixture
def registry(tmp_path, monkeypatch):
    registry = tmp_path / "registry"
    registry.mkdir()
    monkeypatch.setattr(fire, "_registry_dir", lambda cwd=None: registry)
    return registry


def _fire(tmp_path, registry, state="running", **extra) -> None:
    pid = os.getpid()
    record = {"fire_id": FIRE, "pid": pid, "pid_birth": fire._pid_birth(pid), "state": state,
              "repo_root": str(tmp_path), "started_at": 1_000_000.0, "status_checked_at": 1_000_000.0, **extra}
    if state == "exited":
        record["exit_code"] = 0
    fire._write_record(fire._record_path(registry, FIRE), record)


def _run(tmp_path, run_id=RUN, stage="staged", phase="verifying"):
    rec = record_dir(tmp_path, run_id)
    rec.mkdir(parents=True)
    write_run_stage_at(rec, "staged")
    assert stamp_run_fire(tmp_path, run_id, FIRE)
    stamp_run_phase_at(rec, phase)
    if stage != "staged":
        path = rec / "run-stage.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        path.write_text(json.dumps({**data, "stage": stage}), encoding="utf-8")


def _status(tmp_path):
    return fire.fire_status(FIRE, str(tmp_path))


@pytest.mark.parametrize("state", ["running", "exited"])
@pytest.mark.parametrize("stage", ["minted", "staged"])
def test_open_run_reports_its_step_as_stage(tmp_path, registry, state, stage) -> None:
    _run(tmp_path, stage=stage)
    _fire(tmp_path, registry, state=state, run_id=RUN)

    status = _status(tmp_path)

    assert status["state"] == state
    assert status["stage"] == "verifying"


@pytest.mark.parametrize("stage", ["landed", "halted"])
def test_terminal_run_keeps_its_stage(tmp_path, registry, stage) -> None:
    _run(tmp_path, stage=stage)
    _fire(tmp_path, registry, state="exited", run_id=RUN)

    assert _status(tmp_path)["stage"] == stage


def test_unknown_phase_leaves_stage(tmp_path, registry) -> None:
    _run(tmp_path, phase="not-a-step")
    _fire(tmp_path, registry, run_id=RUN)

    assert _status(tmp_path)["stage"] == "staged"


@pytest.mark.parametrize("own", [{}, {"run_id": RUN}])
def test_emitted_root_run_step_wins(tmp_path, registry, own) -> None:
    _run(tmp_path, run_id=EMITTED, phase="committing")
    if own:
        _run(tmp_path, run_id=RUN, phase="testing")
    _fire(tmp_path, registry, emitted_root={"run_id": EMITTED}, **own)

    assert _status(tmp_path)["stage"] == "committing"


def test_emitted_run_without_a_stage_falls_back_to_the_own_run(tmp_path, registry) -> None:
    _run(tmp_path, phase="testing")
    _fire(tmp_path, registry, run_id=RUN, emitted_root={"run_id": EMITTED})

    assert _status(tmp_path)["stage"] == "testing"
