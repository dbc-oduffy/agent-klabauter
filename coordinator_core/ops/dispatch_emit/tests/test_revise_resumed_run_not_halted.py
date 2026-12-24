"""workflow.revise on a run the deferred launcher resumed (marker `resumed`, live fire) is live, never halted, and offers no refire."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import halted_run
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.pipeline_contract import RUN_DIR_ROOT
from coordinator_core.ops.dispatch_emit.pipeline_run import REVISIONS_MARKER as MARKER, revisions_rel
from coordinator_core.session_hub_path import hub_for_common

SIZING = "state/sizings/2026-12/x.yaml"
PIPE = "pipeline-research-20261205T100000-a4edbd"
WARP = "warp-2026-12-05-resumed-live-20261205T100000-aaaaaa"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / SIZING).parent.mkdir(parents=True)
    (tmp_path / SIZING).write_text("schema: sizing-object\n", encoding="utf-8")
    return tmp_path


def _fire(root: Path, run_id: str, state: str = "pending") -> None:
    registry = hub_for_common(root / ".git") / "workflow-fires"
    registry.mkdir(parents=True, exist_ok=True)
    from coordinator_core.ops.workflow_fire.fire import _pid_birth

    (registry / f"{'f' * 32}.json").write_text(
        json.dumps({"fire_id": "f" * 32, "run_id": run_id, "state": state, "pid": os.getpid(), "pid_birth": _pid_birth(os.getpid()), "reserved_at": time.time()}),
        encoding="utf-8",
    )


def _emit_pipeline(root: Path) -> None:
    d = root / RUN_DIR_ROOT
    (d / PIPE).mkdir(parents=True, exist_ok=True)
    (d / f"{PIPE}.workflow.mjs").write_text(
        f'// {MARKER}\nresearch.close({{"sizing": {json.dumps(SIZING)}}})\n', encoding="utf-8"
    )
    (d / f"{PIPE}.workflow.mjs.emitted.json").write_text("{}", encoding="utf-8")
    (d / PIPE / "halted.md").write_text("halted", encoding="utf-8")


def _marker(root: Path, run_id: str, *, resumed: bool) -> Path:
    rd = root / RECORD_DIR_ROOT / run_id
    halted_run.write_halt_marker(rd, halted="criterion_not_met", sizing_rel=SIZING)
    if resumed:
        assert halted_run.mark_resumed(rd)
    return rd


def _revise(root: Path, run_id: str) -> dict:
    return rl._handler({"run_id": run_id, "note": "carry on"}, repo_root=root)


def test_resumed_pipeline_run_with_live_fire_delivers_and_offers_no_refire(repo: Path) -> None:
    _emit_pipeline(repo)
    _marker(repo, PIPE, resumed=True)
    _fire(repo, PIPE)
    reply = _revise(repo, PIPE)
    assert reply["ok"] is True
    assert "pipeline_kept_for_refire" not in reply
    assert reply.get("next", {}).get("kind") != "refire"
    assert "halted" not in json.dumps(reply.get("note", ""))
    assert "carry on" in (repo / revisions_rel(PIPE)).read_text(encoding="utf-8")


def test_halted_pipeline_run_with_no_resume_still_keeps_the_note_for_refire(repo: Path) -> None:
    _emit_pipeline(repo)
    reply = _revise(repo, PIPE)
    assert reply["pipeline_kept_for_refire"] is True and reply["run_live"] is False
    assert reply["next"]["kind"] == "refire"


def test_resumed_pipeline_run_with_no_live_fire_is_still_halted(repo: Path) -> None:
    _emit_pipeline(repo)
    _marker(repo, PIPE, resumed=True)
    reply = _revise(repo, PIPE)
    assert reply["pipeline_kept_for_refire"] is True


def test_resumed_warp_run_with_live_fire_replies_live_not_halted(repo: Path) -> None:
    rl.start(repo, WARP)
    _marker(repo, WARP, resumed=True)
    _fire(repo, WARP)
    reply = _revise(repo, WARP)
    assert reply["ok"] is True and reply["run_live"] is True
    assert reply.get("next", {}).get("kind") != "refire"
    assert "halted" not in str(reply.get("note", ""))


def test_halted_warp_run_is_not_live(repo: Path) -> None:
    rl.start(repo, WARP)
    _marker(repo, WARP, resumed=False)
    _fire(repo, WARP)
    reply = _revise(repo, WARP)
    assert reply["run_live"] is False
