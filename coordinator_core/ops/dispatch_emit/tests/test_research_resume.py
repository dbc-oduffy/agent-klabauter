"""research_resume: which halted runs qualify, the recomputed call, identity and the successor link."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from coordinator_core.hooks import submit_engine_ask
from coordinator_core.ipc import CallerFacingValidationError
from coordinator_core.ops import research_rerun_emit_op
from coordinator_core.ops.dispatch_emit import (
    failed_fire_halt, halted_run, pipeline_run, requirements_ledger as rl, research_resume as rr, returned_halt,
    staged_stall,
)

ORIGIN = "pipeline-research-topic-20260101T000000-aaaaaa"
RERUN = "pipeline-scouts-20260102T000000-bbbbbb"
LATER = "pipeline-scouts-20260103T000000-cccccc"


@pytest.fixture(autouse=True)
def fired(monkeypatch):
    runs: set = set()
    monkeypatch.setattr(staged_stall, "fire_records_for_run", lambda root, run_id: [1] if run_id in runs else [])
    return runs


def _emit(root: Path, run_id: str, at: float, origin: str = ORIGIN, session: str = rr.EMITTER) -> None:
    base = root / "scratch" / "warp"
    base.mkdir(parents=True, exist_ok=True)
    (base / f"{run_id}.workflow.mjs").write_text("//\n", encoding="utf-8")
    receipt = base / f"{run_id}.workflow.mjs.emitted.json"
    receipt.write_text(json.dumps({"brief": f"scratch/warp/{origin}/ask.md", "session_id": session}), encoding="utf-8")
    os.utime(receipt, (at, at))


def _halt(root: Path, run_id: str, kind: str = "scouts", sizing=None, call_for=None) -> Path:
    folder = pipeline_run.state_run_dir(root, run_id)
    halted_run.write_halt_marker(
        folder, halted=kind, sizing_rel=sizing, reason="r",
        next_action=failed_fire_halt._rerun_next_action(call_for or run_id, "r"), marker_only=True,
    )
    return folder


def _event(root: Path, run_id: str) -> dict:
    return {"repo": str(root), "research_origin": ORIGIN, "clearing_witness": {"kind": "run_ended", "ref": run_id}}


@pytest.fixture
def root(tmp_path):
    repo = tmp_path.resolve()
    _emit(repo, ORIGIN, 1000)
    return repo


def test_candidate_from_the_stage_halt_writer(root):
    result = {"halted": "scouts", "results": [], "decision_required": "no sources"}
    assert returned_halt.write_research_stage_halt(root, ORIGIN, result) is not None
    assert rr.candidate(root, ORIGIN) == ORIGIN


def test_candidate_from_the_failed_fire_writer_of_a_rerun(root):
    _emit(root, RERUN, 2000)
    _halt(root, RERUN, "driver_exited_unstaged")
    assert rr.candidate(root, RERUN) == ORIGIN


def test_candidate_refuses_no_marker_unsafe_id_and_another_runs_call(root):
    assert rr.candidate(root, ORIGIN) is None
    assert rr.candidate(root, "../x") is None
    _halt(root, ORIGIN, call_for=RERUN)
    assert rr.candidate(root, ORIGIN) is None


def test_candidate_refuses_a_marker_naming_a_sizing(root):
    _halt(root, ORIGIN, sizing="state/sizings/x.yaml")
    assert rr.candidate(root, ORIGIN) is None


@pytest.mark.parametrize("kind", [
    "research", "review_blocked", "research_belt", "research_belt_failed", "targeted-tests-failed",
    "deleted", "stage_agent_refused", "post_land_tripwire_red",
])
def test_needs_em(kind):
    assert rr.needs_em({"halted": kind})


@pytest.mark.parametrize("kind", ["usage_limit", "driver_exited_unstaged", "scouts", "run_failed"])
def test_does_not_need_em(kind):
    assert rr.needs_em({"halted": kind}) is None


def test_unstarted_rerun_and_later_rerun(root, fired):
    _emit(root, RERUN, 2000)
    assert rr.unstarted_rerun(root, ORIGIN, 1500) == RERUN
    assert rr.unstarted_rerun(root, ORIGIN, 2500) is None
    assert rr.later_rerun(root, ORIGIN, ORIGIN) is None
    fired.add(RERUN)
    assert rr.unstarted_rerun(root, ORIGIN, 1500) is None
    assert rr.later_rerun(root, ORIGIN, ORIGIN) == RERUN
    assert rr.later_rerun(root, ORIGIN, RERUN) is None


def test_later_rerun_counts_finished_not_halted_or_foreign(root, fired):
    _emit(root, RERUN, 2000)
    _halt(root, RERUN)
    _emit(root, LATER, 3000, origin="pipeline-research-other-20260101T000000-dddddd")
    fired.add(LATER)
    assert rr.later_rerun(root, ORIGIN, ORIGIN) is None
    assert rr.unstarted_rerun(root, ORIGIN, 1500) is None
    _emit(root, LATER, 3000)
    finished = root / pipeline_run.finished_rel(LATER)
    finished.parent.mkdir(parents=True)
    finished.write_text("done", encoding="utf-8")
    fired.clear()
    assert rr.later_rerun(root, ORIGIN, RERUN) == LATER


def test_recompute_returns_params_or_refuses(root, monkeypatch):
    monkeypatch.setattr(research_rerun_emit_op, "_handler", lambda params: {"params": {"got": params["run_id"]}})
    assert rr.recompute(root, ORIGIN) == {"got": ORIGIN}
    for error, text in ((CallerFacingValidationError("no input"), "no input"), (KeyError("k"), "KeyError")):
        def boom(params, error=error):
            raise error
        monkeypatch.setattr(research_rerun_emit_op, "_handler", boom)
        with pytest.raises(rr.RerunRefused, match=text):
            rr.recompute(root, ORIGIN)


def test_emit_returns_the_script_or_refuses(root, monkeypatch):
    reply = {"path": f"scratch/warp/{RERUN}.workflow.mjs", "sha256": "ab", "ok": True}
    monkeypatch.setattr(submit_engine_ask, "_default_emit", lambda params, repo: dict(reply))
    assert rr.emit(root, {}) == {"run_id": RERUN, "script_path": reply["path"], "sha256": "ab"}
    reply["ok"] = False
    with pytest.raises(rr.RerunRefused):
        rr.emit(root, {})


def test_identity(root):
    assert rr.identity(root, ORIGIN, _event(root, ORIGIN)) is None
    folder = _halt(root, ORIGIN)
    key = rr.identity(root, ORIGIN, _event(root, ORIGIN))
    assert "research-rerun" in key
    for change in (
        {"repo": "elsewhere"}, {"research_origin": RERUN}, {"clearing_witness": {"kind": "run_ended", "ref": RERUN}},
    ):
        assert rr.identity(root, ORIGIN, {**_event(root, ORIGIN), **change}) is None
    rr.link(root, ORIGIN, RERUN)
    rr.settle(root, ORIGIN, RERUN)
    assert halted_run.read_strict(folder)["status"] == halted_run.STATUS_SUPERSEDED
    assert rr.identity(root, ORIGIN, _event(root, ORIGIN)) is None
    assert rr.identity(root, ORIGIN, _event(root, ORIGIN), launched=True) == key


def test_link_and_settle_repeat(root):
    folder = _halt(root, ORIGIN)
    for _ in range(2):
        rr.link(root, ORIGIN, RERUN)
    assert rl.read_run(rl.run_dir(root, RERUN))[rl.RESUMED_FROM_FIELD] == ORIGIN
    rr.settle(root, ORIGIN, RERUN)
    before = (folder / "halted.json").read_bytes()
    rr.settle(root, ORIGIN, LATER)
    assert (folder / "halted.json").read_bytes() == before


def test_keep_evidence(root):
    scratch = root / "scratch" / "warp" / ORIGIN
    scratch.mkdir(parents=True)
    (scratch / "a.md").write_text("first", encoding="utf-8")
    kept = rr.keep_evidence(root, ORIGIN, f"scratch/warp/{ORIGIN}")
    assert kept.name == f"{ORIGIN}.kept-{ORIGIN}"
    (scratch / "a.md").write_text("second", encoding="utf-8")
    assert rr.keep_evidence(root, ORIGIN, str(scratch)) == kept
    assert (kept / "a.md").read_text(encoding="utf-8") == "first"
    with pytest.raises(rr.RerunRefused):
        rr.keep_evidence(root, RERUN, f"scratch/warp/{ORIGIN}/a.md")
    assert not rr.keep_evidence(root, RERUN, "scratch/warp/absent").exists()


def test_carry_revisions_once(root):
    pipeline_run.append_revision(root, ORIGIN, "narrow the scope", "em", "note")
    for _ in range(2):
        rr.carry_revisions(root, ORIGIN, RERUN)
    rr.carry_revisions(root, RERUN, LATER)
    for run_id in (RERUN, LATER):
        (entry,) = pipeline_run.revision_entries(root, run_id)
        assert entry["note"] == f"carried from {ORIGIN}: revision-1\n\nnarrow the scope"


def test_origin_of_follows_resumed_from_then_the_brief_and_stops_on_a_cycle(root):
    minted = "pipeline-research-topic-20260102T000000-eeeeee"
    _emit(root, minted, 2000)
    assert rr.origin_of(root, minted) == ORIGIN
    own = "pipeline-research-topic-20260103T000000-ffffff"
    _emit(root, own, 3000, origin=own)
    assert rr.origin_of(root, own) == own
    rr.link(root, minted, own)
    assert rr.origin_of(root, own) == ORIGIN
    rr.link(root, own, ORIGIN)
    assert rr.origin_of(root, own) is not None
    assert rr.origin_of(root, "warp-x") is None


def test_an_ems_own_emit_is_not_adopted(root):
    _emit(root, RERUN, 2000, session="em-session")
    assert rr.unstarted_rerun(root, ORIGIN, 1500) is None
