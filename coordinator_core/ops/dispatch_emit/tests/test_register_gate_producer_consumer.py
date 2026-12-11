"""A producer row stays unmet until the judge records a consumer-side default-route observation."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit.register_gate import register_gate

_SIZING = "state/sizings/2026-12-11-x.yaml"
_PLAN = "docs/plans/p.md"

_REGISTER = """status: routed
requirement_register:
  rows:
    - {id: r1, source_text: t1, anchor: a1, surface: ui, status: open, claimed_by: [docs/plans/p.md], wired: false}
"""

_PRODUCER_WIRING = "wiring:\n  - {id: eye, status: wired, produces: eye_value, register_rows: [r1]}\n"
_PRODUCER_ROW = (
    "\n## Tasks\n\n```yaml plan-tasks\n- id: C1\n  title: t\n  produces: eye_value\n  register_rows: [r1]\n```\n"
)


def _plan(front: str = "", body: str = "body\n") -> str:
    return f"---\nplan_id: plan-x\nsizing_object: {_SIZING}\n{front}---\n{body}"


def _verdict(**over) -> dict:
    row = {"id": "r1", "claim": "this-plan", "status": "met", "wired": True, "surface": "ui",
           "observed_ref": "advisory_stage_run.json"}
    row.update(over)
    return {"criterion": {"status": "met", "observation": "ok", "register_rows": [row]}}


def _repo(tmp_path: Path, plan_text: str) -> Path:
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    (tmp_path / "docs" / "plans").mkdir(parents=True)
    (tmp_path / _SIZING).write_text(_REGISTER, encoding="utf-8")
    (tmp_path / _PLAN).write_text(plan_text, encoding="utf-8")
    return tmp_path


@pytest.mark.parametrize(
    "plan_text",
    [_plan(_PRODUCER_WIRING), _plan(body="body\n" + _PRODUCER_ROW)],
    ids=["wiring-part", "spine-row"],
)
def test_producer_row_without_consumer_observation_stays_unmet(tmp_path: Path, plan_text: str) -> None:
    repo = _repo(tmp_path, plan_text)
    review = _verdict()
    reason = register_gate(repo, _PLAN, review)
    assert reason is not None and "consumer-side" in reason
    assert review["criterion"]["status"] == "not_met"


@pytest.mark.parametrize(
    "plan_text",
    [_plan(_PRODUCER_WIRING), _plan(body="body\n" + _PRODUCER_ROW)],
    ids=["wiring-part", "spine-row"],
)
def test_producer_row_with_consumer_observation_passes(tmp_path: Path, plan_text: str) -> None:
    repo = _repo(tmp_path, plan_text)
    review = _verdict(consumer_observed_ref="default_route_run.json::consumer.eye")
    assert register_gate(repo, _PLAN, review) is None
    assert review["criterion"]["status"] == "met"


def _plan_reconciliation(tmp_path: Path, **verdict_over) -> object:
    from datetime import datetime, timedelta

    from coordinator_core.ops.ceremony import close_background as cb
    from coordinator_core.ops.dispatch_emit import run_close
    from coordinator_core.ops.tests.test_deliverable_cascade_kinds import _init_repo

    _init_repo(tmp_path)
    _repo(tmp_path, _plan(_PRODUCER_WIRING + "review_stamp: {criterion: {status: met, observation: ok}}\n"))
    criterion = _verdict(**verdict_over)["criterion"]
    sha = "a" * 40
    run_close.write_close_job(
        tmp_path, "run-pc-1", ("plan-reconciliation",), datetime.now().astimezone() + timedelta(minutes=10),
        plan_rel=_PLAN, terminal_sha=sha, criterion=criterion, inputs={"incomplete": []},
    )
    ctx = cb.JobContext(tmp_path, tmp_path / ".git", "run-pc-1", (), None, sha, run_close._load(tmp_path, "run-pc-1"))
    return cb._plan_flip(ctx)


@pytest.mark.spawns_process
def test_close_background_plan_flip_refuses_producer_row_without_consumer_ref(tmp_path: Path) -> None:
    result = _plan_reconciliation(tmp_path)
    assert result.status == "failed"
    assert "consumer-side" in result.detail


@pytest.mark.spawns_process
def test_close_background_plan_flip_admits_producer_row_with_consumer_ref(tmp_path: Path) -> None:
    result = _plan_reconciliation(tmp_path, consumer_observed_ref="default_route_run.json::consumer.eye")
    assert "consumer-side" not in result.detail


def test_non_producer_row_is_unchanged(tmp_path: Path) -> None:
    repo = _repo(tmp_path, _plan())
    review = _verdict()
    assert register_gate(repo, _PLAN, review) is None
    assert review["criterion"]["status"] == "met"


_UNCLAIMED_REGISTER = _REGISTER.replace(", claimed_by: [docs/plans/p.md]", "")


def _unclaimed_repo(tmp_path: Path) -> Path:
    repo = _repo(tmp_path, _plan(_PRODUCER_WIRING))
    (repo / _SIZING).write_text(_UNCLAIMED_REGISTER, encoding="utf-8")
    return repo


def test_unclaimed_covered_producer_row_without_consumer_observation_stays_unmet(tmp_path: Path) -> None:
    repo = _unclaimed_repo(tmp_path)
    review = _verdict()
    reason = register_gate(repo, _PLAN, review, verdict_covers_unclaimed=True)
    assert reason is not None and "owed and claimed by no plan" in reason


def test_unclaimed_covered_producer_row_with_consumer_observation_passes(tmp_path: Path) -> None:
    repo = _unclaimed_repo(tmp_path)
    review = _verdict(consumer_observed_ref="default_route_run.json::consumer.eye")
    assert register_gate(repo, _PLAN, review, verdict_covers_unclaimed=True) is None
