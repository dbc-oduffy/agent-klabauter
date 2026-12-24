"""End to end through `dispatch.ask_stage`: a run held on a live predecessor run parks, the predecessor landing resumes it by the engine, and the restage stages the held rows with no `staging_drop`."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from coordinator_core import ipc
from coordinator_core.ask_spool import record as spool
from coordinator_core.ops.dispatch_emit import run_token, stage_wait
from coordinator_core.ops.dispatch_emit.ask_contract import PARKED_REPLY_KEY, RESUME_RUN_ID_ARG, record_dir
from coordinator_core.ops.dispatch_emit.ask_stage import STAGE_WAIT_PARKED, _handler
from coordinator_core.ops.dispatch_emit.tests.test_ask_stage import read_stage_reply
from coordinator_core.ops.dispatch_emit.tests.test_ask_stage_refuses_criterion_blocking_drops import (
    _HELD,
    _TAIL,
    PLAN_REL,
    PRED_REL,
    RUN,
    SIZING,
    _plan,
    _setup,
)
from coordinator_core.ops.dispatch_emit.tests.test_ask_stage_resume_added_rows import _row

pytestmark = pytest.mark.complete

SHA = "d" * 40
SCRIPT = "scratch/warp/pred.workflow.mjs"
DEP_SIZING = "state/sizings/dependent.yaml"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    root = tmp_path / "repo"
    root.mkdir()
    (root / ".git").mkdir()
    return root


def _pred_id() -> str:
    return f"warp-s-{time.strftime('%Y%m%dT%H%M%S', time.gmtime(time.time() - 60))}-abcdef"


def _stage(root: Path) -> dict:
    return _handler({"run_id": RUN, "plan_path": PLAN_REL}, repo_root=root)


def _staging_drops(root: Path) -> int:
    return sum(p.read_text(encoding="utf-8").count('"staging_drop"') for p in root.rglob("notes.jsonl"))


def _status(root: Path) -> dict:
    return ipc.dispatch_from_hook("dispatch.stage_wait_status", {"run_id": RUN}, origin_worktree=str(root))


def _spooled(root: Path) -> list[dict]:
    return [
        json.loads(spool.read_entry(spool.entry_path(str(root), sid))[1])["tool_input"]["args"]
        for sid in spool.list_pending(str(root))
    ]


def _land(root: Path, pred: str) -> None:
    """The predecessor row is coded and its run's landed marker carries a 40-hex sha."""
    _plan(root / PRED_REL, _row("P1", "  disposition: coded\n"), fm=f"title: pred\nsizing_object: {SIZING}\n")
    rdir = record_dir(root, pred)
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / "halted.json").write_text(json.dumps({"status": "landed", "sha": SHA}), encoding="utf-8")


def test_parked_run_resumes_when_the_predecessor_lands_and_restages_the_held_rows(repo: Path) -> None:
    _setup(repo, "open", _row("A") + _HELD + _TAIL)
    pred = _pred_id()
    run_token.mint(repo, pred, SCRIPT, session_id="s1", sizing_rel=SIZING)
    run_token.mint(repo, RUN, SCRIPT, session_id="s2", sizing_rel=DEP_SIZING)

    parked = _stage(repo)
    assert parked[PARKED_REPLY_KEY] == STAGE_WAIT_PARKED and "error" not in parked
    assert [(b["kind"], b["ref"]) for b in stage_wait.read(repo, RUN)["typed_blockers"]] == [("run_landed", pred)]
    assert _status(repo)["status"] == "waiting"
    assert _staging_drops(repo) == 0

    _land(repo, pred)
    run_token.consume(repo, pred)

    woken = _status(repo)
    assert (woken["status"], woken["note"], woken["resumed_by"]) == ("waiting", "wake spooled, not started", None)
    _go_live(repo)
    resumed = _status(repo)
    assert (resumed["status"], resumed["resumed_by"], resumed["session"]) == ("resumed", "engine", None)
    assert stage_wait.read(repo, RUN)["typed_blockers"] == []
    assert [a[RESUME_RUN_ID_ARG] for a in _spooled(repo)] == [RUN]
    assert _spooled(repo)[0]["sizing"] == DEP_SIZING

    restaged = read_stage_reply(repo, _stage(repo))
    assert "error" not in restaged and PARKED_REPLY_KEY not in restaged
    assert {r["id"] for r in restaged["rows"]} == {"A", "B", "T"}
    assert _staging_drops(repo) == 0


def _go_live(repo: Path) -> None:
    rdir = record_dir(repo, RUN)
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / "halted.json").write_text('{"status": "running"}', encoding="utf-8")


def test_predecessor_ending_without_a_landed_marker_does_not_resume(repo: Path) -> None:
    _setup(repo, "open", _row("A") + _HELD)
    pred = _pred_id()
    run_token.mint(repo, pred, SCRIPT, session_id="s1", sizing_rel=SIZING)
    assert _stage(repo)[PARKED_REPLY_KEY] == STAGE_WAIT_PARKED

    run_token.consume(repo, pred)

    assert _status(repo)["status"] != "resumed"
    assert _spooled(repo) == []
    assert _staging_drops(repo) == 0


def test_a_stage_wait_park_on_a_live_co_tenant_resumes_with_no_em_call(repo: Path) -> None:
    owner = _pred_id()
    run_token.mint(repo, owner, SCRIPT, session_id="s1")
    run_token.mint(repo, RUN, SCRIPT, session_id="s2", sizing_rel=DEP_SIZING)
    stage_wait.park(repo, RUN, [owner], [], sizing_rel=DEP_SIZING, reason="co-tenant-wait")
    assert _status(repo)["status"] == "waiting"

    run_token.consume(repo, owner)

    assert _status(repo)["status"] == "waiting"
    _go_live(repo)
    resumed = _status(repo)
    assert (resumed["status"], resumed["resumed_by"], resumed["session"]) == ("resumed", "engine", None)
    assert [a[RESUME_RUN_ID_ARG] for a in _spooled(repo)] == [RUN]
    assert _spooled(repo)[0]["sizing"] == DEP_SIZING


def test_a_predecessor_with_no_run_and_no_queued_ask_drops_then_parks_once_its_run_is_live(repo: Path) -> None:
    _setup(repo, "open", _row("A") + _HELD)
    run_token.mint(repo, RUN, SCRIPT, session_id="s2", sizing_rel=DEP_SIZING)

    refused = _stage(repo)
    assert refused["error"].startswith("CRITERION-UNREACHABLE-AT-STAGING:")
    assert stage_wait.read(repo, RUN) is None
    assert _staging_drops(repo) == 1

    run_token.mint(repo, _pred_id(), SCRIPT, session_id="s1", sizing_rel=SIZING)

    parked = _stage(repo)
    assert parked[PARKED_REPLY_KEY] == STAGE_WAIT_PARKED and "error" not in parked
    assert _staging_drops(repo) == 1
