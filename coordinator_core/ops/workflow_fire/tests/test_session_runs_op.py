"""workflow.session_runs: read-only listing of a session's unfinished Workflow runs."""
import json
import os
import time
from pathlib import Path

import pytest

from coordinator_core import launch_records
from coordinator_core.ops.dispatch_emit.ask_contract import write_run_stage
from coordinator_core.ops.workflow_fire import fire, session_runs_op
from coordinator_core.workflow_watch import stall

SESSION = "sess-mine"


@pytest.fixture
def tmpdir_(tmp_path, monkeypatch):
    d = tmp_path / "managed"
    d.mkdir()
    monkeypatch.setattr(session_runs_op, "managed_tempdir", lambda: d)
    return str(d)


@pytest.fixture
def registry(tmp_path, monkeypatch):
    reg = tmp_path / "fires"
    reg.mkdir()
    monkeypatch.setattr(fire, "_registry_dir", lambda *a: reg)
    return reg


def put_record(tmpdir, tmp_path, task_id, run_id, *, session=SESSION, fired_ago=60, script=None,
               journal="running", **extra):
    run_dir = tmp_path / f"run-{task_id}"
    run_dir.mkdir(exist_ok=True)
    now = time.time()
    if journal == "stalled":
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 7200))
        rows = [{"type": "started", "label": "worker", "agentId": "a1", "ts": stamp}]
        journal_path = run_dir / "journal.jsonl"
        journal_path.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
        os.utime(journal_path, (now - 7200, now - 7200))
    record = {"run_id": run_id, "task_id": task_id, "session_id": session, "transcript_dir": str(run_dir),
              "fired_at": now - fired_ago, "scriptPath": script, "args": {"sizing": "s.yaml"}, **extra}
    path = launch_records.record_path(tmpdir, session, task_id)
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(record), encoding="utf-8")
    return path


def run_op(tmp_path, params=None, repo_root=None):
    params = {"session_id": SESSION} if params is None else params
    return session_runs_op._workflow_session_runs(params, repo_root)


def test_session_id_is_required_and_safe(tmpdir_, tmp_path):
    for bad in ({}, {"session_id": ""}, {"session_id": "../x"}, {"session_id": 3}):
        with pytest.raises(ValueError):
            run_op(tmp_path, bad)


def test_in_flight_run_lists_ownership_from_receipt(tmpdir_, tmp_path):
    script = tmp_path / "scratch" / "warp" / "run-a.workflow.mjs"
    script.parent.mkdir(parents=True)
    Path(str(script) + ".emitted.json").write_text(json.dumps({
        "session_id": "sess-emitter", "sizing_path": "state/sizings/x.yaml",
        "serves": {"ask_rows": ["R1"], "pm_turn": 4}}), encoding="utf-8")
    put_record(tmpdir_, tmp_path, "t1", "run-a", script=str(script))
    [entry] = run_op(tmp_path)
    assert entry == {"run_id": "run-a", "status": "in_flight", "resume_call": None,
                     "sizing_path": "state/sizings/x.yaml", "pm_turn": 4,
                     "emitting_session_id": "sess-emitter"}


def test_stalled_run_carries_resume_call_and_unknown_sizing(tmpdir_, tmp_path):
    put_record(tmpdir_, tmp_path, "t1", "run-b", journal="stalled", script="/x/run-b.workflow.mjs")
    [entry] = run_op(tmp_path)
    assert entry["status"] == "stalled"
    assert "run-b" in entry["resume_call"]
    assert entry["sizing_path"] == "unknown"
    assert entry["pm_turn"] is None
    assert entry["emitting_session_id"] == SESSION


def test_no_horizon_cut_off(tmpdir_, tmp_path):
    put_record(tmpdir_, tmp_path, "t1", "run-old", journal="stalled",
               fired_ago=stall.STALL_HORIZON_SECONDS * 5)
    assert [e["run_id"] for e in run_op(tmp_path)] == ["run-old"]


def test_marked_record_is_dropped_and_nothing_is_written(tmpdir_, tmp_path):
    put_record(tmpdir_, tmp_path, "t1", "run-c", journal="stalled")
    Path(stall.stopped_marker_path(tmpdir_, SESSION, "t1")).touch()
    before = sorted(str(p) for p in Path(tmpdir_).rglob("*"))
    assert run_op(tmp_path) == []
    assert sorted(str(p) for p in Path(tmpdir_).rglob("*")) == before


def test_read_only_when_listing(tmpdir_, tmp_path):
    put_record(tmpdir_, tmp_path, "t1", "run-d", journal="stalled")
    before = sorted((str(p), p.stat().st_mtime_ns) for p in Path(tmpdir_).rglob("*"))
    assert len(run_op(tmp_path)) == 1
    assert sorted((str(p), p.stat().st_mtime_ns) for p in Path(tmpdir_).rglob("*")) == before


def test_other_sessions_record_is_not_listed(tmpdir_, tmp_path):
    put_record(tmpdir_, tmp_path, "t1", "run-e", session="sess-other")
    assert run_op(tmp_path) == []


def test_newest_record_per_run_id_wins(tmpdir_, tmp_path):
    put_record(tmpdir_, tmp_path, "t1", "run-f", fired_ago=500)
    put_record(tmpdir_, tmp_path, "t2", "run-f", fired_ago=10)
    assert len(run_op(tmp_path)) == 1


def test_headless_open_run_is_listed_in_flight(tmpdir_, tmp_path, registry):
    (registry / "f1.json").write_text(json.dumps(
        {"fire_id": "f1", "state": "running", "caller_session_id": SESSION, "run_id": "run-h"}),
        encoding="utf-8")
    write_run_stage(tmp_path, "run-h", "staged")
    [entry] = run_op(tmp_path, repo_root=tmp_path)
    assert entry["run_id"] == "run-h" and entry["status"] == "in_flight"
    assert entry["sizing_path"] == "unknown" and entry["emitting_session_id"] == SESSION


def test_headless_fire_that_fire_status_reports_exited_is_not_in_flight(tmpdir_, tmp_path, registry):
    (registry / "f1.json").write_text(json.dumps(
        {"fire_id": "f1", "state": "running", "executor": "headless", "pid": 2 ** 30,
         "caller_session_id": SESSION, "run_id": "run-x"}), encoding="utf-8")
    write_run_stage(tmp_path, "run-x", "staged")
    from coordinator_core.ops.workflow_fire import notify
    assert notify._refresh_headless(fire._read_record(registry / "f1.json"))["state"] == "exited"
    [entry] = run_op(tmp_path, repo_root=tmp_path)
    assert entry["run_id"] == "run-x"
    assert entry["status"] == "abandoned"


def test_headless_fire_with_live_owner_stays_in_flight(tmpdir_, tmp_path, registry, monkeypatch):
    from coordinator_core.ops.workflow_fire import notify
    monkeypatch.setattr(notify, "_headless_owner_live", lambda record: True)
    (registry / "f1.json").write_text(json.dumps(
        {"fire_id": "f1", "state": "running", "executor": "headless", "pid": 1,
         "caller_session_id": SESSION, "run_id": "run-y"}), encoding="utf-8")
    write_run_stage(tmp_path, "run-y", "staged")
    [entry] = run_op(tmp_path, repo_root=tmp_path)
    assert entry["status"] == "in_flight"


def test_headless_landed_run_is_not_listed(tmpdir_, tmp_path, registry):
    (registry / "f1.json").write_text(json.dumps(
        {"fire_id": "f1", "state": "exited", "caller_session_id": SESSION, "run_id": "run-h"}),
        encoding="utf-8")
    write_run_stage(tmp_path, "run-h", "landed")
    assert run_op(tmp_path, repo_root=tmp_path) == []


def test_run_in_both_sources_is_listed_once(tmpdir_, tmp_path, registry):
    put_record(tmpdir_, tmp_path, "t1", "run-g")
    (registry / "f1.json").write_text(json.dumps(
        {"fire_id": "f1", "state": "running", "caller_session_id": SESSION, "run_id": "run-g"}),
        encoding="utf-8")
    write_run_stage(tmp_path, "run-g", "staged")
    assert [e["run_id"] for e in run_op(tmp_path, repo_root=tmp_path)] == ["run-g"]


def test_op_is_registered_compute_only():
    from coordinator_core.authz.classification import OpClass, OP_CLASSIFICATION
    from coordinator_core.ops._registry_map import OP_MODULE_MAP

    assert OP_MODULE_MAP["workflow.session_runs"] == "coordinator_core.ops.workflow_fire.session_runs_op"
    assert OP_CLASSIFICATION["workflow.session_runs"] is OpClass.COMPUTE_ONLY
