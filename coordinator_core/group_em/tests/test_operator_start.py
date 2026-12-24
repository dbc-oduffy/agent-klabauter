"""A session an operator started from an app's window, on any engine, can hold the Group EM."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import psutil
import pytest

from coordinator_core.group_em import gem_home, human_entry, nomination, operator_start

SID = "11111111-2222-4333-8444-555555555555"
OTHER = "99999999-2222-4333-8444-555555555555"
ENGINES = ["codex", "agy", "grok", "mistral", "muse"]
_SESSION_IS_REAL = nomination._session_is_real


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setenv("GROK_HOME", str(tmp_path / "grok"))
    root = tmp_path / "home"
    root.mkdir()
    monkeypatch.setattr(gem_home, "resolve_home", lambda: root)
    monkeypatch.setattr(nomination, "_session_is_real", _SESSION_IS_REAL)
    return root


def _write(home: Path, **over) -> Path:
    me = psutil.Process()
    record = {
        "schema_version": 1, "host": "cockpit", "session_id": SID, "provider": "codex",
        "cwd": str(home), "started_at": "2026-12-23T10:00:00.000Z",
        "pid": me.pid, "start_epoch": me.create_time(), "ended_at": None, **over,
    }
    path = operator_start.record_path(SID)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record), encoding="utf-8")
    return path


def _claim(home: Path, tmp_path: Path) -> dict:
    return nomination.claim(str(home), SID, directory=tmp_path / "records", entry_kind="home-start")


@pytest.mark.parametrize("provider", ENGINES)
def test_every_engine_claims_verifies_and_reads_live(home, tmp_path, provider) -> None:
    _write(home, provider=provider)
    assert _claim(home, tmp_path)["claimed"] is True
    identity = nomination.identify(str(home), tmp_path / "records")
    assert (identity["state"], identity["holder"]["session_id"]) == ("live", SID)
    record = nomination.read_authoritative(str(home), tmp_path / "records")
    assert nomination.entry_status(record, directory=tmp_path / "records")["harness"] == provider


def test_a_headless_codex_rollout_for_the_same_session_does_not_refute_the_operator(home, tmp_path) -> None:
    day = tmp_path / "codex" / "sessions" / "2026" / "12" / "23"
    day.mkdir(parents=True)
    meta = {"id": SID, "session_id": SID, "timestamp": "2026-12-23T09:59:59Z", "cwd": str(home),
            "source": "exec", "thread_source": "user"}
    (day / f"rollout-2026-12-23T09-59-59-{SID}.jsonl").write_text(
        json.dumps({"type": "session_meta", "payload": meta}) + "\n", encoding="utf-8"
    )
    assert human_entry.home_start_refusal(SID) == "not-interactive"
    _write(home)
    assert human_entry.home_start_refusal(SID) is None


def test_a_start_outside_the_home_is_refused(home, tmp_path) -> None:
    _write(home, cwd=str(tmp_path / "elsewhere"))
    with pytest.raises(nomination.NotHumanEnteredError, match="cwd-outside-home"):
        _claim(home, tmp_path)


@pytest.mark.parametrize(
    "over",
    [{"schema_version": 2}, {"host": "someone"}, {"provider": "other"}, {"provider": "claude"},
     {"session_id": OTHER}, {"cwd": ""}],
    ids=["schema", "host", "provider", "claude", "session", "cwd"],
)
def test_a_malformed_record_is_no_evidence(home, tmp_path, over) -> None:
    _write(home, **over)
    assert operator_start.read(SID) is None
    with pytest.raises(nomination.NotHumanEnteredError):
        _claim(home, tmp_path)


def test_a_record_never_outranks_a_claude_transcript(home, tmp_path) -> None:
    project = tmp_path / "claude" / "projects" / "p"
    project.mkdir(parents=True)
    line = {"type": "user", "uuid": "u", "timestamp": "2026-12-23T09:59:59Z", "sessionId": SID,
            "cwd": str(home), "entrypoint": "sdk-cli"}
    (project / f"{SID}.jsonl").write_text(json.dumps(line) + "\n", encoding="utf-8")
    _write(home)
    with pytest.raises(nomination.NotHumanEnteredError, match="not-interactive"):
        _claim(home, tmp_path)


def _dead_pid() -> int:
    child = subprocess.Popen([sys.executable, "-c", ""])
    child.wait()
    return child.pid


@pytest.mark.parametrize(
    "over",
    [lambda: {"ended_at": "2026-12-23T11:00:00Z"}, lambda: {"pid": _dead_pid()},
     lambda: {"start_epoch": 1.0}, lambda: {"pid": None}, lambda: {"start_epoch": None}],
    ids=["ended", "dead-pid", "reused-pid", "no-pid", "no-epoch"],
)
def test_a_session_that_is_over_cannot_lend_its_start_to_a_new_claim(home, tmp_path, over) -> None:
    _write(home, **over())
    with pytest.raises(nomination.NotHumanEnteredError, match="session-ended"):
        _claim(home, tmp_path)
    assert nomination.read_authoritative(str(home), tmp_path / "records") is None


def test_a_session_id_cannot_reach_outside_the_record_folder(home) -> None:
    path = _write(home)
    path.rename(path.parent.parent / "stray.json")
    assert operator_start.read("../stray") is None


@pytest.mark.parametrize(
    "over",
    [{"ended_at": "2026-12-23T11:00:00Z"}, {"start_epoch": 1.0}, {"pid": None}, {"start_epoch": None}],
    ids=["ended", "recycled-pid", "no-pid", "no-epoch"],
)
def test_a_holder_whose_session_is_over_reads_ended(home, tmp_path, over) -> None:
    _write(home)
    _claim(home, tmp_path)
    _write(home, **over)
    assert nomination.identify(str(home), tmp_path / "records")["state"] == "ended"
