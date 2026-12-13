"""Warp retirement requires owner evidence appropriate to the run and provider."""

from __future__ import annotations

import json
import os
from pathlib import Path

import psutil
import pytest

from coordinator_core import launch_records, warp_live
from coordinator_core.ops.dispatch_emit import run_token
from coordinator_core.session import external_registry

SIZING = "state/sizings/mine.yaml"
SCRIPT = "scratch/warp/x.mjs"
CODEX_OWNER = "00000000-0000-4000-8000-000000034aa1"


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    return root


@pytest.fixture
def sessions(tmp_path, monkeypatch):
    managed = tmp_path / "managed"
    legacy = tmp_path / "legacy"
    managed.mkdir()
    legacy.mkdir()
    monkeypatch.setattr(warp_live, "managed_tempdir", lambda: managed)
    monkeypatch.setattr(warp_live, "legacy_top_level_path", lambda name: legacy / name)
    Path(launch_records.record_path(str(managed), "s1", "w1")).write_text(
        json.dumps({"scriptPath": SCRIPT, "fired_at": 1.0}), encoding="utf-8"
    )
    config = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    return config / "sessions"


@pytest.fixture
def fired(repo, tmp_path):
    run_token.mint(repo, "r1", SCRIPT, session_id="s1", sizing_rel=SIZING)
    transcript = tmp_path / "t.jsonl"
    transcript.write_text("", encoding="utf-8")
    warp_live.record_submission(
        repo, "r1", session_id="s1", transcript_path=str(transcript), script_path=SCRIPT,
        sizing_rel=SIZING, tool_use_id="tu1",
    )
    return str(transcript)


def _live(repo, transcript):
    return warp_live.live_run_for_sizing(repo, SIZING, session_id="s1", transcript_path=transcript)


def _row(sessions, session_id, pid):
    (sessions / f"{pid}.json").write_text(
        json.dumps({"sessionId": session_id, "pid": pid}), encoding="utf-8"
    )


def test_no_row_in_an_existing_registry_past_the_grace_window_ends_the_run_and_consumes_the_token(
    repo, sessions, fired, monkeypatch
):
    sessions.mkdir(parents=True)
    _row(sessions, "other", os.getpid())
    real = warp_live.time.time()
    monkeypatch.setattr(warp_live.time, "time", lambda: real + warp_live.OWNER_ROW_GRACE_SECONDS + 5)
    assert _live(repo, fired) is None
    assert not run_token.is_live(repo, "r1")


def test_row_with_a_dead_pid_ends_the_run(repo, sessions, fired):
    sessions.mkdir(parents=True)
    _row(sessions, "s1", 2**22 + 12345)
    assert _live(repo, fired) is None
    assert not run_token.is_live(repo, "r1")


def test_row_with_a_live_pid_keeps_the_run_live(repo, sessions, fired):
    sessions.mkdir(parents=True)
    _row(sessions, "s1", os.getpid())
    assert _live(repo, fired) == "r1"
    assert run_token.is_live(repo, "r1")


def test_absent_registry_dir_keeps_the_run_live(repo, sessions, fired):
    assert not sessions.exists()
    assert _live(repo, fired) == "r1"
    assert run_token.is_live(repo, "r1")


@pytest.mark.parametrize(
    ("submission", "joined_launch", "owner_state"),
    [(False, False, "live"), (True, False, "live"), (True, True, "live"),
     (True, False, "ended"), (True, True, "ended"), (True, False, "dead"),
     (True, False, "stale-end"), (True, True, "unreadable")],
)
def test_codex_owner_uses_its_own_registry(repo, sessions, monkeypatch, submission, joined_launch, owner_state):
    sessions.mkdir(parents=True)
    _row(sessions, "other", os.getpid())
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(repo / "settings"))
    folder = external_registry.registry_dir(provider="codex")
    folder.mkdir(parents=True)
    token = run_token.mint(repo, "r1", SCRIPT, session_id=CODEX_OWNER, sizing_rel=SIZING)
    record = next(run_token.live_records(repo))
    row = {
        "schema_version": 1, "provider": "codex", "session_id": CODEX_OWNER,
        "pid": os.getpid(), "start_epoch": psutil.Process().create_time(), "cwd": str(repo),
    }
    if owner_state == "ended":
        row["ended_at"] = record["minted_at"] + 1
    elif owner_state == "stale-end":
        row["ended_at"] = record["minted_at"] - 1
    elif owner_state == "dead":
        row["start_epoch"] -= 60  # A surviving PID with a different birth is a reused PID.
    (folder / f"{CODEX_OWNER}.json").write_text(
        "{" if owner_state == "unreadable" else json.dumps(row), encoding="utf-8"
    )
    if submission:
        warp_live.record_submission(repo, "r1", session_id=CODEX_OWNER, transcript_path=None,
                                    script_path=SCRIPT, sizing_rel=SIZING)
    if joined_launch:
        Path(launch_records.record_path(str(warp_live.managed_tempdir()), CODEX_OWNER, "w1")).write_text(
            json.dumps({"scriptPath": SCRIPT, "fired_at": record["minted_at"] + 1}), encoding="utf-8"
        )
    monkeypatch.setattr(warp_live.time, "time", lambda: record["minted_at"] + warp_live.OWNER_ROW_GRACE_SECONDS + 1)

    ended = owner_state in ("ended", "dead")
    assert warp_live._record_live(repo, record, None, None, warp_live._launch_dirs(None), records_only=True) is (
        joined_launch and not ended
    )
    assert run_token.admits(repo, "r1", token, SCRIPT)
    if not ended:
        expected_run = "r1" if joined_launch else None
        assert warp_live.live_run_for_sizing(repo, SIZING) == expected_run
    assert warp_live.run_ended_on_evidence(repo, record) is ended
    assert run_token.admits(repo, "r1", token, SCRIPT) is (not ended)
