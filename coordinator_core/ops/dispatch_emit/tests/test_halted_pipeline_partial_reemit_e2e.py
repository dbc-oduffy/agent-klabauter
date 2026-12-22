"""A halted sized single-segment research run partially re-emits from its research.close rerun_emit, keeping its sizing, close and revisions."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import op as op_module
from coordinator_core.ops.dispatch_emit.op import _dispatch_emit, _requirement_notes
from coordinator_core.ops.dispatch_emit.pipeline_run import (
    _sizing_binding as _SIZING_BOUND, append_revision, halted_rel, mark_halted, newest_run_for_sizing, revisions_rel,
)
from coordinator_core.ops.dispatch_emit.tests.test_cli_research_route import _write_sizing, repo  # noqa: F401

pytestmark = pytest.mark.complete

QUESTIONS = ("--research-question", "What is X?")


def _rerun_labels(script: str):
    match = re.search(r"^const RERUN_LABELS = (\[.*\]);$", script, re.M)
    return json.loads(match.group(1)) if match else None


def _first_emit(repo: Path) -> tuple[str, str, dict, str]:
    rel = _write_sizing(repo, "--research-class", "scouts", *QUESTIONS)
    reply = _dispatch_emit({"from_sizing": rel, "target_root": str(repo), "session_id": "sess-1"})
    script = Path(reply["path"]).read_text(encoding="utf-8")
    return rel, reply["run_id"], reply["next_action"], script


def test_a_halted_sized_single_segment_partial_reemit_keeps_close_sizing_and_revisions(repo) -> None:
    rel, halted_run, close, script = _first_emit(repo)
    assert close["op"] == "research.close" and close["params"]["sizing"] == rel
    assert _SIZING_BOUND(rel).search(script)

    run_name = Path(newest_run_for_sizing(repo, rel)).name
    assert run_name.endswith(halted_run) or halted_run in run_name
    mark_halted(repo, run_name, "example_retrieval_repo_cadence")
    assert (repo / halted_rel(run_name)).is_file()
    append_revision(repo, run_name, "narrow to cell A", "pm", "note")
    append_revision(repo, run_name, "also cover cell B", "pm", "note")
    before = _requirement_notes(repo, rel)
    assert [n["note"] for n in before] == ["narrow to cell A", "also cover cell B"]

    rerun_emit = close["params"]["rerun_emit"]
    assert Path(rerun_emit["from_sizing"]).as_posix().endswith(rel) and "pipeline" not in rerun_emit

    reply = _dispatch_emit({**rerun_emit, "session_id": "sess-1", "labels": ["scout:1"]})
    new_script = Path(reply["path"]).read_text(encoding="utf-8")

    assert "research.close" in new_script
    assert _SIZING_BOUND(rel).search(new_script)
    assert _rerun_labels(new_script) == ["scout:1"]
    assert Path(reply["path"]).name != f"{run_name}.workflow.mjs"
    assert reply["run_id"] != halted_run

    notes = _requirement_notes(repo, rel)
    assert [(n["id"], n["note"], n["run"]) for n in notes] == [
        (n["id"], n["note"], run_name) for n in before
    ]
    assert [n["id"] for n in notes] == ["revision-1", "revision-2"]
    assert len({n["note"] for n in notes}) == len(notes)
    assert (repo / revisions_rel(Path(newest_run_for_sizing(repo, rel)).name)).is_file()


def test_an_unsized_single_segment_keeps_the_pipeline_route_replay(repo) -> None:
    from coordinator_core.ops.dispatch_emit.pipeline_manifest import PipelineInputs, load_manifest, validate

    manifest = load_manifest(op_module._pipeline_content_root(), "scouts")
    inputs = PipelineInputs(
        brief="brief.md", subjects=(), scratch_dir="scratch/run", flags={},
        lists={"questions": ["q1"]}, validator=None,
    )
    rerun = op_module._cadence_rerun_emit(repo, [(manifest, inputs, validate(manifest, inputs))], {})
    assert rerun["pipeline"] == "scouts" and "from_sizing" not in rerun
