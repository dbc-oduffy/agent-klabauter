"""Exact-root enrollment, queue custody and consumption through Muse's real hook contract."""
import asyncio
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    from _unimatrix.adapters import muse
    sid = str(uuid.uuid4())
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "native"))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "coord"))
    monkeypatch.setenv("MUSE_SESSION_ID", sid)
    monkeypatch.setenv("MUSE_THREAD_ID", sid)
    path = muse._native_record(sid)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"schema_version": 1, "session_id": sid, "target_eligibility": "message_capable",
                                "process_generation_hint": f"pid={os.getpid()}"}))
    native = [{"sessionId": sid, "openedBy": "tui"}]
    calls = []
    def listing(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, json.dumps({"sessions": native}))
    monkeypatch.setattr(muse.shutil, "which", lambda name: sys.executable)
    monkeypatch.setattr(muse.subprocess, "run", listing)
    return muse, sid, path, native, calls


def hook(root, event, emit=None):
    muse, sid, *_ = root
    out = []
    muse.handle_hook({"hook_event_name": event, "session_id": sid}, emit or out.append)
    return out


def send(root, text="nonce"):
    muse, sid, *_ = root
    return asyncio.run(muse.deliver({"target": sid, "source_name": "codex.box"}, text))


def test_root_lease_routes_once_and_neighbors_remain_isolated(root, monkeypatch):
    muse, sid, path, native, calls = root
    assert "not enrolled" in send(root)
    assert not hook(root, "SessionStart")
    assert muse.discover_peers() == [{"name": "muse-" + sid, "vendor": "muse", "target": sid}]
    assert muse.live_sender() == sid
    first, second = send(root), send(root, "second")
    assert first["queued"] and second["queued"] and first["msg_id"] != second["msg_id"]
    monkeypatch.setenv("MUSE_THREAD_ID", str(uuid.uuid4()))
    assert muse.live_sender() is None and not hook(root, "UserPromptSubmit")
    monkeypatch.setenv("MUSE_THREAD_ID", sid)
    assert hook(root, "UserPromptSubmit") == [{"hookSpecificOutput": {
        "hookEventName": "UserPromptSubmit", "additionalContext": "[unimatrix from codex.box] nonce\n\n"
                                                                "[unimatrix from codex.box] second"}}]
    assert not hook(root, "UserPromptSubmit")
    assert not hook(root, "SessionEnd")
    assert not muse.discover_peers() and "not enrolled" in send(root)
    assert len(calls) == 1


@pytest.mark.parametrize("invalid", ["side", "exec", "duplicate", "excluded", "unrelated", "foreign_id"])
def test_side_roots_and_unverified_owners_never_enroll(root, invalid, monkeypatch):
    muse, sid, path, native, calls = root
    row = json.loads(path.read_text())
    if invalid == "side":
        native[0]["sideOf"] = str(uuid.uuid4())
    elif invalid == "exec":
        native[0]["openedBy"] = "exec"
    elif invalid == "duplicate":
        native.append(dict(native[0]))
    elif invalid == "excluded":
        row["target_eligibility"] = "launch_excluded"
    elif invalid == "unrelated":
        monkeypatch.setattr(muse, "_ancestor", lambda pid: False)
    else:
        row["session_id"] = str(uuid.uuid4())
    path.write_text(json.dumps(row))
    hook(root, "SessionStart")
    assert not muse.discover_peers() and not muse.live_sender() and "not enrolled" in send(root)


def test_dead_or_recycled_owner_refused_and_queue_not_inherited(root, monkeypatch):
    muse, sid, *_ = root
    hook(root, "SessionStart")
    assert send(root)["queued"]
    monkeypatch.setattr(muse.proc, "proc_start", lambda pid: "recycled")
    assert not muse.discover_peers() and "not enrolled" in send(root) and not muse.live_sender()
    assert not hook(root, "UserPromptSubmit")
    assert list(muse._legs().glob("custody/*.retired"))


def test_full_queue_preserves_earlier_custody_and_ambiguous_hook_output_is_not_replayed(root, monkeypatch):
    muse, *_ = root
    hook(root, "SessionStart")
    assert send(root)["queued"]
    monkeypatch.setattr(muse, "SPOOL_MAX_BYTES", 4)
    assert "full" in send(root, "later")
    def broken(output):
        assert output["hookSpecificOutput"]["additionalContext"] == "[unimatrix from codex.box] nonce"
        raise BrokenPipeError()
    with pytest.raises(BrokenPipeError):
        hook(root, "UserPromptSubmit", broken)
    assert not hook(root, "UserPromptSubmit") and list(muse._legs().glob("custody/*.claimed"))


def test_session_end_preserves_pending_custody_and_releases_active_files(root):
    muse, sid, *_ = root
    hook(root, "SessionStart")
    receipt = send(root)
    hook(root, "SessionEnd")
    directory = muse._legs()
    assert not (directory / f"{sid}.json").exists() and not (directory / f"{sid}.queue").exists()
    assert json.loads(next((directory / "custody").glob("*.retired")).read_text())["id"] == receipt["msg_id"]
    assert not list(directory.glob("*.queue.lock"))


def test_failed_queue_replacement_keeps_earlier_receipt(root, monkeypatch):
    muse, *_ = root
    hook(root, "SessionStart")
    assert send(root, "first")["queued"]

    def fail_replace(source, destination):
        raise OSError("write failure")

    with monkeypatch.context() as patch:
        patch.setattr(muse.os, "replace", fail_replace)
        assert "receipt unavailable" in send(root, "second")
    output = hook(root, "UserPromptSubmit")
    assert output[0]["hookSpecificOutput"]["additionalContext"] == "[unimatrix from codex.box] first"
