"""The drain's mint names the minted run in the superseded-by-refire evidence of the ancestor it refires."""
from __future__ import annotations

import json

from coordinator_core.ask_spool import drain
from coordinator_core.ops.dispatch_emit import halted_run
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

ANCESTOR = "ask-20261219T010000-aaaaaa"
MINTED = "ask-20261219T020000-bbbbbb"
SIZING = "state/sizings/2026-12/refire.yaml"
REASON = f"Submitted to the engine as run {MINTED}."


def _evaluate(payload):
    return {"hookSpecificOutput": {
        "permissionDecision": "allow", "updatedInput": {"scriptPath": "x"}, "permissionDecisionReason": REASON}}


def _payload(resume=ANCESTOR):
    return {"session_id": "sess1", "tool_use_id": "tuR",
            "tool_input": {"name": "ask", "args": {"resume_run_id": resume}}}


def _run_dir(root, run_id):
    d = root / "scratch" / "warp" / run_id
    d.mkdir(parents=True, exist_ok=True)
    (d / "submission.json").write_text(json.dumps({"run_id": run_id, "sizing_rel": SIZING}), encoding="utf-8")


def _ancestor(root, *, successor=None):
    rd = record_dir(root, ANCESTOR)
    rd.mkdir(parents=True, exist_ok=True)
    evidence = {"kind": halted_run.SUPERSEDED_BY_REFIRE, "at": "2026-12-19T01:00:00+00:00", "kept_credit": False,
                "prior_status": "halted"}
    if successor:
        evidence["successor"] = successor
    (rd / halted_run.HALTED_FILE).write_text(json.dumps({
        "status": halted_run.STATUS_SUPERSEDED, "sizing_rel": SIZING, "superseded_evidence": evidence}), encoding="utf-8")
    return rd


def _marker(rd):
    return json.loads((rd / halted_run.HALTED_FILE).read_text(encoding="utf-8"))


def test_a_spooled_refire_minted_by_the_drain_names_its_run_in_the_ancestor_marker(tmp_path):
    rd = _ancestor(tmp_path)
    _run_dir(tmp_path, MINTED)
    assert drain._mint(tmp_path, {}, _payload(), _evaluate, set()) == MINTED
    assert _marker(rd)["superseded_evidence"]["successor"] == MINTED


def test_an_ancestor_that_already_names_a_successor_is_not_restamped(tmp_path):
    rd = _ancestor(tmp_path, successor="ask-20261219T015959-cccccc")
    _run_dir(tmp_path, MINTED)
    assert drain._mint(tmp_path, {}, _payload(), _evaluate, set()) == MINTED
    assert _marker(rd)["superseded_evidence"]["successor"] == "ask-20261219T015959-cccccc"


def test_a_resume_of_the_same_run_stamps_nothing(tmp_path):
    rd = _ancestor(tmp_path)
    _run_dir(tmp_path, ANCESTOR)
    reason = f"Submitted to the engine as run {ANCESTOR}."
    evaluate = lambda payload: {"hookSpecificOutput": {  # noqa: E731
        "permissionDecision": "allow", "updatedInput": {"scriptPath": "x"}, "permissionDecisionReason": reason}}
    assert drain._mint(tmp_path, {}, _payload(), evaluate, set()) == ANCESTOR
    assert "successor" not in _marker(rd)["superseded_evidence"]
