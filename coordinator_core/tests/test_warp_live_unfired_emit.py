"""warp_live: an emitted-but-never-fired run is not a live claim on its sizing."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from coordinator_core import launch_records, warp_live
from coordinator_core.ops.dispatch_emit import run_token
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

SIZING = "state/sizings/mine.yaml"
SCRIPT = "scratch/warp/x.mjs"


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    return root


@pytest.fixture
def dirs(tmp_path, monkeypatch):
    managed = tmp_path / "managed"
    legacy = tmp_path / "legacy"
    managed.mkdir()
    legacy.mkdir()
    monkeypatch.setattr(warp_live, "managed_tempdir", lambda: managed)
    monkeypatch.setattr(warp_live, "legacy_top_level_path", lambda name: legacy / name)
    return managed, legacy


def _unfired_run_dir(repo, run_id):
    """The R1 shape: run.json, run-baton.json and requirements.md only."""
    directory = record_dir(repo, run_id)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "run.json").write_text("{}", encoding="utf-8")
    (directory / "run-baton.json").write_text("{}", encoding="utf-8")
    (directory / "requirements.md").write_text("# Requirements\n", encoding="utf-8")
    return directory


def test_an_unfired_emit_inside_the_grace_window_is_not_live(repo, dirs, tmp_path):
    run_token.mint(repo, "r1", SCRIPT, session_id="s1", sizing_rel=SIZING)
    directory = _unfired_run_dir(repo, "r1")
    transcript = tmp_path / "t.jsonl"
    transcript.write_text("", encoding="utf-8")
    assert sorted(p.name for p in directory.iterdir()) == ["requirements.md", "run-baton.json", "run.json"]
    assert warp_live.live_run_for_sizing(repo, SIZING, session_id="s1", transcript_path=str(transcript)) is None
    assert warp_live.live_run_for_sizing(repo, SIZING) is None


def test_a_launched_in_flight_run_for_the_same_sizing_is_still_live(repo, dirs, tmp_path):
    run_token.mint(repo, "r1", SCRIPT, session_id="s1", sizing_rel=SIZING)
    _unfired_run_dir(repo, "r1")
    Path(launch_records.record_path(str(dirs[0]), "s1", "w1")).write_text(
        json.dumps({"scriptPath": SCRIPT, "fired_at": 1.0}), encoding="utf-8"
    )
    transcript = tmp_path / "t.jsonl"
    transcript.write_text("", encoding="utf-8")
    assert warp_live.live_run_for_sizing(repo, SIZING, session_id="s1", transcript_path=str(transcript)) == "r1"


def test_an_unfired_token_does_not_mask_a_launched_run_for_the_same_sizing(repo, dirs, tmp_path):
    run_token.mint(repo, "r-unfired", "scratch/warp/old.mjs", session_id="s0", sizing_rel=SIZING)
    _unfired_run_dir(repo, "r-unfired")
    run_token.mint(repo, "r-live", SCRIPT, session_id="s1", sizing_rel=SIZING)
    Path(launch_records.record_path(str(dirs[0]), "s1", "w1")).write_text(
        json.dumps({"scriptPath": SCRIPT, "fired_at": 1.0}), encoding="utf-8"
    )
    transcript = tmp_path / "t.jsonl"
    transcript.write_text("", encoding="utf-8")
    assert (
        warp_live.live_run_for_sizing(repo, SIZING, session_id="s1", transcript_path=str(transcript)) == "r-live"
    )


@pytest.mark.parametrize("submission", ["absent", "metadata-only", "unreadable-transcript", "wrong-call"])
@pytest.mark.parametrize("age", [warp_live.OWNER_ROW_GRACE_SECONDS + 1, warp_live.UNLAUNCHED_GRACE_SECONDS + 1])
def test_unproven_owner_preserves_original_token(repo, dirs, tmp_path, monkeypatch, submission, age):
    sessions = tmp_path / "claude" / "sessions"
    sessions.mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(sessions.parent))
    (sessions / f"{os.getpid()}.json").write_text(
        json.dumps({"sessionId": "other", "pid": os.getpid()}), encoding="utf-8"
    )
    token = run_token.mint(repo, "r1", SCRIPT, session_id="s1", sizing_rel=SIZING)
    record = next(run_token.live_records(repo))
    directory = _unfired_run_dir(repo, "r1")
    (directory / "run-stage.json").write_text('{"stage":"staged","plan_started_at":1}', encoding="utf-8")
    if submission != "absent":
        transcript = tmp_path / "t.jsonl"
        call_id = "tu1" if submission in ("unreadable-transcript", "wrong-call") else None
        if submission == "wrong-call":
            Path(launch_records.record_path(str(dirs[0]), "s1", "w1")).write_text(
                json.dumps({"scriptPath": SCRIPT, "tool_use_id": "other", "fired_at": record["minted_at"] + 1}),
                encoding="utf-8",
            )
        warp_live.record_submission(repo, "r1", session_id="s1", transcript_path=str(transcript) if call_id else None,
                                    script_path=SCRIPT, sizing_rel=SIZING, tool_use_id=call_id)
    monkeypatch.setattr(warp_live.time, "time", lambda: record["minted_at"] + age)

    has_live_claim = submission != "absent" and age < warp_live.UNLAUNCHED_GRACE_SECONDS
    assert warp_live.live_run_for_sizing(repo, SIZING) == ("r1" if has_live_claim else None)
    assert run_token.admits(repo, "r1", token, SCRIPT)
    assert warp_live.run_ended_on_evidence(repo, record) is False
    assert warp_live._record_live(repo, record, None, None, [str(dirs[0])], records_only=True) is (
        age < warp_live.UNLAUNCHED_GRACE_SECONDS
    )
    assert warp_live._record_live(repo, record, None, None, [str(dirs[0])]) is (
        age < warp_live.UNLAUNCHED_GRACE_SECONDS
    )
    assert run_token.admits(repo, "r1", token, SCRIPT)


@pytest.mark.parametrize(("call_id", "launch_result", "ended"), [
    ("tu1", {}, True),
    ("tu1", {"status": "async_launched", "taskId": "w1"}, True),
    ("other", {"status": "async_launched", "taskId": "w1"}, False),
])
def test_only_the_submitted_call_can_retire_the_token(repo, dirs, tmp_path, monkeypatch, call_id, launch_result, ended):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    token = run_token.mint(repo, "r1", SCRIPT, session_id="s1", sizing_rel=SIZING)
    record = next(run_token.live_records(repo))
    transcript = tmp_path / "t.jsonl"
    result = {
        "message": {"content": [{"type": "tool_result", "tool_use_id": call_id}]},
        "toolUseResult": launch_result,
    }
    transcript.write_text(
        json.dumps(result) + "\n"
        "<task-notification><task-id>w1</task-id><status>completed</status></task-notification>\n",
        encoding="utf-8",
    )
    warp_live.record_submission(repo, "r1", session_id="s1", transcript_path=str(transcript),
                                script_path=SCRIPT, sizing_rel=SIZING, tool_use_id="tu1")

    assert warp_live.run_ended_on_evidence(repo, record) is ended
    assert run_token.admits(repo, "r1", token, SCRIPT) is (not ended)
