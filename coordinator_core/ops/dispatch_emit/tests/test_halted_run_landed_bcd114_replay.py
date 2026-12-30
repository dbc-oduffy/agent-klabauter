"""Replay of the bcd114 shape: a fan-out predecessor landed via ``met_by_wired`` closes cleanly, survives scratch-reap, and frees its successor."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ipc import resolve_op_repo_key
from coordinator_core.ops.dispatch_emit import ask_fanout_contract as c
from coordinator_core.ops.dispatch_emit import halted_run_landed as op
from coordinator_core.ops.dispatch_emit import requirements_ledger, sibling_status
from coordinator_core.ops.dispatch_emit.tests.test_engine_falsifier_at_close_e2e import finished_falsifier_jobs
from coordinator_core.ops.dispatch_emit.tests.test_halted_run_landed_met_by_wired_close import (
    CLOSE_LEGS_UNDER_TEST,
    RUN,
    _land,
    _repo,
    _rejudge,
    _run_legs,
    _write,
)
from coordinator_core.warp_fire import fire_command

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

PARENT = "ask-20261203T100000-aaaaaa"
DOWNSTREAM = "ask-20261203T100000-bbbbbb"
DOWNSTREAM_SIZING = "state/sizings/2026-12/2026-12-03-downstream.yaml"


def _status(root: Path) -> dict:
    """``dispatch.sibling_status`` handed the repo key the engine's own resolver derives for it."""
    key = resolve_op_repo_key(sibling_status.SIBLING_STATUS_OP, root)
    return sibling_status._handler({"run_id": RUN}, repo_root=key)


@pytest.fixture(autouse=True)
def _no_launch(monkeypatch):
    monkeypatch.setattr(op, "_launch", lambda root, run_id: True)
    monkeypatch.setattr(requirements_ledger, "WIRED_RERUN_BUDGET_S", 30.0)
    finished_falsifier_jobs(monkeypatch)


def _fan_out(root) -> str:
    """The parent record with RUN then DOWNSTREAM(after RUN), as submitted; returns the downstream fire call."""
    parent = c.ParentRecord(PARENT, (
        c.SiblingRun(run_id=RUN, label="bcd114", slice_sizing="state/sizings/2026-12/2026-12-03-bcd114.yaml"),
        c.SiblingRun(run_id=DOWNSTREAM, label="after", after=(RUN,), slice_sizing=DOWNSTREAM_SIZING, status=c.STATUS_AFTER),
    ))
    payload = json.dumps(parent.to_json())
    _write(root, c.parent_record_rel(PARENT), payload)
    _write(root, c.run_parent_copy_rel(RUN), payload)
    _write(root, c.status_rel(RUN), json.dumps({"status": "halted", "parent_id": PARENT}))
    _write(root, c.status_rel(DOWNSTREAM), json.dumps({"status": c.STATUS_AFTER, "parent_id": PARENT}))
    return fire_command(DOWNSTREAM_SIZING)


def test_bcd114_shape_closes_cleanly_and_sibling_status_reads_landed_with_downstream_ready_after_reap(tmp_path):
    root = tmp_path / "repo"
    sha = _repo(root, "land the run")
    _rejudge(root)
    call = _fan_out(root)

    reply = _land(root, sha)
    assert reply["siblings"]["released"] == [call], reply
    assert reply["next_action"].count(call) == 1, reply

    outcomes = _run_legs(root)

    statuses = {leg: outcomes[leg].status for leg in CLOSE_LEGS_UNDER_TEST if leg in outcomes}
    assert set(statuses) == set(CLOSE_LEGS_UNDER_TEST), outcomes
    assert "failed" not in statuses.values(), {leg: outcomes[leg] for leg in CLOSE_LEGS_UNDER_TEST}
    assert outcomes["scratch-reap"].status == "ran", outcomes["scratch-reap"]
    assert not (root / c.status_rel(RUN)).exists()
    assert (root / c.parent_record_rel(PARENT)).is_file()

    out = _status(root)

    assert out["exit_code"] == 0, out
    assert [(s["run_id"], s["status"]) for s in out["siblings"]] == [(RUN, "landed"), (DOWNSTREAM, "after")]
    assert out["released"] == [call]


def test_bcd114_shape_without_a_landed_marker_does_not_free_the_downstream(tmp_path):
    root = tmp_path / "repo"
    _repo(root, "land the run")
    _fan_out(root)
    _write(root, c.status_rel(RUN), json.dumps({"status": "halted", "parent_id": PARENT}))

    out = _status(root)

    assert out["exit_code"] == 0, out
    assert [(s["run_id"], s["status"]) for s in out["siblings"]][0] == (RUN, "halted")
    assert out["released"] == []
