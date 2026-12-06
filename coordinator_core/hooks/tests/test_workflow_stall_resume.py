"""workflow_stall_resume_text names a stalled run's exact resume call."""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import time

import pytest

from coordinator_core.hooks import postuse_advisory_dispatch as mod
from coordinator_core.workflow_watch import stall
from pathlib import Path

SID = "sess-1"
NOW = 2_000_000_000.0


@pytest.fixture
def tdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    d = tmp_path / "tmp"
    d.mkdir()
    monkeypatch.setattr(mod, "_managed_tmpdir", lambda: str(d))
    return d


def _age(path, seconds) -> None:
    t = NOW - seconds
    os.utime(path, (t, t))


def _run(tmp_path, name, *, settled: bool = False, transcript_age: int = 7200):
    run_dir = tmp_path / name
    (run_dir / "subagents").mkdir(parents=True)
    events = [{"type": "started", "agentId": "a1", "key": "k1", "label": "scout"}]
    if settled:
        events.append({"type": "result", "agentId": "a1", "key": "k1"})
    journal = run_dir / "journal.jsonl"
    journal.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
    transcript = run_dir / "subagents" / "agent-a1.jsonl"
    transcript.write_text("{}\n", encoding="utf-8")
    _age(journal, 7200)
    _age(transcript, transcript_age)
    return run_dir


def _rec_path(tdir, session, task) -> Path:
    return pathlib.Path(mod._workflow_run_record_path(str(tdir), session, task))


def _record(tdir, run_dir, *, session=SID, task: str = "t1", run: str = "wf_1", fired_at=NOW - 3600, args=None):
    rec = {
        "run_id": run, "scriptPath": "scripts/x.workflow.mjs",
        "args": {"repoRoot": str(tdir)} if args is None else args,
        "fired_at": fired_at, "session_id": session, "task_id": task,
        "tool_use_id": "tu1", "transcript_dir": str(run_dir),
    }
    script = tdir / rec["scriptPath"]
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text("", encoding="utf-8")
    _rec_path(tdir, session, task).write_text(json.dumps(rec), encoding="utf-8")
    return rec


def _warp_record(tdir, run_dir, root: Path, *, stage: "str | None", script_exists: bool = True):
    run = "warp-x-20261130T155632-d844ef"
    script = root / "scratch" / "warp" / f"{run}.workflow.mjs"
    rec = _record(tdir, run_dir)
    rec["scriptPath"] = str(script)
    if script_exists:
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text("", encoding="utf-8")
    if stage:
        stage_dir = root / "state" / "warp" / run
        stage_dir.mkdir(parents=True)
        (stage_dir / "run-stage.json").write_text(json.dumps({"stage": stage}), encoding="utf-8")
    _rec_path(tdir, SID, "t1").write_text(json.dumps(rec), encoding="utf-8")
    return rec


def test_missing_script_yields_nothing_and_drops_record(tmp_path: Path, tdir) -> None:
    _warp_record(tdir, _run(tmp_path, "r1"), tmp_path / "repo", stage=None, script_exists=False)
    assert mod.workflow_stall_resume_text(SID, "", NOW) == ""
    assert not _rec_path(tdir, SID, "t1").exists()


@pytest.mark.parametrize("stage", ["landed", "halted", "complete"])
def test_terminal_run_stage_yields_nothing_and_drops_record(tmp_path: Path, tdir, stage) -> None:
    _warp_record(tdir, _run(tmp_path, "r1"), tmp_path / "repo", stage=stage)
    assert mod.workflow_stall_resume_text(SID, "", NOW) == ""
    assert not _rec_path(tdir, SID, "t1").exists()


def test_gone_task_of_landed_run_yields_nothing_and_drops_record(tmp_path: Path, tdir) -> None:
    _warp_record(tdir, _run(tmp_path, "r1"), tmp_path / "repo", stage="landed")
    gone = _transcript(tmp_path, json.dumps({"content": "Error: No task found with ID: t1"}))
    assert mod.workflow_stall_resume_text(SID, gone, NOW) == ""
    assert not _rec_path(tdir, SID, "t1").exists()


def test_live_script_non_terminal_stage_still_advised(tmp_path: Path, tdir) -> None:
    _warp_record(tdir, _run(tmp_path, "r1"), tmp_path / "repo", stage="executing")
    assert "stalled" in mod.workflow_stall_resume_text(SID, "", NOW)
    assert _rec_path(tdir, SID, "t1").exists()


def test_stalled_run_names_original_call(tmp_path: Path, tdir) -> None:
    rec = _record(tdir, _run(tmp_path, "r1"))
    text = mod.workflow_stall_resume_text(SID, "", NOW)
    assert stall.render_resume_call("wf_1", rec["scriptPath"], rec["args"], "t1") in text
    assert "wf_1" in text and "scout" in text and "t1" in text
    assert json.dumps(rec["args"]) in text


def test_settled_run_yields_nothing(tmp_path: Path, tdir) -> None:
    _record(tdir, _run(tmp_path, "r1", settled=True))
    assert mod.workflow_stall_resume_text(SID, "", NOW) == ""


def test_fresh_transcript_yields_nothing(tmp_path: Path, tdir) -> None:
    _record(tdir, _run(tmp_path, "r1", transcript_age=10))
    assert mod.workflow_stall_resume_text(SID, "", NOW) == ""


def test_stopped_marker_yields_nothing(tmp_path: Path, tdir) -> None:
    _record(tdir, _run(tmp_path, "r1"))
    open(stall.stopped_marker_path(str(tdir), SID, "t1"), "w", encoding="utf-8").close()
    assert mod.workflow_stall_resume_text(SID, "", NOW) == ""


def _transcript(tmp_path, text) -> str:
    p = tmp_path / "session.jsonl"
    p.write_text(text + "\n", encoding="utf-8")
    return str(p)


def test_reaped_task_reported_once_then_silent(tmp_path: Path, tdir) -> None:
    _record(tdir, _run(tmp_path, "r1"))
    tp = _transcript(tmp_path, json.dumps({"content": "Error: No task found with ID: t1"}))
    first = mod.workflow_stall_resume_text(SID, tp, NOW)
    assert "abandoned" in first and "wf_1" in first
    assert mod.workflow_stall_resume_text(SID, tp, NOW) == ""


def test_other_tasks_no_task_found_leaves_live_run_advised(tmp_path: Path, tdir) -> None:
    _record(tdir, _run(tmp_path, "r1"))
    tp = _transcript(tmp_path, json.dumps({"content": "Error: No task found with ID: zzz"}))
    text = mod.workflow_stall_resume_text(SID, tp, NOW)
    assert "abandoned" not in text and 'TaskStop({"task_id": "t1"})' in text


@pytest.mark.parametrize("status", ["completed", "failed", "killed"])
def test_finished_task_yields_nothing_and_retires_record(tmp_path: Path, tdir, status) -> None:
    _record(tdir, _run(tmp_path, "r1"))
    note = (f"<task-notification><task-id>t1</task-id><status>{status}</status>"
            "</task-notification>")
    tp = _transcript(tmp_path, json.dumps({"content": note}))
    assert mod.workflow_stall_resume_text(SID, tp, NOW) == ""
    assert not _rec_path(tdir, SID, "t1").exists()


def test_completion_seen_before_stall_stays_silent_after_it_leaves_the_tail(tmp_path: Path, tdir) -> None:
    run_dir = _run(tmp_path, "r1", transcript_age=10)  # fresh: not yet stalled
    _record(tdir, run_dir)
    note = "<task-notification><task-id>t1</task-id><status>completed</status></task-notification>"
    tp = _transcript(tmp_path, json.dumps({"content": note}))
    assert mod.workflow_stall_resume_text(SID, tp, NOW) == ""
    # the run's journal later reads stalled and the notification has scrolled away
    _age(run_dir / "subagents" / "agent-a1.jsonl", 7200)
    tp2 = _transcript(tmp_path, json.dumps({"content": "unrelated later turn"}))
    assert mod.workflow_stall_resume_text(SID, tp2, NOW) == ""
    assert mod.workflow_stall_resume_text(SID, "", NOW) == ""


def test_other_tasks_completion_leaves_live_run_advised(tmp_path: Path, tdir) -> None:
    _record(tdir, _run(tmp_path, "r1"))
    note = "<task-notification><task-id>zzz</task-id><status>completed</status></task-notification>"
    tp = _transcript(tmp_path, json.dumps({"content": note}))
    assert 'TaskStop({"task_id": "t1"})' in mod.workflow_stall_resume_text(SID, tp, NOW)
    assert _rec_path(tdir, SID, "t1").exists()


def test_paused_task_yields_nothing(tmp_path: Path, tdir) -> None:
    _record(tdir, _run(tmp_path, "r1"))
    tp = _transcript(tmp_path, json.dumps({"content": "Task t1 is not running, status: paused"}))
    assert mod.workflow_stall_resume_text(SID, tp, NOW) == ""


def test_other_tasks_paused_leaves_live_run_advised(tmp_path: Path, tdir) -> None:
    _record(tdir, _run(tmp_path, "r1"))
    tp = _transcript(tmp_path, json.dumps({"content": "Task zzz is not running, status: paused"}))
    assert 'TaskStop({"task_id": "t1"})' in mod.workflow_stall_resume_text(SID, tp, NOW)


def test_run_superseded_by_newer_live_run_yields_nothing(tmp_path: Path, tdir) -> None:
    _record(tdir, _run(tmp_path, "r1"), task="old", run="wf_old", fired_at=NOW - 5000)
    _record(tdir, _run(tmp_path, "r2", transcript_age=10), task="new", run="wf_new",
            fired_at=NOW - 4000)
    assert mod.workflow_stall_resume_text(SID, "", NOW) == ""


def test_newer_run_of_other_script_does_not_supersede(tmp_path: Path, tdir) -> None:
    _record(tdir, _run(tmp_path, "r1"), task="old", run="wf_old", fired_at=NOW - 5000)
    _record(tdir, _run(tmp_path, "r2", transcript_age=10), task="new", run="wf_new",
            fired_at=NOW - 4000, args={"other": 1})
    assert 'TaskStop({"task_id": "old"})' in mod.workflow_stall_resume_text(SID, "", NOW)


def _sizing_record(tdir, run_dir, *, sizing, task, run, fired_at, script) -> None:
    rec = _record(tdir, run_dir, task=task, run=run, fired_at=fired_at, args={"sizing": sizing})
    rec["scriptPath"] = script
    _rec_path(tdir, SID, task).write_text(json.dumps(rec), encoding="utf-8")


def test_refire_of_same_sizing_under_new_script_supersedes(tmp_path: Path, tdir) -> None:
    _sizing_record(tdir, _run(tmp_path, "r1"), sizing="s.yaml", task="old", run="wf_old",
                   fired_at=NOW - 5000, script="scripts/warp-1.workflow.mjs")
    _sizing_record(tdir, _run(tmp_path, "r2", transcript_age=10), sizing="s.yaml", task="new",
                   run="wf_new", fired_at=NOW - 4000, script="scripts/warp-2.workflow.mjs")
    assert mod.workflow_stall_resume_text(SID, "", NOW) == ""


def test_refire_of_same_sizing_landed_supersedes_gone_task(tmp_path: Path, tdir) -> None:
    _sizing_record(tdir, _run(tmp_path, "r1"), sizing="s.yaml", task="old", run="wf_old",
                   fired_at=NOW - 5000, script="scripts/warp-1.workflow.mjs")
    _sizing_record(tdir, _run(tmp_path, "r2", settled=True), sizing="s.yaml", task="new",
                   run="wf_new", fired_at=NOW - 4000, script="scripts/warp-2.workflow.mjs")
    tp = _transcript(tmp_path, json.dumps({"content": "Error: No task found with ID: old"}))
    assert mod.workflow_stall_resume_text(SID, tp, NOW) == ""


def test_refire_of_other_sizing_does_not_supersede(tmp_path: Path, tdir) -> None:
    _sizing_record(tdir, _run(tmp_path, "r1"), sizing="s.yaml", task="old", run="wf_old",
                   fired_at=NOW - 5000, script="scripts/warp-1.workflow.mjs")
    _sizing_record(tdir, _run(tmp_path, "r2", transcript_age=10), sizing="t.yaml", task="new",
                   run="wf_new", fired_at=NOW - 4000, script="scripts/warp-2.workflow.mjs")
    assert 'TaskStop({"task_id": "old"})' in mod.workflow_stall_resume_text(SID, "", NOW)


def test_newer_stalled_rerun_does_not_supersede(tmp_path: Path, tdir) -> None:
    _record(tdir, _run(tmp_path, "r1"), task="old", run="wf_old", fired_at=NOW - 5000)
    _record(tdir, _run(tmp_path, "r2"), task="new", run="wf_new", fired_at=NOW - 4000)
    assert "Workflow run" in mod.workflow_stall_resume_text(SID, "", NOW)


def test_another_sessions_record_yields_nothing(tmp_path: Path, tdir) -> None:
    _record(tdir, _run(tmp_path, "r1"), session="other")
    assert mod.workflow_stall_resume_text(SID, "", NOW) == ""


def test_stall_line_given_once_per_window_then_again_after_it(tmp_path: Path, tdir) -> None:
    _record(tdir, _run(tmp_path, "r1"))
    assert "wf_1" in mod.workflow_stall_resume_text(SID, "", NOW)
    assert mod.workflow_stall_resume_text(SID, "", NOW + 1) == ""
    inside = NOW + mod._STALL_ADVISORY_WINDOW_SECONDS - 1
    assert mod.workflow_stall_resume_text(SID, "", inside) == ""
    after = NOW + mod._STALL_ADVISORY_WINDOW_SECONDS + 1
    assert "wf_1" in mod.workflow_stall_resume_text(SID, "", after)


def test_record_naming_another_session_yields_nothing(tmp_path: Path, tdir) -> None:
    _record(tdir, _run(tmp_path, "r1"), session="other")
    _rec_path(tdir, SID, "t1").write_text(
        _rec_path(tdir, "other", "t1").read_text(encoding="utf-8"), encoding="utf-8")
    assert mod.workflow_stall_resume_text(SID, "", NOW) == ""


def test_record_past_horizon_yields_nothing(tmp_path: Path, tdir) -> None:
    _record(tdir, _run(tmp_path, "r1"), fired_at=NOW - stall.STALL_HORIZON_SECONDS - 1)
    assert mod.workflow_stall_resume_text(SID, "", NOW) == ""


def test_unsafe_session_id_yields_nothing(tdir) -> None:
    assert mod.workflow_stall_resume_text("../x", "", NOW) == ""


def test_newest_record_per_run_wins(tmp_path: Path, tdir) -> None:
    run_dir = _run(tmp_path, "r1")
    _record(tdir, run_dir, task="old", fired_at=NOW - 5000)
    _record(tdir, run_dir, task="new", fired_at=NOW - 4000)
    open(stall.stopped_marker_path(str(tdir), SID, "old"), "w", encoding="utf-8").close()
    text = mod.workflow_stall_resume_text(SID, "", NOW)
    assert 'TaskStop({"task_id": "new"})' in text


def test_twenty_records_one_stalled_within_budget_no_subprocess(tmp_path: Path, tdir, monkeypatch: pytest.MonkeyPatch) -> None:
    for i in range(19):
        _record(tdir, _run(tmp_path, f"ok{i}", settled=True), task=f"o{i}", run=f"wf_ok{i}")
    _record(tdir, _run(tmp_path, "stuck"), task="tS", run="wf_stuck")

    def boom(*a, **k):
        raise AssertionError("subprocess spawned")

    monkeypatch.setattr(subprocess, "Popen", boom)
    start = time.process_time()
    text = mod.workflow_stall_resume_text(SID, "", NOW)
    elapsed = time.process_time() - start
    assert "wf_stuck" in text
    assert elapsed < 0.05


_NO_PROOF = "a missing harness task id is not evidence of foreign ownership"


def _scripted_record(tdir, tmp_path, run_dir, receipt: "dict | None") -> None:
    script = tmp_path / "x.workflow.mjs"
    script.write_text("", encoding="utf-8")
    if receipt is not None:
        pathlib.Path(str(script) + ".emitted.json").write_text(json.dumps(receipt), encoding="utf-8")
    rec = _record(tdir, run_dir)
    rec["scriptPath"] = str(script)
    _rec_path(tdir, SID, "t1").write_text(json.dumps(rec), encoding="utf-8")


def _gone(tmp_path) -> str:
    return _transcript(tmp_path, json.dumps({"content": "Error: No task found with ID: t1"}))


_RECEIPT = {"session_id": SID, "sizing_path": "state/sizings/s.yaml",
            "serves": {"ask_rows": ["R1", "R2"], "pm_turn": 7}}


def test_stalled_notice_carries_ownership_proof_sizing_and_served_ask(tmp_path: Path, tdir) -> None:
    _scripted_record(tdir, tmp_path, _run(tmp_path, "r1"), _RECEIPT)
    text = mod.workflow_stall_resume_text(SID, "", NOW)
    assert f"Owned by this session ({SID})" in text
    assert "sizing: state/sizings/s.yaml" in text
    assert "serves PM ask: R1 turn 7" in text
    assert _NO_PROOF in text


def test_abandoned_notice_carries_the_same_and_drops_or_ignore(tmp_path: Path, tdir) -> None:
    _scripted_record(tdir, tmp_path, _run(tmp_path, "r1"), _RECEIPT)
    text = mod.workflow_stall_resume_text(SID, _gone(tmp_path), NOW)
    assert "abandoned" in text
    assert f"Owned by this session ({SID})" in text
    assert "sizing: state/sizings/s.yaml" in text and "serves PM ask: R1 turn 7" in text
    assert _NO_PROOF in text
    assert "or ignore" not in text


def test_no_sidecar_says_sizing_unknown_and_still_names_the_owner(tmp_path: Path, tdir) -> None:
    _scripted_record(tdir, tmp_path, _run(tmp_path, "r1"), None)
    for tp in ("", _gone(tmp_path)):
        text = mod.workflow_stall_resume_text(SID, tp, NOW)
        assert f"Owned by this session ({SID})" in text
        assert "sizing: unknown" in text and "serves PM ask: unknown" in text
        assert _NO_PROOF in text
        for m in tdir.glob("workflow-stall-told-*"):
            m.unlink()
        for m in tdir.glob("*stopped*"):
            m.unlink()


def test_emitter_differing_from_firer_names_both_ids(tmp_path: Path, tdir) -> None:
    _scripted_record(tdir, tmp_path, _run(tmp_path, "r1"), {**_RECEIPT, "session_id": "sess-emit"})
    text = mod.workflow_stall_resume_text(SID, "", NOW)
    assert f"Owned by this session ({SID}; script emitted by sess-emit)" in text


def test_ask_row_without_turn_names_the_row_only(tmp_path: Path, tdir) -> None:
    _scripted_record(tdir, tmp_path, _run(tmp_path, "r1"),
                     {"session_id": SID, "sizing_path": "s.yaml", "serves": {"ask_rows": ["R1"], "pm_turn": None}})
    text = mod.workflow_stall_resume_text(SID, "", NOW)
    assert "serves PM ask: R1;" in text and "turn" not in text.split("serves PM ask:")[1].split(";")[0]


def test_workflow_stall_resume_text_contract_for_doe_stop_shim() -> None:
    # External consumer: DoE coordinator/hooks/scripts/stop-workflow-stall.py (DoE commit 90ffb846d7)
    # imports this symbol from this exact module and fails open silently if it moves or renames.
    import importlib
    import inspect

    mod = importlib.import_module("coordinator_core.hooks.postuse_advisory_dispatch")
    fn = getattr(mod, "workflow_stall_resume_text")
    assert list(inspect.signature(fn).parameters) == ["session_id", "transcript_path", "now"]
