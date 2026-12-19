"""grok.wake resumes an idle session headlessly behind an in-flight marker; a live session is never woken."""
import importlib.util
import json
import os
import socket
import threading
import time
from pathlib import Path

BIN = Path(__file__).resolve().parents[1]
SID = "5d1f0c52-7a3e-4c0b-9a41-2b6e8f3d9c10"
WHICH = lambda name: name  # noqa: E731


def _grok():
    spec = importlib.util.spec_from_file_location("grok_wake_send", BIN / "unimatrix-send.py")
    send = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(send)
    return send._core_module("adapters.grok")


def _registry(home, pid=999999, cwd="/work/repo"):
    (home / "active_sessions.json").write_text(json.dumps([{"session_id": SID, "cwd": cwd, "pid": pid}]))


def _wake(grok, home, launches, pid=4242, **kw):
    return grok.wake(home, SID, which=WHICH, launcher=lambda argv, log: launches.append((argv, log)) or pid,
                     alive=kw.pop("alive", lambda p: False), **kw)


def test_wake_spawns_one_headless_resume_with_the_fixed_prompt(tmp_path):
    grok = _grok()
    _registry(tmp_path)
    launches = []
    got = _wake(grok, tmp_path, launches)
    assert got == {"woke": True, "pid": 4242} and len(launches) == 1
    argv, log = launches[0]
    assert argv[argv.index("-r") + 1] == SID and argv[argv.index("-p") + 1] == grok.WAKE_PROMPT
    assert argv[argv.index("--cwd") + 1] == "/work/repo"
    assert log.name == f"{SID}.wake.log"
    marker = grok.inbox_root(tmp_path, SID).with_name(f"{SID}.wake.json")
    assert json.loads(marker.read_text())["pid"] == 4242


def test_an_inflight_marker_is_not_doubled_and_a_stale_one_is_reclaimed(tmp_path):
    grok = _grok()
    _registry(tmp_path)
    marker = grok.inbox_root(tmp_path, SID).with_name(f"{SID}.wake.json")
    marker.parent.mkdir(parents=True)
    marker.write_text(json.dumps({"pid": os.getpid(), "ts": time.time()}))
    launches = []
    got = _wake(grok, tmp_path, launches, alive=lambda p: p == os.getpid())
    assert got["woke"] is False and "in flight" in got["reason"] and not launches
    marker.write_text(json.dumps({"pid": 1, "ts": time.time() - grok.WAKE_INFLIGHT_SECS - 5}))
    assert _wake(grok, tmp_path, launches, pid=77) == {"woke": True, "pid": 77}


def test_a_live_process_or_listener_is_never_woken(tmp_path):
    grok = _grok()
    _registry(tmp_path, pid=os.getpid())
    launches = []
    got = _wake(grok, tmp_path, launches, alive=lambda p: True)
    assert got["woke"] is False and got["live"] is True and not launches
    _registry(tmp_path)
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    root = grok.inbox_root(tmp_path, SID)
    root.mkdir(parents=True)
    (root / "listener.json").write_text(json.dumps({"port": srv.getsockname()[1], "token": "t"}))
    try:
        got = _wake(grok, tmp_path, launches)
    finally:
        srv.close()
    assert got["woke"] is False and got["live"] is True and not launches


def test_missing_binary_and_refused_admission_report_a_reason_and_spawn_nothing(tmp_path, monkeypatch):
    grok = _grok()
    _registry(tmp_path)
    launches = []
    got = grok.wake(tmp_path, SID, which=lambda n: None, launcher=lambda a, l: launches.append(a) or 1,
                    alive=lambda p: False)
    assert got["woke"] is False and "not found" in got["reason"] and not launches

    def refuse(argv, log):
        raise OSError("not admitted: load")
    got = grok.wake(tmp_path, SID, which=WHICH, launcher=refuse, alive=lambda p: False)
    assert got["woke"] is False and "not admitted" in got["reason"]
    assert not grok.inbox_root(tmp_path, SID).with_name(f"{SID}.wake.json").exists()


def test_no_recorded_cwd_spawns_nothing(tmp_path):
    grok = _grok()
    launches = []
    got = _wake(grok, tmp_path, launches)
    assert got["woke"] is False and "working directory" in got["reason"] and not launches


def test_queued_receipt_carries_idle_and_woke_for_a_no_listener_send(tmp_path, monkeypatch):
    grok = _grok()
    _registry(tmp_path)
    launches = []
    monkeypatch.setattr(grok, "wake", lambda home, sid: {"woke": True, "pid": 9})
    got = grok.post_agent_mail(tmp_path, SID, "hello")
    assert got["queued"] is True and got["idle"] is True and got["woke"] == {"woke": True, "pid": 9}
    assert Path(got["custody"]).is_file() and not launches


def test_queued_receipt_for_a_live_session_is_not_marked_idle(tmp_path, monkeypatch):
    grok = _grok()
    monkeypatch.setattr(grok, "wake", lambda home, sid: {"woke": False, "reason": "session live", "live": True})
    got = grok.post_agent_mail(tmp_path, SID, "hello")
    assert got["queued"] is True and "idle" not in got and got["woke"]["woke"] is False
    assert "live" not in got["woke"]


def test_a_missing_binary_still_returns_the_queued_receipt(tmp_path, monkeypatch):
    grok = _grok()
    _registry(tmp_path)
    monkeypatch.setattr(grok, "grok_binary", lambda home=None: str(tmp_path / "no-such-grok"))
    got = grok.post_agent_mail(tmp_path, SID, "hello")
    assert got["queued"] is True and got["idle"] is True and got["woke"]["woke"] is False and got["woke"]["reason"]
