"""A status read stamps a chained child due and never starts it; ``start_due_chained_child`` starts it once."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.workflow_fire import fire
from coordinator_core.ops.workflow_fire.tests.test_fire import (
    _CLEAN_ENVELOPE, _chained_child, _exited_record, _stage_run, repo,  # noqa: F401
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.complete]


def _refresh(repo, run_id):
    _stage_run(repo, run_id, "sizing")
    child = _chained_child(repo, run_id)
    record = _exited_record(repo, log_text=_CLEAN_ENVELOPE, run_id=run_id, repo_root=str(repo))
    return child, record


def _never_fire(*_a, **_k):
    pytest.fail("a read path started a fire")


def test_a_refresh_stamps_the_child_due_and_never_starts_it(repo, monkeypatch):
    monkeypatch.setattr(fire, "fire_workflow", _never_fire)
    child, record = _refresh(repo, "run-due")
    refreshed = fire._refresh_record_state(record)
    chained = refreshed["chained"]
    assert refreshed["outcome"] == "chained"
    assert chained["child_run_id"] == child and chained["due"] is True and chained["started"] is False
    assert chained["start_handoff"]["status"] == "start_handoff" and chained["start_handoff"]["run_id"] == child


def test_workflow_fire_status_and_refresh_record_never_start_a_fire(repo, monkeypatch):
    from coordinator_core.ops.workflow_fire import notify, op

    monkeypatch.setattr(fire, "fire_workflow", _never_fire)
    child, record = _refresh(repo, "run-ro")
    path = fire._registry_dir(str(repo)) / f"{record['fire_id']}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record), encoding="utf-8")
    refreshed = notify.refresh_record(path, record)
    assert refreshed["chained"]["due"] is True and refreshed["chained"]["started"] is False
    status = op._workflow_fire_status({"fire_id": record["fire_id"]}, Path(repo))
    assert status["chained"]["child_run_id"] == child and status["chained"]["started"] is False


def test_a_re_read_keeps_a_started_mark(repo, monkeypatch):
    monkeypatch.setattr(fire, "fire_workflow", _never_fire)
    child, record = _refresh(repo, "run-keep")
    stamped = fire._chained_stamp({**record, "chained": {"child_run_id": child, "started": True, "fire_id": "f" * 32}})
    assert stamped["started"] is True and stamped["fire_id"] == "f" * 32 and stamped["due"] is True


def test_a_due_child_is_started_once_and_stamped_started(repo, monkeypatch):
    calls = []

    def _launcher(script_path, **kwargs):
        calls.append((script_path, kwargs))
        return {"fire_id": "c" * 32}

    monkeypatch.setattr(fire, "fire_workflow", _never_fire)
    child, record = _refresh(repo, "run-auto")
    refreshed = fire._refresh_record_state(record)
    monkeypatch.setattr(fire, "fire_workflow", _launcher)
    stamp = fire.start_due_chained_child(repo, refreshed)
    assert stamp["started"] is True and stamp["fire_id"] == "c" * 32 and "start_error" not in stamp
    assert stamp["child_run_id"] == child and stamp["due"] is True
    assert len(calls) == 1
    script_path, kwargs = calls[0]
    assert child in script_path and kwargs["run_id"] == child and kwargs["cwd"] == str(repo)
    assert json.loads(Path(script_path + ".start-args.json").read_text("utf-8"))["repoRoot"]
    assert "runToken" not in kwargs["prompt"]
    refreshed["chained"] = stamp
    assert fire.start_due_chained_child(repo, refreshed) is None
    assert len(calls) == 1


def test_a_live_child_is_not_started_twice(repo, monkeypatch):
    monkeypatch.setattr(fire, "fire_workflow", _never_fire)
    monkeypatch.setattr("coordinator_core.warm.live_runs.run_owner_holds", lambda root, name: True)
    child, record = _refresh(repo, "run-live")
    refreshed = fire._refresh_record_state(record)
    stamp = fire.start_due_chained_child(repo, refreshed)
    assert stamp["child_run_id"] == child and stamp["started"] is True and stamp["already_live"] is True


def test_a_start_failure_stamps_the_error_class_and_keeps_the_handoff(repo, monkeypatch):
    def _boom(*_a, **_k):
        raise fire.ChildSpawnFailedError("no claude")

    monkeypatch.setattr(fire, "fire_workflow", _never_fire)
    child, record = _refresh(repo, "run-fail")
    refreshed = fire._refresh_record_state(record)
    monkeypatch.setattr(fire, "fire_workflow", _boom)
    stamp = fire.start_due_chained_child(repo, refreshed)
    assert stamp["started"] is False and stamp["start_error"] == "ChildSpawnFailedError"
    assert stamp["start_handoff"]["status"] == "start_handoff" and stamp["start_handoff"]["run_id"] == child


def test_nothing_due_starts_nothing(repo, monkeypatch):
    monkeypatch.setattr(fire, "fire_workflow", _never_fire)
    assert fire.start_due_chained_child(repo, {}) is None
    assert fire.start_due_chained_child(repo, {"chained": {"child_run_id": "x", "due": False}}) is None


def test_the_headless_finalizer_starts_the_due_child_once(repo, monkeypatch):
    from coordinator_core.ops.workflow_fire import headless

    calls = []

    def _launcher(script_path, **kwargs):
        calls.append(kwargs["run_id"])
        return {"fire_id": "d" * 32}

    monkeypatch.setattr(fire, "fire_workflow", _launcher)
    child, record = _refresh(repo, "run-final")
    path = fire._registry_dir(str(repo)) / f"{record['fire_id']}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record), encoding="utf-8")
    first = headless._notify(path, record)
    assert first["chained"]["started"] is True and calls == [child]
    headless._notify(path, first)
    assert calls == [child]
