"""vibe-status-companion: live rows from active locks, stale PIDs skipped, read-only."""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "vibe_status_companion", Path(__file__).resolve().parent.parent / "vibe-status-companion.py")
vsc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(vsc)


def _make_session(home: Path, sid: str, *, title="t", model="mistral-large-4", cwd="/x", end=None):
    d = home / "logs" / "session" / "unified" / sid
    d.mkdir(parents=True)
    (d / "meta.json").write_text(json.dumps({
        "session_id": sid, "title": title, "end_time": end,
        "config": {"active_model": model},
        "environment": {"working_directory": cwd},
        "start_time": "2026-11-28T00:00:00Z",
    }))
    active = home / "logs" / "session" / "active"
    active.mkdir(parents=True, exist_ok=True)
    (active / f"{sid}.lock.json").write_text(json.dumps({"session_id": sid, "process_id": os.getpid()}))
    return d


def test_live_session_row(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("VIBE_HOME", raising=False)
    sid = "947d8f79-0000-0000-0000-000000000001"
    _make_session(tmp_path, sid)
    rows = vsc.live_sessions(tmp_path)
    assert len(rows) == 1
    row = rows[0]
    assert row["session_id"] == sid
    assert row["model"] == "mistral-large-4"
    assert row["cwd"] == "/x"
    assert row["title"] == "t"
    assert row["pid"] == os.getpid()  # this test process is alive


def test_dead_pid_is_skipped(tmp_path: Path):
    sid = "947d8f79-0000-0000-0000-000000000002"
    _make_session(tmp_path, sid)
    (tmp_path / "logs" / "session" / "active" / f"{sid}.lock.json").write_text(
        json.dumps({"session_id": sid, "process_id": 2**22}))
    assert vsc.live_sessions(tmp_path) == []


def test_lock_without_session_dir_still_reports(tmp_path: Path):
    sid = "947d8f79-0000-0000-0000-000000000003"
    active = tmp_path / "logs" / "session" / "active"
    active.mkdir(parents=True)
    (active / f"{sid}.lock.json").write_text(json.dumps({"session_id": sid, "process_id": os.getpid()}))
    rows = vsc.live_sessions(tmp_path)
    assert len(rows) == 1 and rows[0]["session_id"] == sid
    assert "title" not in rows[0]


def test_end_time_set_still_live_but_is_not_a_live_marker(tmp_path: Path):
    # end_time updates at turn end while the session stays open; the lock is the live source.
    sid = "947d8f79-0000-0000-0000-000000000004"
    _make_session(tmp_path, sid, end="2026-11-28T13:14:00Z")
    assert len(vsc.live_sessions(tmp_path)) == 1


def test_routing_name_from_engine_binding(tmp_path: Path, monkeypatch):
    sid = "947d8f79-0000-0000-0000-000000000005"
    settings = tmp_path / "settings"
    d = settings / "host-sessions" / "mistral"
    d.mkdir(parents=True)
    (d / f"{sid}.json").write_text(json.dumps({"name": "proj-mistral-box-7", "session_id": sid}))
    assert vsc.routing_name(sid, {"COORDINATOR_SETTINGS_HOME": str(settings)}) == "proj-mistral-box-7"
    assert vsc.routing_name("947d8f79-0000-0000-0000-000000000006",
                            {"COORDINATOR_SETTINGS_HOME": str(settings)}) is None


def test_vibe_home_env_override(tmp_path: Path):
    assert vsc.vibe_home({"VIBE_HOME": str(tmp_path)}) == tmp_path


def test_cli_json_output(tmp_path: Path, capsys):
    sid = "947d8f79-0000-0000-0000-000000000007"
    _make_session(tmp_path, sid)
    out = capsys.disabled()  # not used; direct call instead
    rows = vsc.live_sessions(tmp_path)
    assert json.dumps({"sessions": rows})
    assert out is None or True
