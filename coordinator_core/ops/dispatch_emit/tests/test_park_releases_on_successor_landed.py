"""A wait on a predecessor run is released when a later run of the same sizing landed the work."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import predecessor_run, run_token, stage_wait

pytestmark = pytest.mark.complete

SCRIPT = "scratch/warp/run.workflow.mjs"
SIZING = "state/sizings/pred.yaml"
PLAN = "docs/plans/2026-12/pred.md"
OLD = "warp-pred-20261210T144249-cf0260"
NEW = "warp-pred-20261210T163847-8eedd6"


def _repo(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / "docs" / "plans" / "2026-12").mkdir(parents=True)
    (tmp_path / PLAN).write_text(f"---\nstatus: executing\nsizing_object: {SIZING}\n---\n\n# p\n", encoding="utf-8")
    return tmp_path


def _stage(root: Path, run_id: str, stage: str) -> None:
    rec = root / "state" / "warp" / run_id
    rec.mkdir(parents=True, exist_ok=True)
    (rec / "run-stage.json").write_text(json.dumps({"stage": stage}), encoding="utf-8")


def test_a_live_predecessor_whose_successor_landed_is_released(tmp_path):
    root = _repo(tmp_path)
    run_token.mint(root, OLD, SCRIPT, session_id="s1", sizing_rel=SIZING)
    _stage(root, NEW, "landed")
    assert predecessor_run.live_predecessor_run(root, PLAN) is None


def test_a_live_predecessor_whose_successor_has_not_landed_still_holds_the_wait(tmp_path):
    root = _repo(tmp_path)
    run_token.mint(root, OLD, SCRIPT, session_id="s1", sizing_rel=SIZING)
    _stage(root, NEW, "running")
    assert predecessor_run.live_predecessor_run(root, PLAN) == OLD


def test_a_predecessor_with_no_later_run_still_holds_the_wait(tmp_path):
    root = _repo(tmp_path)
    run_token.mint(root, OLD, SCRIPT, session_id="s1", sizing_rel=SIZING)
    assert predecessor_run.live_predecessor_run(root, PLAN) == OLD


def test_an_earlier_landed_run_does_not_release_a_later_predecessor(tmp_path):
    root = _repo(tmp_path)
    run_token.mint(root, NEW, SCRIPT, session_id="s1", sizing_rel=SIZING)
    _stage(root, OLD, "landed")
    assert predecessor_run.live_predecessor_run(root, PLAN) == NEW


def _marker(root: Path, run_id: str, **fields) -> None:
    rec = root / "state" / "warp" / run_id
    rec.mkdir(parents=True, exist_ok=True)
    (rec / "halted.json").write_text(json.dumps({"sizing_rel": SIZING, **fields}), encoding="utf-8")


def test_a_halted_never_fired_unparked_run_is_not_a_park_target(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    root = _repo(tmp_path)
    run_token.mint(root, NEW, SCRIPT, session_id="s1", sizing_rel=SIZING)
    held = [{"run_id": NEW, "sizing_rel": SIZING}]
    assert predecessor_run.live_predecessor_run(root, PLAN, held) == NEW
    _marker(root, NEW, status="halted")
    assert predecessor_run.live_predecessor_run(root, PLAN, held) is None


def test_a_halted_never_fired_run_that_is_parked_stays_a_park_target(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    root = _repo(tmp_path)
    run_token.mint(root, NEW, SCRIPT, session_id="s1", sizing_rel=SIZING)
    _marker(root, NEW, status="halted")
    stage_wait.park(root, NEW, ["warp-other-20261210T090000-aaaaaa"], [], sizing_rel=SIZING)
    held = [{"run_id": NEW, "sizing_rel": SIZING}]
    assert predecessor_run.live_predecessor_run(root, PLAN, held) == NEW
