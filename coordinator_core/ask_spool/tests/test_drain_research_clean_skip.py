"""The drain never fires, nor sweeps as never-launched, an ask whose research run finished clean after it started."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from coordinator_core.ask_spool import drain, record
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, write_run_stage_at
from coordinator_core.ops.dispatch_emit.pipeline_contract import RUN_DIR_ROOT

OWNER = "owner-sess"
RUN = "ask-20261215T000000-bbbbbb"
SIZING = "state/sizings/x.yaml"
RESEARCH = "pipeline-research-20261215T010000-aaaaaa"
EARLY = "2026-12-15T00:00:00Z"


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))


class Fire:
    def __init__(self):
        self.calls = []

    def __call__(self, root, run_id):
        self.calls.append(run_id)
        return {"fire_id": "fire-1", "state": "running"}


def _ask_run(root: Path) -> Path:
    rd = root / RECORD_DIR_ROOT / RUN
    rd.mkdir(parents=True, exist_ok=True)
    (rd / "run.json").write_text(json.dumps({"sizing_rel": SIZING}), encoding="utf-8")
    write_run_stage_at(rd, "minted", now=EARLY, session_id=OWNER)
    script = root / RUN_DIR_ROOT / f"{RUN}.workflow.mjs"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text("// script", encoding="utf-8")
    return rd


def _research(root: Path, *, finished: bool) -> None:
    base = root / RUN_DIR_ROOT
    (base / RESEARCH).mkdir(parents=True, exist_ok=True)
    (base / f"{RESEARCH}.workflow.mjs").write_text('"sizing": ' + json.dumps(SIZING) + "\n", encoding="utf-8")
    (base / f"{RESEARCH}.workflow.mjs.emitted.json").write_text("{}", encoding="utf-8")
    trail = root / "docs" / "research" / "trail"
    trail.mkdir(parents=True, exist_ok=True)
    (trail / f"{RESEARCH}.yaml").write_text("x: 1\n", encoding="utf-8")
    if finished:
        (base / RESEARCH / "finished.md").write_text("done\n", encoding="utf-8")
        (base / RESEARCH / "ledger-gate.json").write_text('{"ok": true}', encoding="utf-8")


def _minted(root: Path) -> str:
    sid, _ = record.spool_ask(str(root), b'{"a":1}', session_id=OWNER, tool_use_id="tu", reason="engine_unreachable")
    path = record.claim(str(root), sid)
    header, payload = record.read_entry(path)
    drain._rewrite(path, {**header, "run_id": RUN, "minted_here": True}, payload)
    record.mark_minted(str(root), sid)
    return sid


def _header(root: Path, sid: str) -> dict:
    return record.read_entry(record.entry_path(str(root), sid, record.MINTED_SUFFIX))[0]


def test_a_minted_ask_whose_research_run_finished_clean_is_retired_never_fired(tmp_path):
    _ask_run(tmp_path)
    _research(tmp_path, finished=True)
    sid = _minted(tmp_path)
    fire = Fire()
    drain._fire_minted(str(tmp_path), fire, time.time())
    assert fire.calls == []
    header = _header(tmp_path, sid)
    assert header["recovery_retired"] == f"research_closed: {RESEARCH}"
    assert not header.get("fired")


def test_a_minted_ask_with_no_finished_research_is_still_fired(tmp_path):
    _ask_run(tmp_path)
    _research(tmp_path, finished=False)
    sid = _minted(tmp_path)
    fire = Fire()
    drain._fire_minted(str(tmp_path), fire, time.time())
    assert fire.calls == [RUN]
    assert "recovery_retired" not in _header(tmp_path, sid)


def test_a_never_launched_candidate_is_refused_once_research_closed_it(tmp_path):
    rd = _ask_run(tmp_path)
    stage = json.loads((rd / "run-stage.json").read_text(encoding="utf-8"))
    _research(tmp_path, finished=False)
    assert drain._never_launched_candidate(tmp_path, RUN, stage) is True
    _research(tmp_path, finished=True)
    assert drain._never_launched_candidate(tmp_path, RUN, stage) is False
