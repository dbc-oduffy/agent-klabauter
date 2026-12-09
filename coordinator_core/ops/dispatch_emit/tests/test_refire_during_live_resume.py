"""A refire that reaches a run whose resume script is executing reports that live resume: no second script, no emit-failed, no dead run."""

from __future__ import annotations

import json

import pytest

from coordinator_core.group_em import session_registry
from coordinator_core.ops.dispatch_emit import emit_failure, emit_status, minted_run, op, staged_stall
from coordinator_core.ops.workflow_fire import fire

RUN = "warp-2026-12-06-scorecard-02-20261208T150436-99230a"
LIVE_PID = 424242
DEAD_PID = 434343
RESUME_REL = f"state/warp/{RUN}/resume-script.workflow.mjs"


@pytest.fixture(autouse=True)
def _fake_pids(monkeypatch):
    monkeypatch.setattr(session_registry, "pid_alive", lambda pid: pid == LIVE_PID)
    monkeypatch.setattr(fire, "_pid_alive", lambda pid: pid == LIVE_PID)


def _root(tmp_path):
    (tmp_path / ".git").mkdir()
    return tmp_path


def _fires(monkeypatch, root, *records):
    full = [(root / "fire.json", {"run_id": RUN, "fire_id": "f1", **r}) for r in records]
    monkeypatch.setattr(staged_stall, "fire_records_for_run", lambda repo_root, run_id: full if run_id == RUN else [])


def _resume_fire(root, *, state="running", pid=LIVE_PID, script=None):
    return {"state": state, "pid": pid, "script_path": script or str(root / RESUME_REL)}


def _dead_emit_record(root):
    path = minted_run._emit_record_path(root, RUN)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"pid": DEAD_PID, "tid": 1, "run_id": RUN, "token": "t"}), encoding="utf-8")
    return path


def test_a_running_resume_fire_is_the_live_holder(tmp_path, monkeypatch):
    root = _root(tmp_path)
    _fires(monkeypatch, root, _resume_fire(root))
    assert minted_run.live_resume_holder(root, RUN) == {"pid": LIVE_PID, "fire_id": "f1", "script_path": RESUME_REL}


def test_a_fire_of_the_scratch_script_is_not_a_resume_holder(tmp_path, monkeypatch):
    root = _root(tmp_path)
    _fires(monkeypatch, root, _resume_fire(root, script=str(root / "scratch/warp" / f"{RUN}.workflow.mjs")))
    assert minted_run.live_resume_holder(root, RUN) is None


def test_a_gone_or_ended_resume_fire_is_not_a_holder(tmp_path, monkeypatch):
    root = _root(tmp_path)
    _fires(monkeypatch, root, _resume_fire(root, pid=DEAD_PID))
    assert minted_run.live_resume_holder(root, RUN) is None
    _fires(monkeypatch, root, _resume_fire(root, state="exited", pid=LIVE_PID))
    assert minted_run.live_resume_holder(root, RUN) is None


def test_emit_status_reports_live_with_pid_and_script_over_a_recorded_emit_failed(tmp_path, monkeypatch):
    root = _root(tmp_path)
    emit_failure.record(root, RUN, sizing_rel=None, refusal="composed script 650509 bytes over the 524288 cap", session_id=None)
    _fires(monkeypatch, root, _resume_fire(root))
    reply = emit_status.emit_status(root, RUN)
    assert (reply["state"], reply["pid"], reply["script_path"], reply["holder"]) == (
        emit_status.STATE_LIVE, LIVE_PID, RESUME_REL, emit_status.HOLDER_RESUME)
    assert reply["refusal"] is None and reply["recovery"] is None


def test_a_gone_holder_pid_still_reads_emit_failed(tmp_path, monkeypatch):
    root = _root(tmp_path)
    emit_failure.record(root, RUN, sizing_rel=None, refusal="composed script 650509 bytes over the 524288 cap", session_id=None)
    _fires(monkeypatch, root, _resume_fire(root, pid=DEAD_PID))
    reply = emit_status.emit_status(root, RUN)
    assert reply["state"] == emit_status.STATE_DEAD and "524288" in reply["refusal"]
    assert "script_path" not in reply


def test_a_dead_emit_holder_leaves_no_refusal_while_a_resume_is_live(tmp_path, monkeypatch):
    root = _root(tmp_path)
    _dead_emit_record(root)
    _fires(monkeypatch, root, _resume_fire(root))
    assert minted_run.emit_live(root, RUN) is False
    assert emit_failure.read(root, RUN) is None


def test_a_dead_emit_holder_with_no_resume_still_records_the_refusal(tmp_path, monkeypatch):
    root = _root(tmp_path)
    _dead_emit_record(root)
    _fires(monkeypatch, root)
    assert minted_run.emit_live(root, RUN) is False
    assert "pid 434343" in (emit_failure.read(root, RUN) or "")


def test_the_refire_replies_the_live_resume_and_composes_nothing(tmp_path, monkeypatch):
    root = _root(tmp_path)
    _fires(monkeypatch, root, _resume_fire(root))
    reply = op._dispatch_emit({"preminted_run_id": RUN, "ask": "refire"}, root)
    assert reply["status"] == minted_run.STATUS_RESUME_LIVE and reply["run_id"] == RUN
    assert reply["pid"] == LIVE_PID and reply["script_path"] == RESUME_REL and reply["path"] == ""
    assert "error" not in reply and emit_failure.read(root, RUN) is None
    assert not (root / "scratch" / "warp" / f"{RUN}.workflow.mjs").exists()


def test_an_over_cap_emit_failure_is_not_recorded_against_a_live_resume(tmp_path, monkeypatch):
    root = _root(tmp_path)
    params = {"ask": "refire", "preminted_run_id": RUN}
    _fires(monkeypatch, root, _resume_fire(root))
    op._record_failed_emit(params, root, RUN, "composed script 650509 bytes over the 524288 cap", None)
    assert emit_failure.read(root, RUN) is None
    _fires(monkeypatch, root)
    op._record_failed_emit(params, root, RUN, "composed script 650509 bytes over the 524288 cap", None)
    assert "524288" in (emit_failure.read(root, RUN) or "")


def test_a_pending_reservation_is_no_holder_however_fresh_since_only_a_live_pid_is_a_witness(tmp_path, monkeypatch):
    import time

    root = _root(tmp_path)
    for reserved in (time.time(), time.time() - 3600, None):
        record = _resume_fire(root, state="pending", pid=None) | ({"reserved_at": reserved} if reserved else {})
        _fires(monkeypatch, root, record)
        assert minted_run.live_resume_holder(root, RUN) is None


def test_a_running_fire_with_a_live_pid_is_a_holder_however_old_its_record(tmp_path, monkeypatch):
    import time

    root = _root(tmp_path)
    _fires(monkeypatch, root, _resume_fire(root) | {"reserved_at": time.time() - 86400})
    assert minted_run.live_resume_holder(root, RUN)["pid"] == LIVE_PID
