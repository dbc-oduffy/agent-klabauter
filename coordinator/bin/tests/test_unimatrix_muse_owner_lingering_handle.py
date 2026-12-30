"""muse._owner and live_sender treat a pid proven dead as gone even while its handle lingers."""
import importlib.util
import json
import os
import uuid
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]


@pytest.fixture
def muse(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(BIN))
    from _unimatrix.adapters import muse as module
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "native"))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "coord"))
    return module


def _leg(muse, monkeypatch, pid, start="start-1"):
    sid = str(uuid.uuid4())
    record = muse._native_record(sid)
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(json.dumps({
        "schema_version": 1, "session_id": sid, "target_eligibility": "message_capable",
        "process_generation_hint": f"pid={pid}"}))
    legs = muse._legs()
    legs.mkdir(parents=True, exist_ok=True)
    (legs / f"{sid}.json").write_text(json.dumps({
        "session_id": sid, "pid": pid, "proc_start": start, "native_record": str(record)}))
    monkeypatch.setattr(muse.proc, "proc_start", lambda p: start)
    return sid


def test_live_owner_still_resolves(muse, monkeypatch):
    sid = _leg(muse, monkeypatch, os.getpid())
    monkeypatch.setattr(muse.proc, "holder_proven_dead", lambda holder: False)
    assert muse._owner(sid)["pid"] == os.getpid()
    assert muse.live_sender({"MUSE_SESSION_ID": sid}) == sid


def test_exited_pid_with_lingering_handle_is_not_an_owner(muse, monkeypatch):
    sid = _leg(muse, monkeypatch, os.getpid())
    seen = []
    monkeypatch.setattr(muse.proc, "holder_proven_dead", lambda holder: seen.append(holder) or True)
    assert muse._owner(sid) is None
    assert muse.live_sender({"MUSE_SESSION_ID": sid}) is None
    assert seen and seen[0] == {"pid": os.getpid(), "procStart": "start-1"}


def test_muse_alive_still_answers_no_for_a_gone_leg(muse, monkeypatch):
    spec = importlib.util.spec_from_file_location("unimatrix_send_lingering", BIN / "unimatrix-send.py")
    send = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(send)
    sid = _leg(muse, monkeypatch, os.getpid())
    monkeypatch.setattr(muse.proc, "holder_proven_dead", lambda holder: True)
    monkeypatch.setattr(send, "_core_module", lambda name: muse)
    monkeypatch.setattr(send, "_host_session_id", lambda *a: (sid, None))
    assert send._muse_alive("any") == "no"
