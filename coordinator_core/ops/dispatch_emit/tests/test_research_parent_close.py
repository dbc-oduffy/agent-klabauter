"""research_parent_close: a delivered research run closes its parent ask; ask_closed_by_research reads that back."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import halted_run, live_run_index, research_parent_close as rpc
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, record_dir, write_run_stage_at
from coordinator_core.ops.dispatch_emit.pipeline_contract import RUN_DIR_ROOT

SIZING = "state/sizings/2026-12/x-stem.yaml"
STEM = "x-stem"
RESEARCH = "pipeline-research-20261215T010000-aaaaaa"
ASK = "ask-20261215T000000-bbbbbb"
FOLLOW = "warp-x-stem-20261215T020000-cccccc"
EARLY = "2026-12-15T00:00:00Z"
LATE = "2026-12-15T05:00:00Z"
FINISHED_AT = 1797300000.0  # 2026-12-15T02:00:00Z


def _research(root: Path, *, finished: bool = True, gate_ok: bool = True) -> None:
    base = root / RUN_DIR_ROOT
    (base / RESEARCH).mkdir(parents=True, exist_ok=True)
    (base / f"{RESEARCH}.workflow.mjs").write_text('"sizing": ' + json.dumps(SIZING) + "\n", encoding="utf-8")
    (base / f"{RESEARCH}.workflow.mjs.emitted.json").write_text("{}", encoding="utf-8")
    trail = root / "docs" / "research" / "trail"
    trail.mkdir(parents=True, exist_ok=True)
    (trail / f"{RESEARCH}.yaml").write_text("x: 1\n", encoding="utf-8")
    if finished:
        fin = base / RESEARCH / "finished.md"
        fin.write_text("done\n", encoding="utf-8")
        os.utime(fin, (FINISHED_AT, FINISHED_AT))
        (base / RESEARCH / "ledger-gate.json").write_text(json.dumps({"ok": gate_ok}), encoding="utf-8")


def _ask(root: Path, started: str = EARLY) -> Path:
    rd = record_dir(root, ASK)
    rd.mkdir(parents=True, exist_ok=True)
    (rd / "run.json").write_text(json.dumps({"sizing_rel": SIZING}), encoding="utf-8")
    write_run_stage_at(rd, "minted", now=started)
    return rd


@pytest.fixture
def live_ask(monkeypatch):
    monkeypatch.setattr(live_run_index, "read", lambda *_a, **_k: {ASK: {}})


def test_clean_research_closes_parent_as_closed(tmp_path, live_ask):
    _research(tmp_path)
    rd = _ask(tmp_path)
    out = rpc.close_parent_on_research(tmp_path, RESEARCH, SIZING)
    assert out == {"closed": [ASK], "superseded": {}}
    marker = halted_run._read(rd)
    assert marker["status"] == "closed" and marker["closed"]["reason"] == f"research_completed: {RESEARCH}"


def test_a_follow_on_warp_run_supersedes_the_parent(tmp_path, live_ask):
    _research(tmp_path)
    rd = _ask(tmp_path)
    (tmp_path / RECORD_DIR_ROOT / FOLLOW).mkdir(parents=True)
    out = rpc.close_parent_on_research(tmp_path, RESEARCH, SIZING)
    assert out == {"closed": [], "superseded": {ASK: FOLLOW}}
    marker = halted_run._read(rd)
    assert marker["status"] == "superseded"
    assert marker[halted_run.SUPERSEDED_EVIDENCE_FIELD] == {"successor": FOLLOW, "research": RESEARCH}


def test_unfinished_research_writes_nothing(tmp_path, live_ask):
    _research(tmp_path, finished=False)
    rd = _ask(tmp_path)
    assert rpc.close_parent_on_research(tmp_path, RESEARCH, SIZING) == {}
    assert halted_run._read(rd) is None


def test_a_research_run_whose_gate_is_not_ok_or_a_non_research_run_writes_nothing(tmp_path, live_ask):
    _research(tmp_path, gate_ok=False)
    rd = _ask(tmp_path)
    assert rpc.close_parent_on_research(tmp_path, RESEARCH, SIZING) == {}
    assert rpc.close_parent_on_research(tmp_path, "warp-x-stem-20261215T020000-cccccc", SIZING) == {}
    assert halted_run._read(rd) is None


def test_a_parent_kept_live_by_the_open_children_guard_gets_no_marker(tmp_path, live_ask, monkeypatch):
    _research(tmp_path)
    rd = _ask(tmp_path)
    monkeypatch.setattr(halted_run, "_indexed_runs", lambda *_a, **_k: {FOLLOW})
    assert rpc.close_parent_on_research(tmp_path, RESEARCH, SIZING) == {"closed": [], "superseded": {}}
    assert halted_run._read(rd) is None


def test_ask_closed_by_research_reads_the_marker_first(tmp_path):
    rd = _ask(tmp_path, started=LATE)
    for status in ("closed", "superseded", "landed"):
        (rd / "halted.json").write_text(json.dumps({"status": status}), encoding="utf-8")
        assert rpc.ask_closed_by_research(tmp_path, ASK), status
    (rd / "halted.json").write_text(json.dumps({"status": "halted"}), encoding="utf-8")
    assert rpc.ask_closed_by_research(tmp_path, ASK) is None


def test_ask_started_before_the_research_finished_is_closed_by_it(tmp_path):
    _research(tmp_path)
    _ask(tmp_path, started=EARLY)
    assert rpc.ask_closed_by_research(tmp_path, ASK) == f"research_closed: {RESEARCH}"


def test_an_ask_started_after_the_research_finished_is_not_ended(tmp_path):
    _research(tmp_path)
    _ask(tmp_path, started=LATE)
    assert rpc.ask_closed_by_research(tmp_path, ASK) is None


def test_no_research_run_no_sizing_or_unknown_ask_is_not_ended_and_never_raises(tmp_path):
    _ask(tmp_path)
    assert rpc.ask_closed_by_research(tmp_path, ASK) is None
    assert rpc.ask_closed_by_research(tmp_path, "ask-unknown") is None
    assert rpc.ask_closed_by_research(tmp_path, "../bad") is None
