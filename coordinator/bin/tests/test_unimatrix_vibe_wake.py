"""vibe.wake claims its marker by exclusive create before launching and never double-launches; a live root is never woken."""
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


def test_deliver_root_to_a_live_session_spools_and_spawns_nothing(tmp_path, monkeypatch):
    vibe = _vibe()
    launches = _live_session(vibe, tmp_path, monkeypatch)
    out = asyncio.run(vibe.deliver_root({"target": SID, "source_name": "peer"}, "idle-note"))
    assert out["queued"] is True and launches == []
    assert vibe.message_status(out["msg_id"])["state"] == "queued"


def test_wake_on_a_live_session_spawns_nothing_and_leaves_the_spool_for_the_drain(tmp_path, monkeypatch):
    vibe = _vibe()
    launches = _live_session(vibe, tmp_path, monkeypatch)
    vibe.spool_append(SID, "pending", settings_home=tmp_path / "settings")
    got = vibe.wake(SID, settings_home=tmp_path / "settings", which=WHICH, launcher=lambda argv, log: launches.append(argv) or 1)
    assert got["woke"] is False and "live" in got["reason"] and launches == []
    assert [m["text"] for m in vibe.drain(SID, tmp_path / "settings")] == ["pending"]


def test_wake_on_a_session_with_no_live_root_still_resumes(tmp_path, monkeypatch):
    vibe = _vibe()
    _live_session(vibe, tmp_path, monkeypatch)
    other = "9a9a9a9a-2b11-4c1e-9a77-0d3f6a1b2c4d"
    vibe.spool_append(other, "pending", settings_home=tmp_path / "settings")
    launches = []
    got = vibe.wake(other, settings_home=tmp_path / "settings", which=WHICH, launcher=lambda argv, log: launches.append(argv) or 8)
    assert got == {"woke": True, "pid": 8} and launches[0][1:3] == ["--resume", other]


def test_adapter_deliver_to_a_live_session_receipts_queued_unread_without_a_spawn(tmp_path, monkeypatch):
    vibe = _vibe()
    launches = _live_session(vibe, tmp_path, monkeypatch)
    receipt = asyncio.run(vibe.VibeAdapter().deliver({"target": SID}, "adapter-note", from_="peer"))
    assert "queued, not seen" in receipt and "delivered" not in receipt
    assert launches == []
    assert [m["text"] for m in vibe.drain(SID)] == ["adapter-note"]


def test_adapter_deliver_to_a_session_without_a_live_lock_spools_without_waking(tmp_path, monkeypatch):
    vibe = _vibe()
    launches = _live_session(vibe, tmp_path, monkeypatch)
    other = "9a9a9a9a-2b11-4c1e-9a77-0d3f6a1b2c4d"
    receipt = asyncio.run(vibe.VibeAdapter().deliver({"target": other}, "dead-note"))
    assert "queued, not seen" in receipt and not launches
    assert [m["text"] for m in vibe.drain(other)] == ["dead-note"]


def test_repeated_deliveries_to_a_live_session_never_spawn_and_stay_drainable(tmp_path, monkeypatch):
    vibe = _vibe()
    launches = _live_session(vibe, tmp_path, monkeypatch)
    first = asyncio.run(vibe.deliver_root({"target": SID}, "one"))
    second = asyncio.run(vibe.deliver_root({"target": SID}, "two"))
    assert first["queued"] and second["queued"] and launches == []
    assert [m["text"] for m in vibe.drain(SID)] == ["one", "two"]
    assert vibe.message_status(second["msg_id"])["state"] == "drained"


def test_launch_starts_its_own_session_and_signals_nothing(tmp_path, monkeypatch):
    import subprocess
    vibe = _vibe()
    seen = {}

    class Child:
        pid = 31

    def fake_popen(argv, **kw):
        seen.update(kw)
        return Child()

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    monkeypatch.setattr(os, "killpg", lambda *a: (_ for _ in ()).throw(AssertionError("signalled a group")))
    assert vibe._launch(["vibe"], tmp_path / "w.log") == 31
    assert seen["start_new_session"] is True
    assert seen["stdin"] == subprocess.DEVNULL


def _hook():
    spec = importlib.util.spec_from_file_location("vibe_preagent_drain", BIN / "unimatrix-vibe-hook-preagent-drain.py")
    hook = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook)
    return hook


def _run_hook(hook, monkeypatch):
    import io
    import sys
    monkeypatch.setattr(sys, "stdin", type("S", (), {"buffer": io.BytesIO(json.dumps({"session_id": SID}).encode())})())
    return hook.main()


def test_the_drain_hook_writes_the_seen_row_only_after_the_payload_is_printed(tmp_path, monkeypatch, capsys):
    from _unimatrix import message_status, observed_state
    vibe = _vibe()
    hook = _hook()
    settings = tmp_path / "settings"
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings))
    mid = vibe.spool_append(SID, "hello", settings_home=settings)["msg_id"]
    assert observed_state.seen_rows(mid, settings) == []
    printed_when_written = []
    real = observed_state.write_seen

    def spy(msg_id, family, session, settings_home=None):
        printed_when_written.append((msg_id, family, session, capsys.readouterr().out))
        return real(msg_id, family, session, settings_home)

    monkeypatch.setattr(observed_state, "write_seen", spy)
    assert _run_hook(hook, monkeypatch) == 0
    assert len(printed_when_written) == 1
    got_id, family, session, out = printed_when_written[0]
    assert (got_id, family, session) == (mid, "vibe", SID)
    assert "hello" in out
    assert [r["family"] for r in observed_state.seen_rows(mid, settings)] == ["vibe"]
    assert message_status.lookup(mid, settings)["state"] == "seen"


def test_a_drained_journal_row_with_no_seen_row_reads_queued_and_an_undrained_spool_has_no_seen_row(tmp_path, monkeypatch):
    from _unimatrix import message_status, observed_state
    vibe = _vibe()
    settings = tmp_path / "settings"
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings))
    spooled = vibe.spool_append(SID, "still-spooled", settings_home=settings)["msg_id"]
    assert observed_state.seen_rows(spooled, settings) == []
    assert message_status.lookup(spooled, settings)["state"] == "queued"
    assert [m["id"] for m in vibe.drain(SID, settings)] == [spooled]
    assert vibe.message_status(spooled, settings)["state"] == "drained"
    assert observed_state.seen_rows(spooled, settings) == []
    assert message_status.lookup(spooled, settings)["state"] == "queued"
