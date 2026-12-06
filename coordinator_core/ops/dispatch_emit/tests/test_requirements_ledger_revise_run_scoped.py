"""workflow.revise lands a note only in the run_id it was given, never in a sibling run's ledger."""

from __future__ import annotations

import json

import yaml

from coordinator_core.ops.dispatch_emit import pipeline_run
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit.ask_contract import RUN_STAGE_FILE, record_dir

ASK_A = "ask-20261201T205435-6f6764"
WARP_B = "warp-2026-12-01-x-20261201T210445-a3dab5"
REL = "state/sizings/2026-12-01-shared.yaml"


def _repo(tmp_path, runs):
    (tmp_path / ".git").mkdir()
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    sizing = {
        "schema": "sizing-object", "intent": "build the op", "estimate": {"tshirt": "M", "provisional": True},
        "route": "plan", "detents": [], "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "pm_verbatims": [{"turn": 1, "text": "build the op"}],
    }
    (tmp_path / REL).write_text(yaml.safe_dump(sizing, sort_keys=False), encoding="utf-8")
    for rid in runs:
        rl.start(tmp_path, rid)
        rl.bind(tmp_path, rid, REL, ask_text="a raw ask")
    return tmp_path


def _stage(root, run_id, session, warp_run=None) -> None:
    path = record_dir(root, run_id) / RUN_STAGE_FILE
    data = {"stage": "minted", "session_id": session}
    if warp_run:
        data["warp_run"] = warp_run
    path.write_text(json.dumps(data), encoding="utf-8")


def _view(root, run_id) -> str:
    return (record_dir(root, run_id) / rl.LEDGER_VIEW_FILE).read_text(encoding="utf-8")


def test_note_for_an_ask_stamped_onto_another_sessions_warp_run_stays_on_the_ask(tmp_path):
    root = _repo(tmp_path, (ASK_A, WARP_B))
    _stage(root, ASK_A, "session-a", WARP_B)
    _stage(root, WARP_B, "session-b")
    outcome: dict = {}
    rl.revise(root, ASK_A, note="only for the ask", outcome=outcome)
    assert "executing_run" not in outcome
    assert rl.note_ids(record_dir(root, ASK_A)) == ["N1"]
    assert rl.note_ids(record_dir(root, WARP_B)) == []
    assert "only for the ask" not in _view(root, WARP_B)
    assert not [e for e in rl.carried_notes(root, WARP_B) if e["note"] == "only for the ask"]


def test_note_for_an_ask_stamped_onto_its_own_sessions_warp_run_still_follows(tmp_path):
    root = _repo(tmp_path, (ASK_A, WARP_B))
    _stage(root, ASK_A, "session-a", WARP_B)
    _stage(root, WARP_B, "session-a")
    outcome: dict = {}
    rl.revise(root, ASK_A, note="for the executing run", outcome=outcome)
    assert outcome["executing_run"] == WARP_B
    assert rl.note_ids(record_dir(root, WARP_B)) == ["N1"]
    assert rl.note_ids(record_dir(root, ASK_A)) == []


def test_note_for_a_warp_run_is_not_rerouted_by_a_shared_sizing(tmp_path, monkeypatch):
    root = _repo(tmp_path, (WARP_B,))
    monkeypatch.setattr(pipeline_run, "executing_run", lambda _root, _sizing: "pipeline-research-20261201T000000Z")
    outcome: dict = {}
    rl.revise(root, WARP_B, note="mine", outcome=outcome)
    assert "executing_run" not in outcome
    assert rl.note_ids(record_dir(root, WARP_B)) == ["N1"]
    assert "mine" in _view(root, WARP_B)


def test_note_for_an_ask_whose_warp_run_names_no_session_stays_on_the_ask(tmp_path):
    root = _repo(tmp_path, (ASK_A, WARP_B))
    _stage(root, ASK_A, "session-a", WARP_B)
    path = record_dir(root, WARP_B) / RUN_STAGE_FILE
    path.write_text(json.dumps({"stage": "minted"}), encoding="utf-8")
    outcome: dict = {}
    rl.revise(root, ASK_A, note="unproven link", outcome=outcome)
    assert "executing_run" not in outcome
    assert rl.note_ids(record_dir(root, ASK_A)) == ["N1"]
    assert rl.note_ids(record_dir(root, WARP_B)) == []
