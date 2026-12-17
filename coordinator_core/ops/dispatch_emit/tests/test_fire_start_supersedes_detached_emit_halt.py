"""A fire bind supersedes a stale detached-emit `run_failed` halt whose script stands; any other halt stays halted."""

from __future__ import annotations

import json
from pathlib import Path

from coordinator_core.ops.dispatch_emit import ask_contract as c
from coordinator_core.ops.dispatch_emit import emit_failure, halted_run

RUN = "warp-x-9929be-20261217T000000-abc123"
DETACHED = f"the detached emit of {RUN} failed: boom; recovery: abandon"


def _halt(root: Path, refusal: str, origin=emit_failure.ORIGIN_DETACHED_EMIT, script: bool = True) -> None:
    c.write_run_stage_at(c.record_dir(root, RUN), "minted", session_id="s")
    if script:
        path = root / c.RUN_DIR_ROOT / f"{RUN}.workflow.mjs"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("// script\n", encoding="utf-8")
    assert emit_failure.record(root, RUN, sizing_rel=None, refusal=refusal, session_id=None, origin=origin)


def _marker(root: Path) -> dict:
    return halted_run._read(c.record_dir(root, RUN))


def _stage(root: Path) -> dict:
    return json.loads((c.record_dir(root, RUN) / c.RUN_STAGE_FILE).read_text(encoding="utf-8"))


def test_a_detached_origin_halt_with_its_script_is_superseded_and_the_fire_bound(tmp_path):
    _halt(tmp_path, DETACHED)
    assert _stage(tmp_path)["stage"] == "halted"
    assert c.stamp_run_fire(tmp_path, RUN, "f1", "g1") is True
    marker = _marker(tmp_path)
    assert marker["status"] == halted_run.STATUS_SUPERSEDED
    assert marker[halted_run.SUPERSEDED_EVIDENCE_FIELD] == {"kind": "fire-started", "fire_id": "f1"}
    stage = _stage(tmp_path)
    assert stage["fire_id"] == "f1" and stage["stage"] not in c._HEARTBEAT_TERMINAL


def test_a_legacy_prefix_halt_without_the_origin_field_is_superseded(tmp_path):
    for refusal in (DETACHED, f"emit defect: the detached emit of {RUN} failed with x"):
        _halt(tmp_path, refusal, origin=None)
        assert emit_failure.FAILURE_ORIGIN_FIELD not in _marker(tmp_path)
        assert c.stamp_run_fire(tmp_path, RUN, "f1") is True
        assert _marker(tmp_path)["status"] == halted_run.STATUS_SUPERSEDED


def test_another_run_failed_reason_is_untouched_and_refused(tmp_path):
    _halt(tmp_path, "emit-failed: ValueError: plan state broke", origin=None)
    before = (c.record_dir(tmp_path, RUN) / c.RUN_STAGE_FILE).read_bytes()
    assert c.stamp_run_fire(tmp_path, RUN, "f1") is False
    assert _marker(tmp_path)["status"] == halted_run.STATUS_HALTED
    assert (c.record_dir(tmp_path, RUN) / c.RUN_STAGE_FILE).read_bytes() == before


def test_a_detached_halt_with_no_script_is_untouched_and_refused(tmp_path):
    _halt(tmp_path, DETACHED, script=False)
    assert c.stamp_run_fire(tmp_path, RUN, "f1") is False
    assert _marker(tmp_path)["status"] == halted_run.STATUS_HALTED
    assert _stage(tmp_path)["stage"] == "halted"


def test_fire_status_marks_no_halt_pending_once_the_halt_is_superseded(tmp_path):
    from coordinator_core.ops.workflow_fire import fire

    _halt(tmp_path, DETACHED)
    assert c.stamp_run_fire(tmp_path, RUN, "f1") is True
    record = {"state": "running", "run_id": RUN, "repo_root": str(tmp_path), "fire_id": "f1"}
    fire._mark_halt_pending(record, str(tmp_path))
    assert "halt_pending" not in record and record.get("stage") != "halting"
