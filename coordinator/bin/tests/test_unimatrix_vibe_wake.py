"""vibe.wake claims its marker by exclusive create before launching and never double-launches."""
import importlib.util
import json
import os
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
