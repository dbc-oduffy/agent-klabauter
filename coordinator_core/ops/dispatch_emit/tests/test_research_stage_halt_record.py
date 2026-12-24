"""A stage-halted research run leaves `state/warp/<run_id>/halted.json` on every fire route."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from coordinator_core import workflow_watch
from coordinator_core.ops.dispatch_emit import (
    failed_fire_halt,
    halt_refire,
    halted_run,
    land_run_halt,
    pipeline_run,
    returned_halt,
)
from coordinator_core.ops.workflow_fire import fire, headless, notify

RUN = "pipeline-research-20261222T115055-10ce7a"
SIZING = "state/sizings/2026-12/x.yaml"
ONE = {"halted": "repo.tool-gate", "decision_required": ["tool gate refused: rag down"], "results": []}
MANY = {
    "results": [], "closed": None,
    "segment_halts": [
        {"segment": "a", "leg": "a", "skipped": True},
        {"segment": "repo", "leg": "repo", "halted": "repo.tool-gate", "decision_required": "rag down"},
    ],
}
SHAPES = pytest.mark.parametrize("result", [ONE, MANY], ids=["one-segment", "several-segments"])


@pytest.fixture(autouse=True)
def _no_spawns(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(halted_run, "_schedule_resume_build", lambda *_a, **_k: None)
    monkeypatch.setattr(halted_run, "find_split_trees", lambda *_a, **_k: [])
    monkeypatch.setattr(failed_fire_halt, "_commit", lambda *_a, **_k: {"committed": True, "sha": "abc"})
    monkeypatch.setattr(land_run_halt, "land", lambda *_a, **_k: {"committed": True, "sha": "abc"})


def _emitted(root: Path, run_id: str = RUN) -> Path:
    """The reported shape: the run exists under scratch/warp only."""
    scratch = root / "scratch" / "warp"
    (scratch / run_id).mkdir(parents=True)
    script = scratch / f"{run_id}.workflow.mjs"
    script.write_text("export const meta={};\nreturn " + json.dumps(ONE) + ";", encoding="utf-8")
    (scratch / f"{run_id}.workflow.mjs.emitted.json").write_text("{}", encoding="utf-8")
    (scratch / run_id / "submission.json").write_text(json.dumps(
        {"run_id": run_id, "script_path": str(script), "sizing_rel": SIZING, "submitted_at": 1.0}), encoding="utf-8")
    (root / SIZING).parent.mkdir(parents=True, exist_ok=True)
    (root / SIZING).write_text("x: 1\n", encoding="utf-8")
    return script


def _marker(root: Path, run_id: str = RUN) -> Path:
    return root / "state" / "warp" / run_id / "halted.json"


def _assert_record(root: Path) -> None:
    marker = json.loads(_marker(root).read_text(encoding="utf-8"))
    assert marker["status"] == "halted" and marker["halted"] == "repo.tool-gate"
    assert "repo.tool-gate" in marker["reason"] and "rag down" in marker["reason"]
    action = marker["next_action"]
    assert halt_refire.is_exit_next_action(action)
    assert action["call"].startswith("coordinator-invoke research.rerun_emit ") and RUN in action["call"]
    assert marker["resume_command"] == action["call"]
    assert pipeline_run.pipeline_run_state(root, RUN) == "halted"


@SHAPES
def test_watched_route(tmp_path: Path, result: dict) -> None:
    script = _emitted(tmp_path)
    workflow_watch._write_returned_halt(json.dumps(result), str(script), root=tmp_path)
    _assert_record(tmp_path)


@SHAPES
def test_headless_route(tmp_path: Path, result: dict) -> None:
    script = _emitted(tmp_path)
    record = {"run_id": RUN, "repo_root": str(tmp_path), "script_path": str(script), "executor": "headless"}
    outcome, basis, _ = fire.classify_returned_segment_halts(record, result)
    assert outcome == "halted"
    headless._halt_failed_fire(record, result, basis)
    assert record["halted_runs"] == [RUN]
    _assert_record(tmp_path)


def test_headless_execute_of_the_one_segment_script_ends_halted(tmp_path: Path) -> None:
    script = _emitted(tmp_path)
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    (artifacts / "start").touch()
    path = tmp_path / "record.json"
    path.write_text(json.dumps({"fire_id": "t", "run_id": RUN, "script_path": str(script),
        "script_sha256": hashlib.sha256(script.read_bytes()).hexdigest(), "repo_root": str(tmp_path),
        "artifact_dir": str(artifacts), "backend": "codex", "journal_path": str(artifacts / "journal.jsonl"),
        "timeout_s": 30}), encoding="utf-8")
    done = headless.execute(path)
    assert (done["outcome"], done["exit_code"]) == ("halted", 1), done
    _assert_record(tmp_path)


def test_driver_fire_is_classified_halted_and_marked(tmp_path: Path) -> None:
    script = _emitted(tmp_path)
    log = tmp_path / "fire.log"
    log.write_text(json.dumps({"type": "result", "subtype": "success", "is_error": False,
                               "result": json.dumps(ONE)}) + "\n", encoding="utf-8")
    record = {"fire_id": "f" * 32, "state": "exited", "log_path": str(log), "run_id": RUN,
              "repo_root": str(tmp_path), "script_path": str(script)}
    outcome, basis, _, _ = fire._classify_outcome(record)
    assert outcome == "halted"
    record.update(outcome=outcome, outcome_basis=basis)
    assert notify._owes_halt_outcome(record)
    assert failed_fire_halt.halt_unlanded_fire(record)["runs"] == [RUN]
    _assert_record(tmp_path)


def test_other_runs_get_no_marker(tmp_path: Path) -> None:
    script = _emitted(tmp_path)
    delivered = {**MANY, "closed": {"committed": True, "exit_code": 0}}
    record = {"run_id": RUN, "repo_root": str(tmp_path), "script_path": str(script)}
    assert fire.classify_returned_segment_halts(record, delivered) is None
    for result in (delivered, {"results": []}, {"halted": "free data"}):
        workflow_watch._write_returned_halt(json.dumps(result), str(script), root=tmp_path)
        assert not _marker(tmp_path).exists()
    (tmp_path / "scratch" / "warp" / RUN / "finished.md").write_text("done", encoding="utf-8")
    assert returned_halt.write_research_stage_halt(tmp_path, RUN, ONE) is None
    unknown = "pipeline-research-never-emitted"
    assert failed_fire_halt.halt_failed_fire(tmp_path, [unknown], "boom", result=ONE) == []
    assert not (tmp_path / "state" / "warp" / unknown).exists()
    assert returned_halt.research_stage_halt(ONE, "warp-x") is None
    assert fire._returned_halt_entries(ONE) == []


def test_an_existing_halt_is_kept(tmp_path: Path) -> None:
    _emitted(tmp_path)
    halted_run.write_halt_marker(_marker(tmp_path).parent, halted="ledger-check", sizing_rel=None)
    assert returned_halt.write_research_stage_halt(tmp_path, RUN, ONE) is None
    assert json.loads(_marker(tmp_path).read_text(encoding="utf-8"))["halted"] == "ledger-check"


def test_a_driver_halt_with_another_cause_keeps_the_existing_marker(tmp_path: Path) -> None:
    script = _emitted(tmp_path)
    halted_run.write_halt_marker(_marker(tmp_path).parent, halted="tool-gate", sizing_rel=SIZING)
    before = _marker(tmp_path).read_bytes()
    record = {"run_id": RUN, "repo_root": str(tmp_path), "script_path": str(script), "outcome": "halted",
              "outcome_basis": "the nested tool gate refused: rag down"}
    stamp = failed_fire_halt.halt_unlanded_fire(record)
    assert stamp["runs"] == [] and stamp["skipped"] == "no research stage halt", stamp
    assert _marker(tmp_path).read_bytes() == before


def test_a_long_decision_is_capped_in_the_reason() -> None:
    stage_halt = returned_halt.research_stage_halt({**ONE, "decision_required": ["x" * 5000]}, RUN)
    assert len(stage_halt["reason"]) == returned_halt._REASON_MAX


def test_an_end_of_run_belt_halt_outranks_an_earlier_segment_halt() -> None:
    result = {**MANY, "halted": "research_belt_failed", "reason": "belt agent returned no reply", "research_belt": {}}
    result.pop("closed")
    stage_halt = returned_halt.research_stage_halt(result, RUN)
    assert stage_halt["stage"] == "research_belt_failed" and "no reply" in stage_halt["reason"]


RERUN = "pipeline-scouts-20261222T120000-a1b2c3"


def _rerun_of(root: Path) -> Path:
    """The script `research.rerun_emit` re-emits: its own id, the origin run's brief."""
    _emitted(root)
    script = root / "scratch" / "warp" / f"{RERUN}.workflow.mjs"
    script.write_text("export const meta={};\nreturn " + json.dumps(ONE) + ";", encoding="utf-8")
    (script.parent / f"{script.name}.emitted.json").write_text(
        json.dumps({"brief": f"scratch/warp/{RUN}/ask.md", "pipeline": "scouts"}), encoding="utf-8")
    return script


def _headless(root: Path, script: Path, run_id: str, result: dict) -> dict:
    record = {"run_id": run_id, "repo_root": str(root), "script_path": str(script), "executor": "headless"}
    outcome, basis, _ = fire.classify_returned_segment_halts(record, result)
    assert outcome == "halted"
    headless._halt_failed_fire(record, result, basis)
    assert record["halted_runs"] == [run_id], record
    return json.loads(_marker(root, run_id).read_text(encoding="utf-8"))


def test_a_halted_rerun_is_recorded_with_a_call_the_rerun_op_accepts(tmp_path: Path, monkeypatch) -> None:
    from coordinator_core.ops import research_rerun_emit_op

    marker = _headless(tmp_path, _rerun_of(tmp_path), RERUN, ONE)
    assert marker["halted"] == "repo.tool-gate" and marker["sizing_rel"] == SIZING
    assert RERUN in marker["next_action"]["call"]
    seen: list = []
    monkeypatch.setattr(research_rerun_emit_op, "recorded_emit_input", lambda _r, rid: seen.append(rid) or {})
    with pytest.raises(Exception, match="emission receipt segments"):
        research_rerun_emit_op._handler({"run_id": RERUN}, tmp_path)
    assert seen == [RUN]


def test_a_pipeline_run_that_reruns_nothing_gets_no_marker(tmp_path: Path) -> None:
    script = _rerun_of(tmp_path)
    (script.parent / f"{script.name}.emitted.json").write_text(
        json.dumps({"brief": "docs/brief.md"}), encoding="utf-8")
    assert returned_halt.write_research_stage_halt(tmp_path, RERUN, ONE) is None
    assert not _marker(tmp_path, RERUN).exists()


def test_headless_research_belt_halt_is_recorded(tmp_path: Path) -> None:
    script = _emitted(tmp_path)
    belt = {"halted": "research_belt_failed", "kind": "research_belt_failed", "results": [],
            "reason": "pre-planning research belt: p agent_failed: returned no reply", "research_belt": {}}
    record = {"run_id": RUN, "repo_root": str(tmp_path), "script_path": str(script), "executor": "headless"}
    headless._halt_failed_fire(record, belt, "engine refused or halted: research_belt_failed")
    marker = json.loads(_marker(tmp_path).read_text(encoding="utf-8"))
    assert marker["halted"] == "research_belt_failed" and "returned no reply" in marker["reason"]
    assert halt_refire.is_exit_next_action(marker["next_action"])


def _refused(run_id: str = RUN) -> dict:
    return {
        "results": [], "closed": {"committed": False, "exit_code": 2},
        "halted_by": {"leg": "research-close", "halted": "close_refused", "exit_code": 2, "committed": False},
        "next_action": {"op": "research.close", "params": {"run_id": run_id, "sizing": SIZING}},
    }


def test_headless_refused_close_is_recorded_without_a_record_dir(tmp_path: Path) -> None:
    script = _emitted(tmp_path)
    assert not _marker(tmp_path).parent.exists()
    marker = _headless(tmp_path, script, RUN, _refused())
    assert marker["halted"] == "research_close_failed" and "exit_code=2" in marker["reason"]
    assert marker["next_action"]["call"].startswith("coordinator-invoke research.close ")
    assert marker["failed_close"]["run_id"] == RUN


def test_watched_refused_close_is_recorded_without_a_record_dir(tmp_path: Path) -> None:
    script = _emitted(tmp_path)
    workflow_watch._write_returned_halt(json.dumps(_refused()), str(script), root=tmp_path)
    marker = json.loads(_marker(tmp_path).read_text(encoding="utf-8"))
    assert marker["halted"] == "research_close_failed"
    assert marker["next_action"]["call"].startswith("coordinator-invoke research.close ")


def test_a_refusal_naming_another_run_or_an_unemitted_run_is_not_recorded(tmp_path: Path) -> None:
    _emitted(tmp_path)
    unknown = "pipeline-research-never-emitted"
    assert failed_fire_halt.halt_failed_fire(tmp_path, [RUN], "boom", result=_refused("other")) == []
    assert failed_fire_halt.halt_failed_fire(tmp_path, [unknown], "boom", result=_refused(unknown)) == []
    assert not _marker(tmp_path).exists() and not (tmp_path / "state" / "warp" / unknown).exists()


def test_a_driver_fire_with_a_refused_close_is_recorded_and_owes_no_commit(tmp_path: Path) -> None:
    script = _emitted(tmp_path)
    log = tmp_path / "fire.log"
    log.write_text(json.dumps({"type": "result", "subtype": "success", "is_error": False,
                               "result": json.dumps(_refused())}) + "\n", encoding="utf-8")
    record = {"fire_id": "f" * 32, "state": "exited", "log_path": str(log), "run_id": RUN,
              "repo_root": str(tmp_path), "script_path": str(script), "outcome": "failed"}
    stamp = failed_fire_halt.halt_unlanded_fire(record)
    assert stamp["runs"] == [] and stamp["halted"] == "research_close_failed", stamp
    assert _marker(tmp_path).is_file()


BELT = {"halted": "research_belt_failed", "results": [], "reason": "belt agent returned no reply", "research_belt": {}}


@pytest.mark.parametrize("run_id,result", [(RERUN, ONE), (RUN, BELT), (RUN, _refused())], ids=["rerun", "belt", "close"])
def test_headless_execute_leaves_a_record(tmp_path: Path, run_id: str, result: dict) -> None:
    script = _rerun_of(tmp_path) if run_id == RERUN else _emitted(tmp_path)
    script.write_text("export const meta={};\nreturn " + json.dumps(result) + ";", encoding="utf-8")
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    (artifacts / "start").touch()
    path = tmp_path / "record.json"
    path.write_text(json.dumps({"fire_id": "t", "run_id": run_id, "script_path": str(script),
        "script_sha256": hashlib.sha256(script.read_bytes()).hexdigest(), "repo_root": str(tmp_path),
        "artifact_dir": str(artifacts), "backend": "codex", "journal_path": str(artifacts / "journal.jsonl"),
        "timeout_s": 30}), encoding="utf-8")
    done = headless.execute(path)
    assert done["exit_code"] == 1, done
    assert json.loads(_marker(tmp_path, run_id).read_text(encoding="utf-8"))["status"] == "halted", done


def _revised(root: Path) -> None:
    """A record file under scratch/warp, which makes `record_dir` resolve the run to scratch."""
    (root / "scratch" / "warp" / RUN / "revisions.jsonl").write_text("", encoding="utf-8")


@pytest.mark.parametrize("revised", [False, True], ids=["bare", "scratch-record"])
def test_a_failed_fire_is_recorded_under_state_warp(tmp_path: Path, revised: bool) -> None:
    _emitted(tmp_path)
    if revised:
        _revised(tmp_path)
    assert failed_fire_halt.halt_failed_fire(tmp_path, [RUN], "boom") == [RUN]
    marker = json.loads(_marker(tmp_path).read_text(encoding="utf-8"))
    assert marker["halted"] == "run_failed" and "boom" in marker["reason"]
    assert marker["sizing_rel"] == SIZING and marker["next_action"]


def test_a_failed_unlanded_fire_is_recorded_without_a_record_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    script = _emitted(tmp_path)
    monkeypatch.setattr(failed_fire_halt, "superseding_fire", lambda *_a: None)
    record = {"fire_id": "f" * 32, "state": "exited", "log_path": "", "run_id": RUN,
              "repo_root": str(tmp_path), "script_path": str(script), "outcome": "failed"}
    stamp = failed_fire_halt.halt_unlanded_fire(record)
    assert stamp["runs"] == [RUN], stamp
    assert json.loads(_marker(tmp_path).read_text(encoding="utf-8"))["halted"] == "run_failed"


def test_a_failed_fire_of_a_rerun_takes_the_origin_sizing(tmp_path: Path) -> None:
    _rerun_of(tmp_path)
    assert failed_fire_halt.halt_failed_fire(tmp_path, [RERUN], "boom") == [RERUN]
    assert json.loads(_marker(tmp_path, RERUN).read_text(encoding="utf-8"))["sizing_rel"] == SIZING


def test_a_failed_fire_of_a_delivered_or_standalone_run_creates_nothing(tmp_path: Path) -> None:
    script = _rerun_of(tmp_path)
    (script.parent / f"{script.name}.emitted.json").write_text(json.dumps({"brief": "docs/brief.md"}), encoding="utf-8")
    (tmp_path / "scratch" / "warp" / RUN / "finished.md").write_text("done", encoding="utf-8")
    assert failed_fire_halt.halt_failed_fire(tmp_path, [RUN, RERUN], "boom") == []
    assert not (tmp_path / "state" / "warp").exists()


@pytest.mark.parametrize("revised", [False, True], ids=["bare", "scratch-record"])
def test_a_refused_close_is_recorded_under_state_warp_and_cleared(tmp_path: Path, revised: bool) -> None:
    from coordinator_core.ops.dispatch_emit import research_close_halt

    _emitted(tmp_path)
    if revised:
        _revised(tmp_path)
    params = {"run_id": RUN, "sizing": SIZING}
    out = research_close_halt.settle_close_reply(tmp_path, params, {"exit_code": 2, "error": "refused"})
    assert out["halt_record"] == [f"state/warp/{RUN}/halted.json"], out
    cleared = research_close_halt.settle_close_reply(tmp_path, params, {"exit_code": 0, "committed": True})
    assert cleared.get("halt_record_cleared") == [f"state/warp/{RUN}/halted.json"], cleared
