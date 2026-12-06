"""prep_gate SPINE: a writes: [] row asking for replay inputs or metrics must declare scratch_outputs."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.roadmap import prep_gate as pg
from coordinator_core.roadmap.tests.test_prep_gate import _CLEAN_FM, _write_plan

pytestmark = pytest.mark.complete


def _row(row_id: str, body: str, writes: str = "writes: []", extra: str = "", kind: str = "verification") -> str:
    return (
        f"- id: {row_id}\n  title: Row {row_id}\n  body: {body}\n  change_kind: {kind}\n"
        f"  surface: coordinator_core/roadmap/prep_gate.py\n  {writes}\n"
        f"  queue_scope: project\n  disposition: open\n{extra}"
    )


def _spine_class(tmp_path: Path, spine: str) -> dict:
    (tmp_path / "coordinator_core").mkdir(parents=True, exist_ok=True)
    plan = _write_plan(tmp_path, frontmatter=_CLEAN_FM, spine=spine)
    return pg.gate_plan(tmp_path, plan)["classes"]["SPINE"]


_ASK = "Replay the run and retain the replay inputs and metrics for review."


def test_empty_writes_row_asking_for_metrics_without_scratch_outputs_is_flagged(tmp_path):
    result = _spine_class(tmp_path, _row("C0", _ASK))
    assert result["kind"] == pg.SCRATCH_OUTPUTS_UNDECLARED_KIND
    assert "row C0 asks for replay inputs or metrics but declares no scratch_outputs" in result["detail"]
    assert "scratch_outputs: [run_dir:evidence/evidence.json]" in result["detail"]


def test_the_emitted_entry_is_one_scratch_outputs_parses(tmp_path):
    from coordinator_core.ops.dispatch_emit import scratch_outputs

    assert scratch_outputs.parse("C0", ["run_dir:evidence/evidence.json"])


def test_flagged_row_with_empty_scratch_outputs_list_is_still_flagged(tmp_path):
    result = _spine_class(tmp_path, _row("C0", _ASK, extra="  scratch_outputs: []\n"))
    assert result["kind"] == pg.SCRATCH_OUTPUTS_UNDECLARED_KIND


def test_acceptance_text_alone_triggers_the_check(tmp_path):
    spine = _row("C0", "Measure the thing.", extra="  acceptance: \"capture metrics to a file\"\n")
    assert _spine_class(tmp_path, spine)["kind"] == pg.SCRATCH_OUTPUTS_UNDECLARED_KIND


def test_declared_scratch_outputs_pass(tmp_path):
    spine = _row("C0", _ASK, extra="  scratch_outputs: [run_dir:C0/evidence/metrics.json]\n")
    assert _spine_class(tmp_path, spine)["status"] == "PASS"


def test_code_edit_row_with_tracked_writes_mentioning_metrics_is_not_flagged(tmp_path):
    spine = _row(
        "C0", _ASK, writes="writes: [coordinator_core/roadmap/prep_gate.py]", kind="code-edit"
    )
    assert _spine_class(tmp_path, spine)["status"] == "PASS"


def test_empty_writes_row_without_an_evidence_ask_is_not_flagged(tmp_path):
    assert _spine_class(tmp_path, _row("C0", "Decide whether the premise holds."))["status"] == "PASS"


def test_malformed_scratch_outputs_entry_is_a_spine_finding_with_the_parse_message(tmp_path):
    spine = _row("C0", _ASK, extra="  scratch_outputs: [\"elsewhere:x.json\"]\n")
    result = _spine_class(tmp_path, spine)
    assert result["status"] != "PASS"
    assert "scratch_outputs entry" in result["detail"]


def test_persist_the_measurements_ask_is_flagged(tmp_path):
    result = _spine_class(tmp_path, _row("C0", "Run it and save the measurements for review."))
    assert result["kind"] == pg.SCRATCH_OUTPUTS_UNDECLARED_KIND


def test_persist_and_dump_verbs_are_flagged(tmp_path):
    for ask in ("Persist the replay inputs for review.", "Dump the metrics to a file."):
        assert _spine_class(tmp_path, _row("C0", ask))["kind"] == pg.SCRATCH_OUTPUTS_UNDECLARED_KIND


def test_record_the_evidence_ledger_is_not_flagged(tmp_path):
    assert _spine_class(tmp_path, _row("C0", "Record the evidence ledger entry."))["status"] == "PASS"
