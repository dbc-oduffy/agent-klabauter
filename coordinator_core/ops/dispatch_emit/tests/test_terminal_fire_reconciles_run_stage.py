"""A terminal fire reconciles a `staged`/`executing` run-stage.json to `halted` via `dispatch.run_terminality`."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

from coordinator_core.ops.dispatch_emit import ask_contract, halted_run
from coordinator_core.ops.dispatch_emit import run_terminality as op
from coordinator_core.ops.workflow_fire import fire, session_runs

RUN = "warp-demo-20261101T000000-abc123"
FIRE = "f" * 32
RESUMED_WEDGED = "resumed with no live fire; recover via dispatch.resume_paused"


@pytest.fixture
def record(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir()
    rec = tmp_path / ask_contract.RECORD_DIR_ROOT / RUN
    rec.mkdir(parents=True)
    return rec


@pytest.fixture(autouse=True)
def registry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    registry = tmp_path / "fire-registry"
    registry.mkdir()
    monkeypatch.setattr(fire, "_registry_dir", lambda cwd=None: registry)
    monkeypatch.setattr(halted_run, "fire_live", lambda root, run_id, since=None: False)
    session_runs._FIRE_INDEX.clear()
    return registry


def _fire(registry: Path, state: str, pid: int = 2**22 + 12345) -> None:
    fire._write_record(
        fire._record_path(registry, FIRE),
        {"fire_id": FIRE, "pid": pid, "pid_birth": fire._pid_birth(pid), "state": state, "run_id": RUN, "started_at": 1_000_000.0},
    )


def _stage(record: Path, **fields) -> None:
    (record / "run-stage.json").write_text(json.dumps(fields), encoding="utf-8")


def _stage_now(record: Path) -> dict:
    return json.loads((record / "run-stage.json").read_text(encoding="utf-8"))


def _call(root: Path) -> dict:
    return op._handler({"run_dir": f"{ask_contract.RECORD_DIR_ROOT}/{RUN}"}, root)


@pytest.mark.parametrize("stage", ["staged", "executing"])
def test_terminal_fire_reconciles_a_resumed_marker_to_halted(tmp_path, record, registry, stage) -> None:
    halted_run._write(record, {"status": halted_run.STATUS_HALTED, "halted": RUN, "sizing_rel": None})
    assert halted_run.mark_resumed(record)
    _stage(record, stage=stage, fire_id=FIRE)
    _fire(registry, "exited")
    reply = _call(tmp_path)
    assert (reply["terminal"], reply["resumable"], reply["reason"]) == (False, True, RESUMED_WEDGED)
    assert _stage_now(record)["stage"] == "halted"
    assert _stage_now(record)["fire_id"] == FIRE


def test_terminal_fire_reconciles_a_halted_marker_stage(tmp_path, record, registry) -> None:
    halted_run._write(record, {"status": halted_run.STATUS_HALTED, "halted": RUN, "sizing_rel": None})
    _stage(record, stage="executing", fire_id=FIRE)
    _fire(registry, "exited")
    assert _call(tmp_path)["terminal"] is True
    assert _stage_now(record)["stage"] == "halted"


def test_live_fire_record_keeps_the_stage(tmp_path, record, registry) -> None:
    halted_run._write(record, {"status": halted_run.STATUS_HALTED, "halted": RUN, "sizing_rel": None})
    assert halted_run.mark_resumed(record)
    _stage(record, stage="executing", fire_id=FIRE)
    _fire(registry, "running", pid=os.getpid())
    assert _call(tmp_path)["reason"] == "resumed by a successor run"
    assert _stage_now(record)["stage"] == "executing"


def test_unreadable_fire_record_keeps_the_stage(tmp_path, record) -> None:
    halted_run._write(record, {"status": halted_run.STATUS_HALTED, "halted": RUN, "sizing_rel": None})
    assert halted_run.mark_resumed(record)
    _stage(record, stage="executing", fire_id=FIRE)
    assert _call(tmp_path)["reason"] == "resumed by a successor run"
    assert _stage_now(record)["stage"] == "executing"


def test_a_fire_registry_that_reads_live_keeps_the_stage(tmp_path, record, registry, monkeypatch) -> None:
    halted_run._write(record, {"status": halted_run.STATUS_HALTED, "halted": RUN, "sizing_rel": None})
    assert halted_run.mark_resumed(record)
    _stage(record, stage="executing", fire_id=FIRE)
    _fire(registry, "exited")
    monkeypatch.setattr(halted_run, "fire_live", lambda root, run_id, since=None: True)
    assert _call(tmp_path)["reason"] == "resumed by a successor run"
    assert _stage_now(record)["stage"] == "executing"


def test_a_stage_without_a_fire_id_is_not_reconciled(tmp_path, record, registry) -> None:
    _stage(record, stage="staged")
    assert halted_run.reconcile_terminal_fire_stage(record, tmp_path) is False
    assert _stage_now(record)["stage"] == "staged"


def test_reconcile_reports_true_once_then_idempotent(tmp_path, record, registry) -> None:
    _stage(record, stage="executing", fire_id=FIRE)
    _fire(registry, "exited")
    assert halted_run.reconcile_terminal_fire_stage(record, tmp_path) is True
    assert halted_run.reconcile_terminal_fire_stage(record, tmp_path) is False
    assert _stage_now(record)["stage"] == "halted"
