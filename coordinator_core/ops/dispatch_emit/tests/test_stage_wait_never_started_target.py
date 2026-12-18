"""A stage-wait never parks on a staged-never-started run, and a mutual wait through one resolves on the idle tick."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.warm import recovery_roots
from coordinator_core.ops.dispatch_emit import (
    ask_contract, ask_stage, blocker_check, co_tenant_owner, predecessor_run, run_token, stage_wait,
    stage_wait_status, stranded_wait,
)

pytestmark = pytest.mark.complete

SCRIPT = "scratch/warp/run.workflow.mjs"
PRED_SIZING = "state/sizings/pred.yaml"
PRED_PLAN = "docs/plans/2026-12/pred.md"
SIZING_A = "state/sizings/a.yaml"
SIZING_B = "state/sizings/b.yaml"
NEVER_STARTED = "warp-pred-20261218T114047-fe501a"
WAITER = "ask-20261218T112915-811b32"
BLOCKER = "warp-b-20261218T112915-77c0a4"
SUCCESSOR_A = "warp-a-20261218T114047-fe501a"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    (root / "docs" / "plans" / "2026-12").mkdir(parents=True)
    (root / PRED_PLAN).write_text(
        f"---\nstatus: executing\nsizing_object: {PRED_SIZING}\n---\n\n# p\n", encoding="utf-8"
    )
    monkeypatch.setattr(co_tenant_owner, "_workflow_executing", lambda r, run_id: False)
    monkeypatch.setattr(co_tenant_owner, "_recent_heartbeat", lambda r, run_id: False)
    monkeypatch.setattr(recovery_roots, "eligible", lambda r, registered: True)
    blocker_check._VERDICTS.clear()
    return root


def _mint_never_started(root: Path, run_id: str, sizing: str, stage: str) -> None:
    run_token.mint(root, run_id, SCRIPT, marker=True, session_id="s-gone", sizing_rel=sizing)
    path = run_token._record_path(root, run_id)
    record = json.loads(path.read_text(encoding="utf-8"))
    record["minted_at"] = record["minted_at"] - co_tenant_owner._HEARTBEAT_WINDOW_S - 600
    path.write_text(json.dumps(record), encoding="utf-8")
    ask_contract.write_run_stage(root, run_id, stage)


@pytest.mark.parametrize("stage", ["staged", "minted"])
def test_a_staged_never_started_run_is_never_a_park_target(repo, stage) -> None:
    _mint_never_started(repo, NEVER_STARTED, PRED_SIZING, stage)
    assert stage_wait.read(repo, NEVER_STARTED) is None
    held = run_token.held_records(repo)
    assert [r["run_id"] for r in held] == [NEVER_STARTED]

    assert predecessor_run.live_predecessor_run(repo, PRED_PLAN, held) is None

    drops = [{"id": "r1", "predecessor_plan": PRED_PLAN, "predecessor_sizing": PRED_SIZING}]
    assert ask_stage._park_on_predecessor_runs(repo, WAITER, drops, None, []) is None
    assert stage_wait.read(repo, WAITER) is None


def test_a_parked_predecessor_stays_a_park_target(repo) -> None:
    _mint_never_started(repo, NEVER_STARTED, PRED_SIZING, "staged")
    stage_wait.park(repo, NEVER_STARTED, [{"kind": "run_landed", "ref": BLOCKER}], [], sizing_rel=PRED_SIZING)

    assert predecessor_run.live_predecessor_run(repo, PRED_PLAN, run_token.held_records(repo)) == NEVER_STARTED


def test_a_mutual_wait_through_a_never_started_run_resolves_on_the_idle_tick(repo) -> None:
    _mint_never_started(repo, SUCCESSOR_A, SIZING_A, "staged")
    run_token.mint(repo, BLOCKER, SCRIPT, marker=True, session_id="s-b", sizing_rel=SIZING_B)
    stage_wait.park(
        repo, BLOCKER, [{"kind": "run_landed", "ref": SUCCESSOR_A}], [], sizing_rel=SIZING_B, resume_action="notify"
    )
    stage_wait.park(
        repo, WAITER, [{"kind": "run_landed", "ref": BLOCKER}], [], sizing_rel=SIZING_A, resume_action="notify"
    )
    assert stage_wait_status.stage_wait_status({"run_id": WAITER}, repo)["status"] == "waiting"

    stranded_wait.on_idle_tick([repo])

    status = stage_wait_status.stage_wait_status({"run_id": WAITER}, repo)
    assert (status["status"], status["resumed_by"]) == ("resumed", "engine")
