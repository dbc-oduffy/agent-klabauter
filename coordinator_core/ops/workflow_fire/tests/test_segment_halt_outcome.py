"""A fire whose nested segment halted and that landed nothing resolves `halted` with a nonzero exit, never `clean`."""
from __future__ import annotations

import json
from pathlib import Path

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


def test_halted_is_settled_and_a_version_bump_reclassifies_a_prior_clean(tmp_path):
    _stage(tmp_path, "staged")
    stale = _record(tmp_path, _envelope(), segment_halts=[HALT], outcome="clean", outcome_basis="old",
                    _annotation_version=fire._ANNOTATION_VERSION - 1)
    assert fire._refresh_record_state(stale)["outcome"] == "halted"
