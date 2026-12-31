"""An abandoned-and-reaped run id produces no emit-status, stage-wait-status or stall advisory line; a deferred reap shows as deferred with its remedy."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.hooks import postuse_advisory_dispatch as hook
from coordinator_core.ops.dispatch_emit import emit_status, halted_run, minted_run, stage_wait_status

REAPED = "ask-20261202T120000-461dbd"
DEFERRED = "ask-20261202T120000-db2229"


def _repo(tmp_path: Path, run_id: str, *, outcome: bool = True) -> Path:
    (tmp_path / ".git").mkdir(exist_ok=True)
    rdir = tmp_path / "state" / "warp" / run_id
    rdir.mkdir(parents=True)
    (rdir / "run-stage.json").write_text(json.dumps({"stage": "minted"}), encoding="utf-8")
    (tmp_path / "state" / "warp" / f"{run_id}.workflow.mjs").write_text("// script", encoding="utf-8")
    (rdir / "emit-liveness.json").write_text(json.dumps({"pid": 99999999}), encoding="utf-8")
    halted_run.write_halt_marker(rdir, halted="abandoned", sizing_rel=None, reason=minted_run.ABANDON_REASON)
    if outcome:
        out = tmp_path / "state" / "run-evidence" / run_id
        out.mkdir(parents=True)
        (out / "outcome.json").write_text(json.dumps({"state": "abandoned"}), encoding="utf-8")
    return rdir


def _defer(root: Path, run_id: str) -> None:
    minted_run._write_deferred_abandon(root, run_id, "live-workflow", "live-workflow")


def test_a_reaped_run_has_no_emit_status_line(tmp_path):
    _repo(tmp_path, REAPED)
    out = emit_status.emit_status(tmp_path, REAPED)
    assert out["state"] == "none"
    assert out["refusal"] is None and out["recovery"] is None and out["pid"] is None


def test_a_halt_marker_alone_retires_the_id(tmp_path):
    _repo(tmp_path, REAPED, outcome=False)
    assert emit_status.abandonment_view(tmp_path, REAPED) == {"abandonment": "accepted"}


def test_a_reaped_run_has_no_stage_wait_status_line(tmp_path):
    _repo(tmp_path, REAPED)
    out = stage_wait_status.stage_wait_status({"run_id": REAPED}, tmp_path)
    assert out["exit_code"] == 0 and out["status"] == "none" and out["blockers"] == []
    assert "remedy" not in out and "flag" not in out


def test_a_deferred_reap_shows_deferred_with_its_remedy(tmp_path, monkeypatch):
    _repo(tmp_path, DEFERRED)
    _defer(tmp_path, DEFERRED)
    monkeypatch.setattr(minted_run, "_stage_live", lambda root, run_id: True)
    view = emit_status.abandonment_view(tmp_path, DEFERRED)
    assert view["abandonment"] == "deferred" and "refused for reuse" in view["remedy"]
    status = stage_wait_status.stage_wait_status({"run_id": DEFERRED}, tmp_path)
    assert status["status"] == "deferred" and status["remedy"] == view["remedy"]
    assert emit_status.emit_status(tmp_path, DEFERRED)["abandonment"] == "deferred"


def test_a_deferred_marker_with_no_live_witness_is_retired(tmp_path, monkeypatch):
    _repo(tmp_path, DEFERRED)
    _defer(tmp_path, DEFERRED)
    monkeypatch.setattr(minted_run, "_stage_live", lambda root, run_id: False)
    assert emit_status.abandonment_view(tmp_path, DEFERRED) == {"abandonment": "accepted"}


def test_a_run_never_abandoned_is_unaffected(tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / "state" / "warp" / "ask-1").mkdir(parents=True)
    assert emit_status.abandonment_view(tmp_path, "ask-1") is None
    assert emit_status.emit_status(tmp_path, "ask-1")["state"] == "none"


def _stall_records(monkeypatch, tmp_path: Path, run_id: str, now: float) -> str:
    record = {
        "run_id": run_id, "task_id": "t1", "transcript_dir": str(tmp_path / "tx"), "session_id": "sess",
        "fired_at": now - 60, "scriptPath": f"state/warp/{run_id}.workflow.mjs", "args": {"repoRoot": str(tmp_path)},
    }
    monkeypatch.setattr(hook, "_managed_tmpdir", lambda: str(tmp_path / "tmp"))
    (tmp_path / "tmp").mkdir(exist_ok=True)
    from coordinator_core import launch_records

    monkeypatch.setattr(launch_records, "session_record_paths", lambda tmpdir, sid: ["p"])
    monkeypatch.setattr(hook, "_read_workflow_run_record", lambda path: record)
    removed: list = []
    monkeypatch.setattr(hook, "_remove_workflow_run_record", lambda path: removed.append(path))
    monkeypatch.setattr(hook, "_workflow_run_record_path", lambda tmpdir, sid, task: f"{tmpdir}/{task}")
    return removed


def test_the_stall_advisory_is_silent_for_a_reaped_run(tmp_path, monkeypatch):
    import time

    _repo(tmp_path, REAPED)
    now = time.time()
    removed = _stall_records(monkeypatch, tmp_path, REAPED, now)
    assert hook.workflow_stall_resume_text("sess", "", now) == ""
    assert removed


def test_the_stall_advisory_names_a_deferred_reap_once_with_its_remedy(tmp_path, monkeypatch):
    import time

    _repo(tmp_path, DEFERRED)
    _defer(tmp_path, DEFERRED)
    monkeypatch.setattr(minted_run, "_stage_live", lambda root, run_id: True)
    now = time.time()
    _stall_records(monkeypatch, tmp_path, DEFERRED, now)
    first = hook.workflow_stall_resume_text("sess", "", now)
    assert "abandonment deferred" in first and "action\":\"abandon" in first
    assert hook.workflow_stall_resume_text("sess", "", now + 1) == ""


def test_a_run_only_found_dead_is_no_accepted_abandonment(tmp_path):
    rdir = _repo(tmp_path, REAPED, outcome=False)
    (rdir / "halted.json").write_text(
        json.dumps({"status": "halted", "halted": "abandoned", "reason": "owner exited with no terminal record; reaped"}),
        encoding="utf-8",
    )
    assert emit_status.abandonment_view(tmp_path, REAPED) is None
