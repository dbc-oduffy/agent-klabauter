"""A fire whose nested segment halted and that landed nothing resolves `halted` with a nonzero exit, never `clean`."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.workflow_fire import fire

HALT = {"segment": "pipeline-research", "leg": "pipeline-research", "halted": "repo.tool-gate"}
NEXT = {"op": "dispatch.emit", "params": {"labels": ["scout-sonnet:1"]}}


def _envelope(result=None) -> str:
    body = {"type": "result", "subtype": "success", "is_error": False}
    if result is not None:
        body["result"] = result
    return json.dumps(body) + "\n"


def _record(tmp_path: Path, log_text: str, **overrides) -> dict:
    log = tmp_path / "fire.log"
    log.write_text(log_text, encoding="utf-8")
    record = {
        "fire_id": "f" * 32, "pid": 999999, "state": "exited", "exit_code": 0, "log_path": str(log),
        "log_size_bytes": len(log_text), "started_at": 1_000_000.0, "status_checked_at": 1_000_060.0,
        "run_id": "run-h", "repo_root": str(tmp_path),
    }
    record.update(overrides)
    return record


def _stage(tmp_path: Path, stage: str, **extra) -> None:
    run_dir = tmp_path / "state" / "warp" / "run-h"
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "run-stage.json").write_text(json.dumps({"stage": stage, **extra}), encoding="utf-8")


def test_record_segment_halts_without_landing_is_halted_with_nonzero_exit(tmp_path):
    _stage(tmp_path, "staged")
    refreshed = fire._refresh_record_state(_record(tmp_path, _envelope(), segment_halts=[HALT]))
    assert refreshed["outcome"] == "halted"
    assert refreshed["exit_code"] != 0 and refreshed["driver_exit_code"] == 0
    assert "pipeline-research" in refreshed["outcome_basis"] and "repo.tool-gate" in refreshed["outcome_basis"]


def test_run_stage_segment_halts_name_the_remedy(tmp_path):
    _stage(tmp_path, "staged", segment_halts=[HALT], next_action=NEXT)
    outcome, basis, _, _ = fire._classify_outcome(_record(tmp_path, _envelope()))
    assert outcome == "halted" and "scout-sonnet:1" in basis


def test_workflow_return_value_in_the_envelope_is_read(tmp_path):
    _stage(tmp_path, "staged")
    result = json.dumps({"results": [], "segment_halts": [HALT]})
    outcome, basis, _, _ = fire._classify_outcome(_record(tmp_path, _envelope(result)))
    assert outcome == "halted" and "repo.tool-gate" in basis


def test_a_landed_run_with_segment_halts_is_unaffected(tmp_path):
    _stage(tmp_path, "landed")
    refreshed = fire._refresh_record_state(_record(tmp_path, _envelope(), segment_halts=[HALT]))
    assert refreshed["outcome"] == "clean" and refreshed["exit_code"] == 0


def test_no_segment_halts_and_not_landed_stays_not_landed(tmp_path):
    _stage(tmp_path, "staged")
    assert fire._classify_outcome(_record(tmp_path, _envelope()))[0] == "not_landed"


def test_a_record_without_run_id_needs_a_landing_sha(tmp_path):
    bare = _record(tmp_path, _envelope(), run_id=None, segment_halts=[HALT])
    assert fire._classify_outcome(bare)[0] == "halted"
    landed = _record(tmp_path, _envelope(), run_id=None, segment_halts=[HALT], landing={"sha": "a" * 40})
    assert fire._classify_outcome(landed)[0] == "clean"


def test_headless_journal_return_with_segment_halts_is_halted(tmp_path):
    _stage(tmp_path, "staged")
    record = _record(tmp_path, "", executor="headless")
    outcome, basis, halts = fire.classify_returned_segment_halts(record, {"closed": None, "segment_halts": [HALT]})
    assert outcome == "halted" and halts == [HALT]
    assert "pipeline-research" in basis and "repo.tool-gate" in basis


def test_headless_journal_return_that_landed_or_has_no_halts_stays_clean(tmp_path):
    _stage(tmp_path, "landed")
    assert fire.classify_returned_segment_halts(_record(tmp_path, ""), {"segment_halts": [HALT]}) is None
    _stage(tmp_path, "staged")
    assert fire.classify_returned_segment_halts(_record(tmp_path, ""), {"results": []}) is None
    assert fire.classify_returned_segment_halts(_record(tmp_path, ""), "not a dict") is None


def test_headless_halt_without_run_id_needs_a_landing_sha(tmp_path):
    result = {"segment_halts": [HALT]}
    bare = _record(tmp_path, "", run_id=None)
    assert fire.classify_returned_segment_halts(bare, result)[0] == "halted"
    landed = _record(tmp_path, "", run_id=None, landing={"sha": "a" * 40})
    assert fire.classify_returned_segment_halts(landed, result) is None


def test_returned_halted_by_or_refused_close_names_the_leg_and_data_stays_clean(tmp_path):
    _stage(tmp_path, "staged")
    record = _record(tmp_path, "", run_id=None)
    refused = {"leg": "research-close", "halted": "close_refused", "exit_code": 1, "committed": False}
    for result, leg in (({"halted_by": refused}, "research-close"), ({"closed": {"committed": False}}, "research-close"),
                        ({"halted_by": {"leg": "scout", "halted": "x"}}, "scout")):
        outcome, basis, halts = fire.classify_returned_segment_halts(record, result)
        assert outcome == "halted" and leg in basis and halts[0]["leg"] == leg
    for result in ({"halted_by": {"reason": "data"}}, {"closed": None}, {"closed": {"committed": True, "exit_code": 0}}):
        assert fire.classify_returned_segment_halts(record, result) is None
    landed = _record(tmp_path, "", run_id=None, landing={"sha": "a" * 40})
    assert fire.classify_returned_segment_halts(landed, {"halted_by": refused}) is None


def test_halted_is_settled_and_a_version_bump_reclassifies_a_prior_clean(tmp_path):
    _stage(tmp_path, "staged")
    stale = _record(tmp_path, _envelope(), segment_halts=[HALT], outcome="clean", outcome_basis="old",
                    _annotation_version=fire._ANNOTATION_VERSION - 1)
    assert fire._refresh_record_state(stale)["outcome"] == "halted"


@pytest.mark.parametrize("prior", [None, {"status": "halted", "halted": "plan_gate", "reason": "own halt"}])
def test_headless_execute_records_halted_outcome_for_a_returned_segment_halt(tmp_path, prior):
    import hashlib
    import shutil

    from coordinator_core.ops.workflow_fire import headless

    if shutil.which("node") is None:
        pytest.skip("Node is required for Workflow execution")
    _stage(tmp_path, "staged")
    if prior:
        (tmp_path / "state" / "warp" / "run-h" / "halted.json").write_text(json.dumps(prior), encoding="utf-8")
    source = tmp_path / "run.mjs"
    source.write_text(
        "export const meta = {};\nreturn { closed: null, segment_halts: " + json.dumps([HALT]) + " };",
        encoding="utf-8",
    )
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    (artifacts / "start").touch()
    record_path = tmp_path / "record.json"
    record_path.write_text(json.dumps({
        "fire_id": "test-fire", "run_id": "run-h", "script_path": str(source),
        "script_sha256": hashlib.sha256(source.read_bytes()).hexdigest(), "repo_root": str(tmp_path),
        "artifact_dir": str(artifacts), "backend": "codex", "journal_path": str(artifacts / "journal.jsonl"),
        "timeout_s": 10,
    }), encoding="utf-8")
    outcome = headless.execute(record_path, terminal_runner=lambda *a: None)
    assert outcome["outcome"] == "halted" and outcome["exit_code"] == 1 and outcome["driver_exit_code"] == 0
    assert outcome["segment_halts"] == [HALT]
    assert "repo.tool-gate" in outcome["outcome_basis"]
    marker = json.loads((tmp_path / "state" / "warp" / "run-h" / "halted.json").read_text(encoding="utf-8"))
    if prior:
        assert marker == prior
    else:
        assert marker["status"] == "halted" and "repo.tool-gate" in marker["reason"]
