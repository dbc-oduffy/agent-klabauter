"""vibe.wake claims its marker by exclusive create before launching and never double-launches."""
import asyncio
import importlib.util
import json
import os
import shutil
import time
from pathlib import Path

BIN = Path(__file__).resolve().parents[1]
SID = "3ccd2f5f-2b11-4c1e-9a77-0d3f6a1b2c4d"
WHICH = lambda name: "/bin/vibe"  # noqa: E731


def _vibe():
    spec = importlib.util.spec_from_file_location("vibe_wake_send", BIN / "unimatrix-send.py")
    send = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(send)
    return send._core_module("adapters.vibe")


def _spool(vibe, tmp_path, size=1):
    spool = vibe.spool_path(SID, tmp_path)
    spool.parent.mkdir(parents=True, exist_ok=True)
    spool.write_text("x" * size)
    return spool


def test_wake_launches_once_and_records_the_child_pid(tmp_path, monkeypatch):
    vibe = _vibe()
    spool = _spool(vibe, tmp_path)
    launches = []
    got = vibe.wake(SID, settings_home=tmp_path, which=WHICH, launcher=lambda argv, log: launches.append(argv) or 4242)
    assert got == {"woke": True, "pid": 4242} and len(launches) == 1
    assert json.loads(spool.with_name(f"{SID}.wake.json").read_text())["pid"] == 4242
    monkeypatch.setattr(vibe._proc, "pid_alive", lambda pid: True)
    again = vibe.wake(SID, settings_home=tmp_path, which=WHICH, launcher=lambda argv, log: launches.append(argv) or 1)
    assert again["woke"] is False and "in flight" in again["reason"] and len(launches) == 1


def test_a_live_claim_blocks_a_second_waker_before_it_launches(tmp_path, monkeypatch):
    vibe = _vibe()
    spool = _spool(vibe, tmp_path)
    marker = spool.with_name(f"{SID}.wake.json")
    marker.write_text(json.dumps({"pid": os.getpid(), "ts": time.time()}))
    launches = []
    got = vibe.wake(SID, settings_home=tmp_path, which=WHICH, launcher=lambda argv, log: launches.append(argv) or 9)
    assert got["woke"] is False and "in flight" in got["reason"] and not launches


def test_a_stale_marker_is_reclaimed_and_launches(tmp_path, monkeypatch):
    vibe = _vibe()
    spool = _spool(vibe, tmp_path)
    marker = spool.with_name(f"{SID}.wake.json")
    marker.write_text(json.dumps({"pid": 1, "ts": time.time() - vibe.WAKE_INFLIGHT_SECS - 5}))
    got = vibe.wake(SID, settings_home=tmp_path, which=WHICH, launcher=lambda argv, log: 77)
    assert got == {"woke": True, "pid": 77}


def test_a_marker_write_failure_after_launch_still_reports_woke(tmp_path, monkeypatch):
    vibe = _vibe()
    _spool(vibe, tmp_path)
    real_write = Path.write_text

    def deny_marker(self, *a, **k):
        if self.name.endswith(".wake.json"):
            raise OSError("read-only")
        return real_write(self, *a, **k)

    monkeypatch.setattr(Path, "write_text", deny_marker)
    assert vibe.wake(SID, settings_home=tmp_path, which=WHICH, launcher=lambda argv, log: 7)["woke"] is True


def test_wake_refuses_an_empty_spool_without_launching(tmp_path):
    vibe = _vibe()
    _spool(vibe, tmp_path, size=0)
    launches = []
    got = vibe.wake(SID, settings_home=tmp_path, which=WHICH, launcher=lambda argv, log: launches.append(argv) or 1)
    assert got["reason"] == "nothing pending" and not launches


def test_a_failed_launch_reports_and_releases_the_claim(tmp_path):
    vibe = _vibe()
    spool = _spool(vibe, tmp_path)

    def boom(argv, log):
        raise OSError("no exec")

    got = vibe.wake(SID, settings_home=tmp_path, which=WHICH, launcher=boom)
    assert got["woke"] is False and "launch failed" in got["reason"]
    assert not spool.with_name(f"{SID}.wake.json").exists()
    assert vibe.wake(SID, settings_home=tmp_path, which=WHICH, launcher=lambda argv, log: 5)["woke"] is True


def _live_session(vibe, tmp_path, monkeypatch):
    """A Vibe interactive process holding SID's active lock; returns the launch log."""
    home = tmp_path / "vibe"
    active = home / "logs" / "session" / "active"
    active.mkdir(parents=True)
    (active / f"{SID}.lock.json").write_text(json.dumps({"session_id": SID, "process_id": os.getpid()}))
    monkeypatch.setenv("VIBE_HOME", str(home))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setattr(vibe._proc, "agy_presence_held", lambda *a, **k: True)
    monkeypatch.setattr(shutil, "which", WHICH)
    launches = []
    monkeypatch.setattr(vibe, "_launch", lambda argv, log: launches.append(argv) or 4321)
    return launches


def test_deliver_root_to_an_idle_live_session_spools_and_launches_the_wake(tmp_path, monkeypatch):
    vibe = _vibe()
    launches = _live_session(vibe, tmp_path, monkeypatch)
    out = asyncio.run(vibe.deliver_root({"target": SID, "source_name": "peer"}, "idle-note"))
    assert out["queued"] is True and len(launches) == 1
    assert launches[0][1:3] == ["--resume", SID]
    assert vibe.message_status(out["msg_id"])["state"] == "queued"


def test_adapter_deliver_to_a_live_session_wakes_and_receipts_queued_unread(tmp_path, monkeypatch):
    vibe = _vibe()
    launches = _live_session(vibe, tmp_path, monkeypatch)
    receipt = asyncio.run(vibe.VibeAdapter().deliver({"target": SID}, "adapter-note", from_="peer"))
    assert "queued, unread" in receipt and "delivered" not in receipt
    assert len(launches) == 1
    assert [m["text"] for m in vibe.drain(SID)] == ["adapter-note"]


def test_adapter_deliver_to_a_session_without_a_live_lock_spools_without_waking(tmp_path, monkeypatch):
    vibe = _vibe()
    launches = _live_session(vibe, tmp_path, monkeypatch)
    other = "9a9a9a9a-2b11-4c1e-9a77-0d3f6a1b2c4d"
    receipt = asyncio.run(vibe.VibeAdapter().deliver({"target": other}, "dead-note"))
    assert "queued, unread" in receipt and not launches
    assert [m["text"] for m in vibe.drain(other)] == ["dead-note"]


def test_a_busy_session_with_a_wake_in_flight_is_not_doubled_and_the_spool_stays_drainable(tmp_path, monkeypatch):
    vibe = _vibe()
    launches = _live_session(vibe, tmp_path, monkeypatch)
    first = asyncio.run(vibe.deliver_root({"target": SID}, "one"))
    monkeypatch.setattr(vibe._proc, "pid_alive", lambda pid: True)
    second = asyncio.run(vibe.deliver_root({"target": SID}, "two"))
    assert first["queued"] and second["queued"] and len(launches) == 1
    assert [m["text"] for m in vibe.drain(SID)] == ["one", "two"]
    assert vibe.message_status(second["msg_id"])["state"] == "drained"


def test_a_raising_wake_still_receipts_the_already_spooled_message(tmp_path, monkeypatch):
    vibe = _vibe()
    _live_session(vibe, tmp_path, monkeypatch)
    monkeypatch.setattr(vibe, "wake", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    receipt = asyncio.run(vibe.VibeAdapter().deliver({"target": SID}, "raise-note", from_="peer"))
    assert "queued, unread" in receipt
    out = asyncio.run(vibe.deliver_root({"target": SID, "source_name": "peer"}, "raise-root"))
    assert out["queued"] is True
    assert [m["text"] for m in vibe.drain(SID)] == ["raise-note", "raise-root"]
