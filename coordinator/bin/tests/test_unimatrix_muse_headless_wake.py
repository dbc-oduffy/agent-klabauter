"""A `muse exec` root never enrolls; a root refused native push takes sends by queue-then-hook-drain."""
import asyncio
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from _unimatrix.adapters import muse  # noqa: E402


@pytest.fixture
def muse_root(tmp_path, monkeypatch):
    sid = str(uuid.uuid4())
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "native"))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "coord"))
    monkeypatch.delenv("MUSE_SESSION_ID", raising=False)
    monkeypatch.delenv("MUSE_THREAD_ID", raising=False)
    record = muse._native_record(sid)
    record.parent.mkdir(parents=True)
    state = {"row": {"sessionId": sid, "openedBy": "tui"}, "native_status": "unavailable"}
    record.write_text(json.dumps({"schema_version": 1, "session_id": sid, "target_eligibility": "message_capable",
                                  "process_generation_hint": f"pid={os.getpid()}"}))

    def run(argv, **kwargs):
        if "session-message" in argv:
            out = {"status": state["native_status"], "error_code": "target_surface_excluded"}
        else:
            out = {"sessions": [state["row"]]}
        return subprocess.CompletedProcess(argv, 0, json.dumps(out))

    monkeypatch.setenv("MUSE_BIN", sys.executable)
    monkeypatch.setattr(muse.subprocess, "run", run)
    return sid, record, state


def _enroll(sid):
    return muse.enroll_launched(os.getpid(), parent_of=lambda pid: os.getpid())


def test_an_interactive_root_enrolls_and_lists_as_a_live_peer(muse_root):
    sid, _, _ = muse_root
    assert _enroll(sid) == sid
    assert [p["target"] for p in muse.discover_peers()] == [sid]


def test_an_exec_opened_root_is_never_enrolled(muse_root):
    sid, record, state = muse_root
    state["row"]["openedBy"] = "exec"
    record.write_text(json.dumps({**json.loads(record.read_text()), "target_eligibility": "launch_excluded"}))
    assert _enroll(sid) is None
    assert muse.discover_peers() == []


@pytest.mark.parametrize("change", ["side", "unknown", "duplicate", "exec_record", "exec_row"])
def test_side_unknown_and_mismatched_roots_are_still_refused(muse_root, change, monkeypatch):
    sid, record, state = muse_root
    row = json.loads(record.read_text())
    if change == "side":
        state["row"]["sideOf"] = str(uuid.uuid4())
    elif change == "unknown":
        state["row"]["openedBy"] = "daemon"
    elif change == "duplicate":
        monkeypatch.setattr(muse.subprocess, "run", lambda argv, **kw: subprocess.CompletedProcess(
            argv, 0, json.dumps({"sessions": [{"sessionId": sid, "openedBy": "tui"}] * 2})))
    elif change == "exec_record":
        row["target_eligibility"] = "launch_excluded"
    else:
        state["row"]["openedBy"] = "exec"
    record.write_text(json.dumps(row))
    assert _enroll(sid) is None
    assert muse.discover_peers() == []


def test_a_send_to_a_leg_with_native_push_refused_queues_until_the_next_turn(muse_root):
    sid, _, _ = muse_root
    assert _enroll(sid) == sid
    receipt = asyncio.run(muse.deliver({"target": sid, "source_name": "claude.box"}, "probe nonce"))
    assert receipt["delivery_state"] == "queued-until-next-turn" and receipt["queued"]
    assert "not-receiving" not in str(receipt)


def test_the_roots_post_tool_use_hook_drains_the_queued_send(muse_root, monkeypatch):
    sid, _, _ = muse_root
    monkeypatch.setenv("MUSE_SESSION_ID", sid)
    assert _enroll(sid) == sid
    asyncio.run(muse.deliver({"target": sid, "source_name": "claude.box"}, "probe nonce"))
    out = []
    monkeypatch.setattr(muse, "_ancestor", lambda pid, parent_of=None: True)
    muse.handle_hook({"hook_event_name": "PostToolUse", "session_id": sid}, out.append)
    assert "[unimatrix from claude.box] probe nonce" in out[0]["hookSpecificOutput"]["additionalContext"]
