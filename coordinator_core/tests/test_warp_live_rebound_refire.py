"""warp_live: a rebound re-fire is never read ended by an earlier launch of the same script."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from coordinator_core import launch_records, warp_live
from coordinator_core.ops.dispatch_emit import run_token

SIZING = "state/sizings/mine.yaml"
SCRIPT = "scratch/warp/run.workflow.mjs"
OLD_TASK = "w11old"
NEW_TASK = "wknew"
NEW_TU = "tu-new"


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    return root


@pytest.fixture
def managed(tmp_path, monkeypatch):
    directory = tmp_path / "managed"
    legacy = tmp_path / "legacy"
    directory.mkdir()
    legacy.mkdir()
    monkeypatch.setattr(warp_live, "managed_tempdir", lambda: directory)
    monkeypatch.setattr(warp_live, "legacy_top_level_path", lambda name: legacy / name)
    return directory


def _record(directory, name, **fields):
    body = {"scriptPath": SCRIPT, **fields}
    Path(launch_records.record_path(str(directory), "s1", name)).write_text(json.dumps(body), encoding="utf-8")


def _terminal(task):
    return (
        f"<task-notification><task-id>{task}</task-id><status>completed</status>"
        "<result>halted: ledger-check</result></task-notification>\n"
    )


def _launch_line(tool_use_id, task):
    obj = {
        "type": "user",
        "message": {"content": [{"type": "tool_result", "tool_use_id": tool_use_id}]},
        "toolUseResult": {"status": "async_launched", "taskType": "local_workflow", "taskId": task},
    }
    return json.dumps(obj) + "\n"


def _setup(repo, tmp_path, managed, *, tool_use_id=NEW_TU, transcript_body=None):
    run_token.mint(repo, "r1", SCRIPT, session_id="s1", sizing_rel=SIZING)
    minted = time.time()
    _record(managed, OLD_TASK, fired_at=int(minted) - 600, tool_use_id="tu-old", task_id=OLD_TASK)
    transcript = tmp_path / "t.jsonl"
    transcript.write_text(
        _terminal(OLD_TASK) if transcript_body is None else transcript_body, encoding="utf-8"
    )
    warp_live.record_submission(
        repo, "r1", session_id="s1", transcript_path=str(transcript), script_path=SCRIPT,
        sizing_rel=SIZING, tool_use_id=tool_use_id,
    )
    return transcript


def _live_after(repo, transcript):
    by_sizing = warp_live.live_run_for_sizing(repo, SIZING, session_id="s1", transcript_path=str(transcript))
    by_session = warp_live.live_run_for_session(repo, "s1", transcript_path=str(transcript))
    return by_sizing, by_session


def test_an_earlier_launch_terminal_never_consumes_the_rebound_token(repo, managed, tmp_path):
    transcript = _setup(repo, tmp_path, managed)
    assert _live_after(repo, transcript) == ("r1", "r1")
    assert run_token.live_records(repo)


def test_the_run_is_consumed_once_its_own_launch_is_captured_and_terminal(repo, managed, tmp_path):
    transcript = _setup(repo, tmp_path, managed)
    _record(managed, NEW_TASK, fired_at=int(time.time()), tool_use_id=NEW_TU, task_id=NEW_TASK)
    transcript.write_text(_terminal(OLD_TASK) + _terminal(NEW_TASK), encoding="utf-8")
    assert _live_after(repo, transcript) == (None, None)
    assert not list(run_token.live_records(repo))


def test_an_uncaptured_launch_ends_on_the_transcript_launch_result(repo, managed, tmp_path):
    body = _terminal(OLD_TASK) + _launch_line(NEW_TU, NEW_TASK) + _terminal(NEW_TASK)
    transcript = _setup(repo, tmp_path, managed, transcript_body=body)
    assert warp_live.live_run_for_sizing(repo, SIZING, session_id="s1", transcript_path=str(transcript)) is None


def test_a_pending_record_is_not_taken_as_an_earlier_launchs_task(repo, managed, tmp_path):
    transcript = _setup(repo, tmp_path, managed, transcript_body=_terminal(NEW_TU))
    _record(managed, NEW_TU, pending=True, run_id=None, fired_at=int(time.time()), tool_use_id=NEW_TU)
    assert _live_after(repo, transcript) == ("r1", "r1")


def test_without_a_submitted_tool_use_id_a_launch_before_the_mint_is_not_this_runs(repo, managed, tmp_path):
    transcript = _setup(repo, tmp_path, managed, tool_use_id=None)
    assert _live_after(repo, transcript) == ("r1", "r1")


def test_without_a_submitted_tool_use_id_a_launch_in_the_mints_own_second_counts(repo, managed, tmp_path):
    transcript = _setup(repo, tmp_path, managed, tool_use_id=None)
    _record(managed, NEW_TASK, fired_at=int(time.time()), tool_use_id=NEW_TU, task_id=NEW_TASK)
    transcript.write_text(_terminal(NEW_TASK), encoding="utf-8")
    assert _live_after(repo, transcript) == (None, None)


def _notice(run_id: str, at: float) -> str:
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(at))
    result = json.dumps({"run_id": run_id, "halted": "review_blocked"})
    text = (
        "<task-notification><task-id>w11old</task-id><status>completed</status>"
        f"<result>{result}</result></task-notification>"
    )
    return json.dumps({"type": "user", "timestamp": stamp, "message": {"content": text}}) + "\n"


@pytest.mark.parametrize("age, live", [(-600, True), (5, False)], ids=["earlier-attempt", "this-attempt"])
def test_only_a_notice_of_this_attempt_ends_a_resumed_run(repo, tmp_path, managed, age, live):
    run_token.mint(repo, "r1", SCRIPT, session_id="s1", sizing_rel=SIZING)
    minted = next(r for r in run_token.live_records(repo) if r["run_id"] == "r1")["minted_at"]
    transcript = tmp_path / "t.jsonl"
    blob = json.loads(_notice("r1", minted - 600))
    blob = json.dumps({"type": "api-request-blob", "message": blob["message"]}, separators=(",", ":")) + "\n"
    transcript.write_text(_notice("r1", minted + age) + blob, encoding="utf-8")

    ended = warp_live._run_ended(
        "s1", SCRIPT, str(transcript), minted, [str(managed)], None, None, "r1", repo
    )

    assert (ended is None) is live, ended


def test_an_absolute_launch_record_matches_the_tokens_relative_script(repo, managed):
    now = time.time()
    body = {"scriptPath": str(repo / SCRIPT), "fired_at": int(now), "tool_use_id": NEW_TU}
    Path(launch_records.record_path(str(managed), "s1", NEW_TASK)).write_text(json.dumps(body), encoding="utf-8")

    assert warp_live._own_launch_ids("s1", SCRIPT, [str(managed)], None, now) == [NEW_TASK]
    assert warp_live._own_launch_ids("s1", "warp/other.workflow.mjs", [str(managed)], None, now) == []


def test_another_runs_notice_that_quotes_this_run_does_not_end_it():
    call = "coordinator-invoke dispatch.resume_paused '" + json.dumps({"run_id": "r1"}) + "'"

    def line(result: dict) -> str:
        text = (
            "<task-notification><task-id>w1</task-id><status>completed</status>"
            f"<result>{json.dumps(result)}</result></task-notification>"
        )
        return json.dumps({"type": "user", "message": {"content": text}}) + "\n"

    assert warp_live._terminal_result_names_run(line({"run_id": "r1", "owed": call}), "r1")
    assert not warp_live._terminal_result_names_run(line({"run_id": "r2", "owed": call}), "r1")


@pytest.mark.parametrize("age, live", [(-60, True), (5, False)], ids=["before-the-submit", "after-the-submit"])
def test_a_finish_notice_after_the_mint_but_before_the_submit_is_the_earlier_attempts(repo, tmp_path, managed, age, live):
    """example-retrieval-repo 437832: the halting attempt minted the next token 4 s before its own finish notice."""
    run_token.mint(repo, "r1", SCRIPT, session_id="s1", sizing_rel=SIZING)
    submitted = time.time() + 120
    transcript = tmp_path / "t.jsonl"
    transcript.write_text(_notice("r1", submitted + age), encoding="utf-8")
    warp_live.record_submission(
        repo, "r1", session_id="s1", transcript_path=str(transcript), script_path=SCRIPT,
        sizing_rel=SIZING, tool_use_id=NEW_TU,
    )
    path = warp_live._submission_path(repo, "r1")
    path.write_text(json.dumps({**json.loads(path.read_text(encoding="utf-8")), "submitted_at": submitted}), encoding="utf-8")
    assert _live_after(repo, transcript) == (("r1", "r1") if live else (None, None))
    assert bool(list(run_token.live_records(repo))) is live
