"""A met_by_wired landing writes the criterion-rejudge record from its wired proof so review-stamp and plan-reconciliation close with no hand-minted record."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import halted_run_landed as op
from coordinator_core.ops.dispatch_emit import requirements_ledger
from coordinator_core.ops.dispatch_emit.reverify_delivery import REJUDGE_KIND, VERDICT_DIR
from coordinator_core.ops.dispatch_emit.tests.test_engine_falsifier_at_close_e2e import finished_falsifier_jobs
from coordinator_core.ops.dispatch_emit.tests.test_halted_run_landed_met_by_wired_close import (
    CLOSE_LEGS_UNDER_TEST,
    RUN,
    WIRED_COMMAND,
    _job,
    _land,
    _repo,
    _run_legs,
)
from coordinator_core.ops.dispatch_emit.tests.test_register_gate import _PLAN

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


@pytest.fixture(autouse=True)
def _no_launch(monkeypatch):
    monkeypatch.setattr(op, "_launch", lambda root, run_id: True)
    monkeypatch.setattr(requirements_ledger, "WIRED_RERUN_BUDGET_S", 30.0)
    finished_falsifier_jobs(monkeypatch)


def _records(root: Path) -> list:
    directory = root / VERDICT_DIR
    return sorted(directory.rglob("*.rejudge.*.md")) if directory.is_dir() else []


def _front(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8").split("---\n")[1])


def test_met_by_wired_landing_writes_one_rejudge_record_and_the_close_legs_do_not_fail(tmp_path):
    root = tmp_path / "repo"
    sha = _repo(root, "land the run")

    reply = _land(root, sha)

    records = _records(root)
    assert len(records) == 1, records
    assert reply["close"]["rejudge_record"] == records[0].relative_to(root).as_posix()
    fm = _front(records[0])
    assert fm["kind"] == REJUDGE_KIND and fm["plan_id"] == "pln-wired-close-000001"
    assert fm["run_base_sha"] is None or len(fm["run_base_sha"]) == 40
    assert fm["criterion"]["status"] == "met"
    assert WIRED_COMMAND in fm["criterion"]["observation"] and "R1" in fm["criterion"]["observation"]
    assert [r["id"] for r in fm["criterion"]["register_rows"]] == ["R1"]
    assert "review-stamp" in _job(root)["legs"]

    outcomes = _run_legs(root)

    statuses = {leg: outcomes[leg].status for leg in CLOSE_LEGS_UNDER_TEST if leg in outcomes}
    assert set(statuses) == set(CLOSE_LEGS_UNDER_TEST), outcomes
    assert "failed" not in statuses.values(), {leg: outcomes[leg] for leg in CLOSE_LEGS_UNDER_TEST}
    assert "review_stamp:" in (root / _PLAN).read_text(encoding="utf-8")


def test_landing_without_a_met_by_wired_judgment_writes_no_rejudge_record(tmp_path):
    root = tmp_path / "repo"
    _repo(root, "land the run")

    out = op._queue_close(root, RUN, "a" * 40, {"status": "halted", "plan": _PLAN, "blocking": []}, None)

    assert out["close"]["launched"] is True
    assert "rejudge_record" not in out["close"] and "rejudge_error" not in out["close"]
    assert _records(root) == []


def test_a_plan_with_no_plan_id_reports_the_refusal_and_writes_no_record(tmp_path):
    root = tmp_path / "repo"
    sha = _repo(root, "land the run")
    plan = root / _PLAN
    plan.write_text(plan.read_text(encoding="utf-8").replace("plan_id: pln-wired-close-000001\n", ""), encoding="utf-8")

    reply = op._handler({"run_id": RUN, "sha": sha, "met_by": {"R1": {"sha": sha, "command": WIRED_COMMAND, "observed": "1"}}}, root)

    assert reply["close"]["rejudge_error"].endswith("carries no plan_id")
    assert _records(root) == []
    assert json.loads((root / ".coordinator-local" / "close-jobs" / f"{RUN}.json").read_text(encoding="utf-8"))["legs"]
