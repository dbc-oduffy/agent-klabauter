"""dead_owner_rehome: a witnessed-dead session's non-terminal runs move to a live owner with a recorded SHA."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import dead_owner_rehome as dor
from coordinator_core.ops.dispatch_emit import halted_run as hr
from coordinator_core.ops.dispatch_emit import orphan_adopt as oa
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.session_hub_path import hub_for_common

SIZING = "state/sizings/2026-12/2026-12-12-x.yaml"
SHA = "a" * 40
UNMARKED = "warp-2026-12-12-x-20261212T100000-aaaaaa"
RESUMED = "warp-2026-12-12-y-20261212T100000-bbbbbb"
HALTED = "warp-2026-12-12-z-20261212T100000-cccccc"
LANDED = "warp-2026-12-12-w-20261212T100000-dddddd"
OTHER = "warp-2026-12-12-v-20261212T100000-eeeeee"


def _stage(root: Path, run: str, session: str, stage: str, sizing: str = SIZING) -> Path:
    d = root / RECORD_DIR_ROOT / run
    d.mkdir(parents=True, exist_ok=True)
    (d / "run-stage.json").write_text(
        json.dumps({"session_id": session, "stage": stage, "started_at": "t0", "steps_planned": 1}), encoding="utf-8"
    )
    (d / "run.json").write_text(json.dumps({"sizing_rel": sizing}), encoding="utf-8")
    return d


def _stage_owner(d: Path) -> str:
    return json.loads((d / "run-stage.json").read_text(encoding="utf-8"))["session_id"]


def _rehome(d: Path) -> dict:
    return json.loads((d / "rehome.json").read_text(encoding="utf-8"))


@pytest.fixture
def world(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    monkeypatch.setattr(dor, "death_witnessed", lambda sid: sid == "dead")
    monkeypatch.setattr(dor, "_head_sha", lambda root: SHA)
    monkeypatch.setattr(oa, "_foreign_adopter_repo", lambda root, sid: None)
    monkeypatch.setattr("coordinator_core.session.liveness.session_live", lambda sid, cwd=None: False)
    return tmp_path


def _three_runs(root: Path) -> dict:
    unmarked = _stage(root, UNMARKED, "dead", "staged")
    resumed = _stage(root, RESUMED, "dead", "staged")
    hr.write_halt_marker(resumed, halted="staged_stall", sizing_rel=SIZING, marker_only=True)
    assert hr.mark_resumed(resumed) is True
    halted = _stage(root, HALTED, "dead", "halted")
    hr.write_halt_marker(halted, halted="staged_stall", sizing_rel=SIZING, marker_only=True)
    return {"unmarked": unmarked, "resumed": resumed, "halted": halted}


def test_dead_owner_unmarked_resumed_and_halted_runs_all_move(world):
    dirs = _three_runs(world)
    reply = dor.rehome_dead_owner_runs(world, "dead", candidates=["live-1", "live-2"])
    assert reply["ok"] is True and reply["failed"] == []
    assert {e["run_id"] for e in reply["rehomed"]} == {UNMARKED, RESUMED, HALTED}
    for entry in reply["rehomed"]:
        assert (entry["from"], entry["to"], entry["sha"]) == ("dead", "live-1", SHA)
        assert entry["next_action"]["kind"] == "refire"
    for d in dirs.values():
        assert _stage_owner(d) == "live-1"
        rec = _rehome(d)
        assert rec["sha"] == SHA and rec["from"] == "dead" and rec["to"] == "live-1"
    resumed = json.loads((dirs["resumed"] / "halted.json").read_text(encoding="utf-8"))
    assert resumed["status"] == "halted" and resumed["next_action"]["kind"] == "refire"
    assert json.loads((dirs["halted"] / "halted.json").read_text(encoding="utf-8"))["next_action"]["kind"] == "refire"


def test_live_owner_and_terminal_runs_are_untouched(world):
    live = _stage(world, OTHER, "live-1", "staged")
    landed = _stage(world, LANDED, "dead", "landed")
    reply = dor.rehome_dead_owner_runs(world, "dead", candidates=["live-1"])
    assert reply == {"ok": True, "dead_session_id": "dead", "rehomed": [], "failed": []}
    assert _stage_owner(live) == "live-1" and _stage_owner(landed) == "dead"
    assert not (live / "rehome.json").exists() and not (landed / "rehome.json").exists()


def test_resumed_run_with_a_live_fire_is_not_rehomed(world):
    d = _stage(world, RESUMED, "dead", "staged")
    hr.write_halt_marker(d, halted="staged_stall", sizing_rel=SIZING, marker_only=True)
    hr.mark_resumed(d)
    registry = hub_for_common(world / ".git") / "workflow-fires"
    registry.mkdir(parents=True, exist_ok=True)
    (registry / "f1.json").write_text(
        json.dumps({"fire_id": "f1", "run_id": RESUMED, "state": "pending", "pid": 0, "pid_birth": None, "reserved_at": time.time()}),
        encoding="utf-8",
    )
    reply = dor.rehome_dead_owner_runs(world, "dead", candidates=["live-1"])
    assert reply["ok"] is False and reply["rehomed"] == []
    assert reply["failed"] == [{"run_id": RESUMED, "reason": dor.FIRE_LIVE}]
    assert _stage_owner(d) == "dead" and not (d / "rehome.json").exists()
    assert json.loads((d / "halted.json").read_text(encoding="utf-8"))["status"] == "resumed"


def test_owner_without_a_death_witness_is_refused_and_writes_nothing(world):
    d = _stage(world, UNMARKED, "alive-but-quiet", "staged")
    reply = dor.rehome_dead_owner_runs(world, "alive-but-quiet", candidates=["live-1"])
    assert reply["ok"] is False and reply["reason"] == dor.OWNER_NOT_DEAD and reply["rehomed"] == []
    assert _stage_owner(d) == "alive-but-quiet" and not (d / "rehome.json").exists()


def test_no_candidate_is_no_live_owner_and_writes_nothing(world):
    d = _stage(world, UNMARKED, "dead", "staged")
    reply = dor.rehome_dead_owner_runs(world, "dead", candidates=[])
    assert reply["ok"] is False and reply["reason"] == dor.NO_LIVE_OWNER
    assert reply["failed"] == [{"run_id": UNMARKED, "reason": dor.NO_LIVE_OWNER}]
    assert _stage_owner(d) == "dead" and not (d / "halted.json").exists()


def test_candidate_in_another_repo_is_skipped_for_the_next(world, monkeypatch):
    monkeypatch.setattr(oa, "_foreign_adopter_repo", lambda root, sid: "elsewhere" if sid == "far" else None)
    d = _stage(world, UNMARKED, "dead", "staged")
    reply = dor.rehome_dead_owner_runs(world, "dead", candidates=["far", "near"])
    assert reply["ok"] is True and reply["rehomed"][0]["to"] == "near"
    assert _stage_owner(d) == "near"


def test_dry_run_reports_each_run_with_a_sha_and_writes_nothing(world):
    dirs = _three_runs(world)
    before = {k: (d / "run-stage.json").read_bytes() for k, d in dirs.items()}
    reply = dor.rehome_dead_owner_runs(world, "dead", candidates=["live-1"], dry_run=True)
    assert reply["ok"] is True and len(reply["rehomed"]) == 3
    assert all(e["to"] == "live-1" and len(e["sha"]) == 40 for e in reply["rehomed"])
    for k, d in dirs.items():
        assert (d / "run-stage.json").read_bytes() == before[k] and not (d / "rehome.json").exists()
    assert not (dirs["unmarked"] / "halted.json").exists()
    assert json.loads((dirs["resumed"] / "halted.json").read_text(encoding="utf-8"))["status"] == "resumed"


def test_run_without_a_head_sha_fails_closed(world, monkeypatch):
    monkeypatch.setattr(dor, "_head_sha", lambda root: None)
    d = _stage(world, UNMARKED, "dead", "staged")
    reply = dor.rehome_dead_owner_runs(world, "dead", candidates=["live-1"])
    assert reply["ok"] is False and reply["failed"] == [{"run_id": UNMARKED, "reason": "no-head-sha"}]
    assert _stage_owner(d) == "dead"


def test_handler_defaults_candidates_to_live_sessions_minus_the_dead_one(world, monkeypatch):
    monkeypatch.setattr("coordinator_core.lifecycle.main_worktree_root", lambda p: Path(p))
    monkeypatch.setattr(
        "coordinator_core.session.liveness.live_session_ids", lambda cwd=None: frozenset({"dead", "b", "a"})
    )
    d = _stage(world, UNMARKED, "dead", "staged")
    reply = dor._handler({"dead_session_id": "dead"}, repo_root=world)
    assert reply["ok"] is True and reply["rehomed"][0]["to"] == "a"
    assert _stage_owner(d) == "a"
    assert dor._handler({}, repo_root=world) == {"error": f"{dor.OP_NAME} requires dead_session_id"}


def test_death_witness_needs_a_positive_signal(monkeypatch):
    from coordinator_core.group_em import session_registry
    from coordinator_core.ops.dispatch_emit.dead_owner_rehome import host_registry

    host_session_registry = host_registry()

    monkeypatch.setattr(host_session_registry, "is_ended", lambda sid, directory=None: sid == "unregistered")
    monkeypatch.setattr(session_registry, "find_registry_row", lambda sid, *a, **k: None)
    assert dor.death_witnessed("silent") is False
    assert dor.death_witnessed("unregistered") is True

    class Row:
        pid = os.getpid()

    monkeypatch.setattr(session_registry, "find_registry_row", lambda sid, *a, **k: Row())
    assert dor.death_witnessed("silent") is False
    monkeypatch.setattr(session_registry, "pid_alive", lambda pid: False)
    assert dor.death_witnessed("silent") is True
