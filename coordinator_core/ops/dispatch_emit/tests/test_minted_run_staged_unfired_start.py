"""dispatch.minted_run start: a staged run with positive no-runner evidence starts; any sign of a runner keeps `run-past-minted`."""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import halted_run, minted_run, staged_stall

RUN = "warp-2026-12-17-non-claude-command-parity-60f1ae-20261217T130559-689202"
LAUNCHER = f"scratch/warp/resume-{RUN}-aaaaaa.workflow.mjs"
OLD = "2020-01-01T00:00:00Z"


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _witness(tmp_path: Path, *, stage_extra: dict | None = None, submission: dict | None = None,
             launcher: bool = True) -> Path:
    """The DoE 256 shape: staged, quiet, a submission with a null tool_use_id and transcript_path, a parked launcher."""
    (tmp_path / ".git").mkdir(exist_ok=True)
    rdir = tmp_path / "state" / "warp" / RUN
    rdir.mkdir(parents=True)
    stage = {"stage": "staged", "session_id": "sess-1", "staged_at": OLD, "last_activity_at": OLD}
    stage.update(stage_extra or {})
    (rdir / "run-stage.json").write_text(json.dumps(stage), encoding="utf-8")
    scratch = tmp_path / "scratch" / "warp"
    (scratch / RUN).mkdir(parents=True)
    (scratch / f"{RUN}.workflow.mjs").write_text("// run script\n", encoding="utf-8")
    sub = {"run_id": RUN, "session_id": "sess-1", "transcript_path": None, "tool_use_id": None,
           "script_path": f"scratch/warp/{RUN}.workflow.mjs", "sizing_rel": None, "submitted_at": 1.0}
    sub.update(submission or {})
    (scratch / RUN / "submission.json").write_text(json.dumps(sub), encoding="utf-8")
    if launcher:
        (tmp_path / LAUNCHER).write_text("// launcher\n", encoding="utf-8")
        (rdir / "refire-pending.json").write_text(
            json.dumps({"script_path": LAUNCHER, "launched_at": 1.0, "kind": "resume"}) + "\n", encoding="utf-8")
    return rdir


def _start(tmp_path: Path) -> dict:
    return minted_run._handler({"run_id": RUN, "action": "start"}, tmp_path)


def _fire_record(tmp_path: Path) -> None:
    registry = tmp_path / ".coordinator-local" / "coordinator-sessions" / "workflow-fires"
    registry.mkdir(parents=True)
    (registry / "fire-1.json").write_text(json.dumps({"run_id": RUN, "fire_id": "fire-1"}), encoding="utf-8")


def _refused(out: dict) -> bool:
    return out["ok"] is False and out["refusal"].startswith(minted_run.REFUSAL_PAST_MINTED)


def test_the_witness_shape_starts_through_the_parked_launcher(tmp_path):
    _witness(tmp_path)
    out = _start(tmp_path)
    assert out["ok"] is True and out["refusal"] is None, out
    assert out["run_script"] == LAUNCHER
    assert out["note"].startswith("staged_unfired")


def test_without_a_parked_launcher_the_run_script_starts(tmp_path):
    _witness(tmp_path, launcher=False)
    out = _start(tmp_path)
    assert out["ok"] is True, out
    assert out["run_script"] == f"scratch/warp/{RUN}.workflow.mjs"


def test_a_second_start_is_refused_once_the_first_recorded_its_driver(tmp_path, monkeypatch):
    rdir = _witness(tmp_path)
    monkeypatch.setattr(minted_run, "_record_caller_as_driver", lambda root, run_id: None)
    assert _start(tmp_path)["ok"] is True
    stage = json.loads((rdir / "run-stage.json").read_text(encoding="utf-8"))
    stage["driver_session_ids"] = ["caller-1"]
    (rdir / "run-stage.json").write_text(json.dumps(stage), encoding="utf-8")
    assert _refused(_start(tmp_path))


@pytest.mark.parametrize("case", ["tool_use_id", "transcript_path", "driver", "recent", "not_staged"])
def test_a_sign_of_a_runner_keeps_the_refusal(tmp_path, case):
    if case == "tool_use_id":
        _witness(tmp_path, submission={"tool_use_id": "toolu_1"})
    elif case == "transcript_path":
        _witness(tmp_path, submission={"transcript_path": "/t/x.jsonl"})
    elif case == "driver":
        _witness(tmp_path, stage_extra={"driver_session_ids": ["drv-1"]})
    elif case == "recent":
        _witness(tmp_path, stage_extra={"last_activity_at": _iso(time.time() - 10)})
    else:
        _witness(tmp_path, stage_extra={"stage": "executing"})
    assert _refused(_start(tmp_path))


def test_a_fire_record_keeps_the_refusal(tmp_path):
    _witness(tmp_path)
    _fire_record(tmp_path)
    assert staged_stall.fire_records_for_run(tmp_path, RUN)
    assert _refused(_start(tmp_path))


def test_a_delivered_native_handoff_keeps_the_refusal(tmp_path, monkeypatch):
    _witness(tmp_path)
    monkeypatch.setattr(staged_stall, "native_handoff_attached", lambda root, run_id: True)
    assert _refused(_start(tmp_path))


def test_a_halt_marker_keeps_the_refusal(tmp_path):
    rdir = _witness(tmp_path)
    (rdir / halted_run.HALTED_FILE).write_text(json.dumps({"status": "landed"}), encoding="utf-8")
    assert _refused(_start(tmp_path))


@pytest.mark.parametrize("damage", ["no_submission", "bad_stage_time", "bad_submission"])
def test_an_unreadable_record_keeps_the_refusal(tmp_path, damage):
    rdir = _witness(tmp_path)
    sub = tmp_path / "scratch" / "warp" / RUN / "submission.json"
    if damage == "no_submission":
        sub.unlink()
    elif damage == "bad_submission":
        sub.write_text("{not json", encoding="utf-8")
    else:
        (rdir / "run-stage.json").write_text(json.dumps({"stage": "staged", "last_activity_at": "garbage"}), encoding="utf-8")
    assert _refused(_start(tmp_path))
