"""The near mux client: a frame its local session cannot receive drops the far mirror, so the next send fails."""
import importlib.util
import io
import json
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

BIN = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("inbox_fail_loud_t", BIN / "unimatrix-inbox.py")
inbox = importlib.util.module_from_spec(spec)
spec.loader.exec_module(inbox)
inbox.log = io.StringIO()


class Pipe:
    def __init__(self):
        self.data = b""

    def write(self, b):
        self.data += b

    def flush(self):
        pass


def frames(pipe):
    return [json.loads(x) for x in pipe.data.splitlines() if x]


def test_failed_local_delivery_sends_a_drop_frame_and_parks_the_name(monkeypatch):
    pipe = Pipe()
    feed = inbox.MuxFeed(pipe, "unused", clock=lambda: 100.0)
    feed.sent["dc"] = (1, "ep")
    monkeypatch.setattr(inbox, "write_local", lambda *a: (_ for _ in ()).throw(OSError("session gone")))
    monkeypatch.setattr(inbox, "localize", lambda frame, line, box=None: line)
    inbox.deliver_frame({"type": "msg"}, b"{}\n", b"", "ep", "gipsy", on_fail=lambda e: feed.fail("dc"))
    assert frames(pipe) == [{"op": "drop", "name": "dc"}]
    assert "dc" not in feed.sent and feed.parked["dc"] > 100.0


def test_heartbeat_writes_the_ping_line_the_far_relay_leases_on():
    pipe = Pipe()
    assert inbox.MuxFeed(pipe, "unused").heartbeat() is True
    assert pipe.data == inbox.PING_LINE


def test_a_session_that_exits_is_dropped_on_the_next_poll_before_any_send(tmp_path, monkeypatch):
    """Window bound: MUX_POLL_SECONDS. The far socket is unlinked on the poll after the process dies."""
    pipe = Pipe()
    names = tmp_path / "names.json"
    names.write_text(json.dumps({"dc": {"pid": 7, "endpoint": "ep"}}))
    live = {7: True}
    monkeypatch.setattr(inbox, "mux_add_frame", lambda n, pid, ep: {"op": "add", "name": n, "entry": {"procStart": "t1"}, "key": "k"})
    feed = inbox.MuxFeed(pipe, str(names), clock=lambda: 100.0, alive=lambda pid, ps: live[pid] and ps == "t1")
    assert feed.reconcile() and [f["op"] for f in frames(pipe)] == ["add"]
    assert feed.reconcile() and [f["op"] for f in frames(pipe)] == ["add"]  # still alive: no drop
    live[7] = False
    assert feed.reconcile()
    assert [f["op"] for f in frames(pipe)] == ["add", "drop"] and "dc" not in feed.sent
    assert feed.reconcile() and [f["op"] for f in frames(pipe)] == ["add", "drop"]  # parked: not re-added


@pytest.mark.parametrize("recorded, kept", [
    ("Wed Dec 23 02:30:00 2026", True),   # UTC rendering of the start
    ("Tue Dec 22 21:30:00 2026", True),   # local rendering (UTC-5)
    ("Wed Dec 23 03:30:00 2026", False),  # neither: a recycled pid
])
def test_mux_keeps_a_mac_session_stamped_in_either_rendering(tmp_path, monkeypatch, recorded, kept):
    roster = inbox._roster()
    core = roster._liveness()
    monkeypatch.setattr(core, "sys", SimpleNamespace(**{**vars(sys), "platform": "darwin"}))
    monkeypatch.setattr(core, "time", SimpleNamespace(**{**vars(time), "localtime": lambda e: time.gmtime(e - 18000)}))
    monkeypatch.setattr(roster, "pid_alive", lambda pid: True)
    monkeypatch.setattr(roster, "proc_start", lambda pid, platform=None: "Tue Dec 22 21:30:00 2026")
    names = tmp_path / "names.json"
    names.write_text(json.dumps({"dc": {"pid": 7, "endpoint": "ep"}}))
    monkeypatch.setattr(inbox, "mux_add_frame",
                        lambda n, pid, ep: {"op": "add", "name": n, "entry": {"procStart": recorded}, "key": "k"})
    pipe = Pipe()
    feed = inbox.MuxFeed(pipe, str(names))
    assert feed.reconcile() and feed.reconcile()
    assert [f["op"] for f in frames(pipe)] == (["add"] if kept else ["add", "drop"])


def _muse_sessions(tmp_path, monkeypatch, names=("muse-a", "muse-b", "muse-c"), pid=1119390):
    """Several Muses under one router pid: `<pid>.<tag>.json` rows and one endpoint-named key each, no `<pid>.json`."""
    monkeypatch.setattr(inbox, "SESSIONS", str(tmp_path))
    eps = {}
    for i, n in enumerate(names):
        ep = f"/tmp/cc-socks/{pid}-{i}.sock"
        eps[n] = ep
        (tmp_path / f"{pid}.{i:016x}.json").write_text(json.dumps({"pid": pid, "name": n, "messagingSocketPath": ep}))
        (tmp_path / inbox._roster().key_name(pid, ep)).write_text(json.dumps({"peerToken": f"t{i}"}))
    return eps


def test_a_shared_pid_muse_session_yields_an_add_frame_with_its_own_key(tmp_path, monkeypatch):
    eps = _muse_sessions(tmp_path, monkeypatch)
    inbox.log = io.StringIO()
    frame = inbox.mux_add_frame("muse-b", 1119390, eps["muse-b"])
    assert frame["op"] == "add" and frame["entry"]["name"] == "muse-b"
    assert json.loads(frame["key"]) == {"peerToken": "t1"}
    assert inbox.log.getvalue() == ""


def test_a_missing_key_logs_the_failing_step_and_skips(tmp_path, monkeypatch):
    eps = _muse_sessions(tmp_path, monkeypatch, names=("muse-a", "muse-b"))
    for key in tmp_path.glob("*.key"):
        key.unlink()
    inbox.log = io.StringIO()
    assert inbox.mux_add_frame("muse-a", 1119390, eps["muse-a"]) is None
    assert "unreadable at key" in inbox.log.getvalue() and "skipped" in inbox.log.getvalue()


def test_a_sibling_sole_key_is_never_substituted_for_a_missing_own_key(tmp_path, monkeypatch):
    eps = _muse_sessions(tmp_path, monkeypatch, names=("muse-a", "muse-b"))
    (tmp_path / inbox._roster().key_name(1119390, eps["muse-a"])).unlink()
    inbox.log = io.StringIO()
    assert inbox.mux_add_frame("muse-a", 1119390, eps["muse-a"]) is None
    assert "unreadable at key" in inbox.log.getvalue()


def test_an_endpoint_no_entry_carries_logs_the_entry_step(tmp_path, monkeypatch):
    _muse_sessions(tmp_path, monkeypatch)
    inbox.log = io.StringIO()
    assert inbox.mux_add_frame("muse-a", 1119390, "/tmp/cc-socks/other.sock") is None
    assert "unreadable at entry" in inbox.log.getvalue()


@pytest.mark.parametrize("has_stdout", [True, False])
def test_windows_reexec_hands_the_child_both_streams_and_exits_with_its_code(monkeypatch, tmp_path, has_stdout):
    script = tmp_path / "mux.py"
    script.write_text("", encoding="utf-8")
    stdout = SimpleNamespace(fileno=lambda: 11) if has_stdout else None
    stderr = SimpleNamespace(fileno=lambda: 12)
    monkeypatch.setattr(inbox, "sys", SimpleNamespace(executable="py", argv=["x"], stdout=stdout, stderr=stderr))
    monkeypatch.setattr(inbox, "IS_WIN", True)
    monkeypatch.setattr(inbox, "_python", lambda: "py")
    seen, exits = [], []
    monkeypatch.setattr(inbox.subprocess, "call", lambda argv, **kw: seen.append((argv, kw)) or 7)
    monkeypatch.setattr(inbox.os, "_exit", exits.append)
    monkeypatch.setattr(inbox.os, "execv", lambda *a: None)
    inbox.reexec_on_script_change(str(script), baseline=0, argv=["mux"])
    assert exits == [7]
    [(argv, kw)] = seen
    assert argv == ["py", str(script), "mux"]
    assert kw["stdout"] == (11 if has_stdout else subprocess.DEVNULL)
    assert kw["stderr"] == 12


def test_mux_poll_interval_bounds_the_residual_window():
    assert inbox.MUX_POLL_SECONDS <= 2


def test_a_poll_over_many_names_loads_the_roster_once_until_the_file_changes(tmp_path, monkeypatch):
    import shutil

    for name in ("unimatrix-inbox.py", "unimatrix-roster.py"):
        shutil.copy(BIN / name, tmp_path / name)
    monkeypatch.setattr(inbox, "__file__", str(tmp_path / "unimatrix-inbox.py"))
    monkeypatch.setattr(inbox, "_ROSTER", [])
    first = inbox._roster()
    assert all(inbox._roster() is first for _ in range(5))
    with open(tmp_path / "unimatrix-roster.py", "a", encoding="utf-8") as fh:
        fh.write("\n")
    assert inbox._roster() is not first
