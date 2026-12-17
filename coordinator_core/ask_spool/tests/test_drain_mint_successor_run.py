"""The drain mints a resume envelope's run from its `successorRunId` when the reason names no run."""
from __future__ import annotations

import json

import pytest

from coordinator_core.ask_spool import drain
from coordinator_core.hooks._engine_ask_gates import SUCCESSOR_RUN_KEY

RESUMED = "ask-20261216T100000-aaaaaa"
SUCCESSOR = "warp-2026-12-16-some-plan-aaaaaa-20261216T110000-bbbbbb"
REASON = "Engine submission: emitted resume-script.workflow.mjs this call."


def _reply(**hso_extra):
    return lambda payload: {"hookSpecificOutput": {
        "permissionDecision": "allow", "updatedInput": {"scriptPath": "x"},
        "permissionDecisionReason": REASON, **hso_extra}}


def _payload(resume=RESUMED):
    return {"session_id": "sess1", "tool_use_id": "tuR",
            "tool_input": {"name": "ask", "args": {"resume_run_id": resume}}}


def _run_dir(root, run_id, **submission):
    d = root / "scratch" / "warp" / run_id
    d.mkdir(parents=True, exist_ok=True)
    (d / "submission.json").write_text(json.dumps({"run_id": run_id, **submission}), encoding="utf-8")


def test_a_resume_envelope_naming_no_run_mints_its_successor_run_id(tmp_path):
    _run_dir(tmp_path, SUCCESSOR)
    assert drain._mint(tmp_path, {}, _payload(SUCCESSOR), _reply(**{SUCCESSOR_RUN_KEY: SUCCESSOR}), set()) == SUCCESSOR


def test_the_successor_key_wins_over_a_resume_id_the_reason_names(tmp_path):
    reason_naming = lambda payload: {"hookSpecificOutput": {  # noqa: E731
        "permissionDecision": "allow", "updatedInput": {"scriptPath": "x"},
        "permissionDecisionReason": f"Submitted as {RESUMED}.", SUCCESSOR_RUN_KEY: SUCCESSOR}}
    assert drain._mint(tmp_path, {}, _payload(SUCCESSOR), reason_naming, set()) == SUCCESSOR


def test_a_successor_key_that_is_not_a_run_id_is_still_refused(tmp_path):
    with pytest.raises(drain._Refused, match="named no run"):
        drain._mint(tmp_path, {}, _payload(), _reply(**{SUCCESSOR_RUN_KEY: "not-a-run"}), set())


def test_a_successor_key_of_another_sizing_than_the_payload_resume_is_still_refused(tmp_path):
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    rd = record_dir(tmp_path, RESUMED)
    rd.mkdir(parents=True)
    (rd / halted_run.HALTED_FILE).write_text(
        json.dumps({"status": halted_run.STATUS_HALTED, "sizing_rel": "state/sizings/a.yaml"}), encoding="utf-8")
    _run_dir(tmp_path, SUCCESSOR, sizing_rel="state/sizings/b.yaml")
    with pytest.raises(drain._Refused, match="not the payload's"):
        drain._mint(tmp_path, {}, _payload(), _reply(**{SUCCESSOR_RUN_KEY: SUCCESSOR}), set())
