"""A chained fire starts its minted-unfired child through the fire launcher instead of handing start_handoff to the EM."""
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


def test_a_minted_child_is_started_once_and_stamped_started(repo, monkeypatch):
    calls = []

    def _launcher(script_path, **kwargs):
        calls.append((script_path, kwargs))
        return {"fire_id": "c" * 32}

    monkeypatch.setattr(fire, "fire_workflow", _launcher)
    child, record = _refresh(repo, "run-auto")
    refreshed = fire._refresh_record_state(record)
    assert refreshed["outcome"] == "chained"
    assert refreshed["chained"]["child_run_id"] == child
    assert refreshed["chained"]["started"] is True
    assert "start_handoff" not in refreshed["chained"]
    assert len(calls) == 1
    script_path, kwargs = calls[0]
    assert child in script_path and kwargs["run_id"] == child and kwargs["cwd"] == str(repo)
    args_file = Path(script_path + ".start-args.json")
    assert json.loads(args_file.read_text("utf-8"))["repoRoot"]
    assert "runToken" not in kwargs["prompt"]


def test_a_live_child_is_not_started_twice(repo, monkeypatch):
    monkeypatch.setattr(fire, "fire_workflow", lambda *a, **k: pytest.fail("a live child was fired again"))
    monkeypatch.setattr("coordinator_core.warm.live_runs.run_owner_holds", lambda root, name: True)
    child, record = _refresh(repo, "run-live")
    refreshed = fire._refresh_record_state(record)
    assert refreshed["outcome"] == "chained"
    assert refreshed["chained"]["child_run_id"] == child
    assert refreshed["chained"]["started"] is True and refreshed["chained"]["already_live"] is True


def test_a_start_failure_stamps_the_error_class_and_keeps_the_handoff(repo, monkeypatch):
    def _boom(*_a, **_k):
        raise fire.ChildSpawnFailedError("no claude")

    monkeypatch.setattr(fire, "fire_workflow", _boom)
    child, record = _refresh(repo, "run-fail")
    refreshed = fire._refresh_record_state(record)
    chained = refreshed["chained"]
    assert refreshed["outcome"] == "chained"
    assert chained["started"] is False and chained["start_error"] == "ChildSpawnFailedError"
    assert chained["start_handoff"]["status"] == "start_handoff" and chained["start_handoff"]["run_id"] == child
