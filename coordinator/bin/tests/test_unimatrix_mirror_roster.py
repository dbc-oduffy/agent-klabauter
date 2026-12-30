"""Behavior pins for the vendored unimatrix mirror-all, roster and reshape scripts."""
import hashlib
import importlib.util
import io
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from subprocess import CompletedProcess
    from types import ModuleType

pytestmark = [pytest.mark.complete, pytest.mark.usefixtures("ssh_reaches_no_box")]

BIN = Path(__file__).resolve().parents[1]
REPO = BIN.parents[1]
NAMES = ("mirror-all", "roster", "reshape")
FAR_SOCK = "/tmp/cc-socks/4242.sock"


def load(name) -> "ModuleType":
    path = BIN / f"unimatrix-{name}.py"
    spec = importlib.util.spec_from_file_location(f"unimatrix_{name.replace('-', '_')}", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class FakeProc:
    def __init__(self, pid, alive: bool = True) -> None:
        self.pid = pid
        self._alive = alive

    def poll(self):
        return None if self._alive else 0


@pytest.fixture
def sessions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    d = tmp_path / "sessions"
    d.mkdir()
    return d


FAKE_DNS = {"farbox": "10.9.0.5", "other": "10.9.0.6"}


@pytest.fixture(autouse=True)
def stub_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    def getaddrinfo(host, port, *args, **kwargs):
        if host not in FAKE_DNS:
            raise OSError("no such host")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (FAKE_DNS[host], 0))]

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)


@pytest.fixture(autouse=True)
def near_box_name(monkeypatch: pytest.MonkeyPatch) -> None:
    """This box sorts before every far box in these tests, so it owns the mirror unless a test says otherwise."""
    monkeypatch.setattr(socket, "gethostname", lambda: "aaa-near")


def test_endpoint_is_harness_shaped_on_every_platform() -> None:
    roster = load("roster")
    hexname = hashlib.md5(f"unimatrix-{FAR_SOCK}".encode()).hexdigest()
    assert roster.local_endpoint(FAR_SOCK, platform="win32") == "\\\\.\\pipe\\LOCAL\\cc-msg-" + hexname
    posix = roster.local_endpoint(FAR_SOCK, platform="linux")
    assert re.fullmatch(re.escape(roster.LOOPBACK_SOCKS) + r"/cc-msg-[0-9a-f]{32}\.sock", posix)
    assert roster.local_endpoint(FAR_SOCK, platform="darwin") == posix


def test_key_name_lowercases_only_on_windows() -> None:
    roster = load("roster")
    ep = "\\\\.\\pipe\\LOCAL\\cc-msg-ABCDEF"
    assert roster.key_name(9, ep, platform="win32") == f"9.{hashlib.sha256(ep.lower().encode()).hexdigest()}.key"
    assert roster.key_name(9, ep, platform="linux") == f"9.{hashlib.sha256(ep.encode()).hexdigest()}.key"


def test_proc_start_posix_branch_is_the_ps_lstart_string(monkeypatch: pytest.MonkeyPatch) -> None:
    roster = load("roster")
    seen = {}

    def fake_run(cmd, **kw) -> "CompletedProcess[str]":
        seen["cmd"] = cmd
        return subprocess.CompletedProcess(cmd, 0, stdout="Wed Nov  4 01:19:29 2026\n")

    def unreadable(pid, platform=None):
        raise OSError("spawn-free read failed")

    monkeypatch.setattr(roster._liveness(), "proc_start", unreadable)
    monkeypatch.setattr(roster.subprocess, "run", fake_run)
    # The fallback matches ps byte for byte: the padded one-digit day must survive.
    assert roster.proc_start(77, platform="darwin") == "Wed Nov  4 01:19:29 2026"
    assert seen["cmd"] == ["ps", "-o", "lstart=", "-p", "77"]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX proc_start")
def test_proc_start_of_a_live_pid_spawns_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    roster = load("roster")

    def no_spawn(*a, **kw):
        raise AssertionError("proc_start spawned a process")

    monkeypatch.setattr(roster.subprocess, "run", no_spawn)
    monkeypatch.setattr(roster.subprocess, "Popen", no_spawn)
    stamp = roster.proc_start(os.getpid())
    shape = r"\d+" if sys.platform == "linux" else r"[A-Z][a-z]{2} [A-Z][a-z]{2} [ \d]\d \d\d:\d\d:\d\d \d{4}"  # abs-path-ok: stamp regex, not a path
    assert re.fullmatch(shape, stamp)


def test_roster_has_no_private_filetime_reader() -> None:
    assert not hasattr(load("roster"), "_filetime")


@pytest.mark.skipif(sys.platform != "win32", reason="GetProcessTimes is Windows-only")
def test_proc_start_windows_is_the_raw_filetime_string() -> None:
    roster = load("roster")
    import os
    stamp = roster.proc_start(os.getpid(), platform="win32")
    assert isinstance(stamp, str) and stamp.isdigit()
    # FILETIME counts 100 ns ticks since 1601: any real process is past year 2000.
    assert int(stamp) > 125_000_000_000_000_000


def test_pid_domain_per_platform() -> None:
    roster = load("roster")
    assert roster.pid_domain("darwin") == "darwin"
    assert re.fullmatch(r"linux(:[^:]+:.+)?", roster.pid_domain("linux"))
    assert re.fullmatch(r"win32:.+", roster.pid_domain("win32"))


def test_bridge_cmd_is_relay_mode_with_remote_and_key() -> None:
    roster = load("roster")
    cmd = roster.bridge_cmd("ep", "b.log", "farbox", "k")
    assert cmd[2:5] == ["ep", "relay", "b.log"] and cmd[-4:] == ["--remote", "farbox", "--key", "k"]
    with_leg = roster.bridge_cmd("ep", "b.log", "farbox", "k", 18991, "inbox-ep")
    assert with_leg[5:7] == ["18991", "inbox-ep"]


def test_tree_kill_reaches_a_grandchild(tmp_path: Path) -> None:
    roster = load("roster")
    pidfile = tmp_path / "grandchild.pid"
    code = (
        "import subprocess, sys, time\n"
        "g = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"open({str(pidfile)!r}, 'w').write(str(g.pid))\n"
        "time.sleep(60)\n"
    )
    parent = roster.spawn([sys.executable, "-c", code])
    try:
        for _ in range(100):
            if pidfile.exists() and pidfile.read_text():
                break
            time.sleep(0.1)
        grandchild = int(pidfile.read_text())
        assert roster.pid_alive(grandchild)
        roster.tree_kill(parent.pid)
        for _ in range(50):
            if not roster.pid_alive(grandchild):
                break
            time.sleep(0.1)
        assert not roster.pid_alive(grandchild)
    finally:
        roster.tree_kill(parent.pid)
        parent.wait(timeout=10)


@pytest.mark.parametrize("n", [1, 5])
def test_without_psutil_one_taskkill_stops_only_the_named_pids(monkeypatch: pytest.MonkeyPatch, n) -> None:
    roster = load("roster")
    monkeypatch.setattr(roster, "_win_tree_kill", lambda pids: False)
    calls = []
    monkeypatch.setattr(roster.sys, "platform", "win32")
    monkeypatch.setattr(roster, "no_window", lambda: 0)
    monkeypatch.setattr(roster.subprocess, "run", lambda argv, **kw: calls.append(argv))
    roster.tree_kill_many(range(100, 100 + n))
    assert len(calls) == 1
    assert calls[0][:2] == ["taskkill", "/F"] and "/T" not in calls[0]
    assert calls[0].count("/PID") == n


class _Proc:
    def __init__(self, pid, parent, born, below=()):
        self.pid, self._parent, self._born, self._below = pid, parent, born, below

    def create_time(self) -> float:
        return self._born

    def ppid(self) -> int:
        return self._parent

    def children(self, recursive=False) -> list:
        return list(self._below)


def test_a_service_whose_dead_parents_number_was_given_out_again_is_not_in_the_tree() -> None:
    roster = load("roster")
    relay = _Proc(20, 10, 200.0)
    service = _Proc(30, 20, 150.0)
    server = _Proc(31, 30, 151.0)
    helper = _Proc(21, 20, 201.0)
    bridge = _Proc(10, 1, 100.0, (server, helper, service, relay))
    assert [p.pid for p in roster._own_tree(bridge)] == [10, 20, 21]


@pytest.mark.skipif(sys.platform == "win32", reason="process groups are POSIX-only")
def test_spawn_starts_children_in_their_own_process_group() -> None:
    import os
    roster = load("roster")
    p = roster.spawn([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        assert os.getpgid(p.pid) == p.pid != os.getpgrp()
    finally:
        roster.tree_kill(p.pid)
        p.wait(timeout=10)


def test_bridge_cmd_carries_the_tunnel_alias_only_when_set() -> None:
    roster = load("roster")
    cmd = roster.bridge_cmd("ep", "b.log", "farbox", "k", tunnel_remote="farbox-wg")
    assert cmd[-2:] == ["--tunnel-remote", "farbox-wg"] and cmd[-6:-2] == ["--remote", "farbox", "--key", "k"]
    assert "--tunnel-remote" not in roster.bridge_cmd("ep", "b.log", "farbox", "k")


def test_pick_remote_uses_the_lan_alias_when_it_answers() -> None:
    roster = load("roster")
    probed = []
    assert roster.pick_remote("lan", "wg", reachable=lambda a: probed.append(a) or True) == "lan"
    assert probed == ["lan"]


def test_pick_remote_falls_back_to_the_tunnel_only_when_the_lan_is_unreachable() -> None:
    roster = load("roster")
    assert roster.pick_remote("lan", "wg", reachable=lambda a: False) == "wg"


def test_pick_remote_without_a_tunnel_alias_never_probes_and_never_needs_the_tunnel() -> None:
    roster = load("roster")

    def boom(alias):
        raise AssertionError("probed")

    assert roster.pick_remote("lan", None, reachable=boom) == "lan"
    assert roster.pick_remote("lan", "lan", reachable=boom) == "lan"


def test_lan_reachable_is_a_tcp_connect_to_the_endpoint_ssh_resolves() -> None:
    roster = load("roster")
    seen = []

    class Sock:
        def close(self) -> None:
            seen.append("closed")

    def connect(ep, timeout):
        seen.append((ep, timeout))
        return Sock()

    assert roster.lan_reachable("lan", resolve=lambda a: ("host", 2222), connect=connect)
    assert seen == [(("host", 2222), roster.PROBE_SECONDS), "closed"]

    def refuse(ep, timeout):
        raise OSError("timed out")

    assert not roster.lan_reachable("lan", resolve=lambda a: ("host", 22), connect=refuse)
    assert not roster.lan_reachable("lan", resolve=lambda a: None, connect=connect)


def test_stable_remote_prefers_the_lan_alias_and_skips_mdns_when_it_answers() -> None:
    roster = load("roster")

    def boom(*a, **k):
        raise AssertionError("mDNS leg ran")

    assert roster.stable_remote("box", reachable=lambda a: a == "box-lan", fields=boom, connect=boom) == "box-lan"
    assert roster.stable_remote("me@box", reachable=lambda a: a == "me@box-lan", fields=boom, connect=boom) == "me@box-lan"


def test_stable_remote_falls_back_to_dot_local_with_the_resolved_user() -> None:
    roster = load("roster")
    dialled = []

    class Sock:
        def close(self):
            pass

    def connect(ep, timeout):
        dialled.append(ep)
        return Sock()

    got = roster.stable_remote("box", reachable=lambda a: False, fields=lambda a: {"user": "kim", "port": "22"},
                               connect=connect, read_key=lambda k: "")
    assert got == "kim@box.local" and dialled == [("box.local", 22)]


def test_stable_remote_returns_the_first_verified_listed_address_before_dot_local() -> None:
    roster = load("roster")
    keys, tried = [], []

    def read_key(k) -> str:
        keys.append(k)
        return "192.0.2.7, 192.0.2.8"

    def verify(target):
        tried.append(target)
        return ("ok", "") if target.endswith("192.0.2.8") else ("not-this-box", "")

    got = roster.stable_remote("kim@box", reachable=lambda a: False, fields=lambda a: {"port": "22"},
                               connect=lambda *a, **k: pytest.fail("dialled .local before the list"),
                               read_key=read_key, verify=verify, tcp=lambda a: True)
    assert got == "kim@192.0.2.8"
    assert tried == ["kim@192.0.2.7", "kim@192.0.2.8"] and keys and "box" in keys[0]


def test_stable_remote_falls_through_to_dot_local_when_no_listed_address_verifies() -> None:
    roster = load("roster")
    dialled = []

    class Sock:
        def close(self):
            pass

    def connect(ep, timeout):
        dialled.append(ep)
        return Sock()

    got = roster.stable_remote("box", reachable=lambda a: False, fields=lambda a: {"user": "kim", "port": "22"},
                               connect=connect, read_key=lambda k: "192.0.2.7",
                               verify=lambda t: ("not-this-box", ""), tcp=lambda a: True)
    assert got == "kim@box.local" and dialled == [("box.local", 22)]
    dialled.clear()
    got = roster.stable_remote("box", reachable=lambda a: False, fields=lambda a: {"user": "kim", "port": "22"},
                               connect=connect, read_key=lambda k: "192.0.2.7",
                               verify=lambda t: pytest.fail("verified an unreachable address"), tcp=lambda a: False)
    assert got == "kim@box.local"


def test_stable_remote_is_none_when_nothing_answers_or_the_port_is_custom() -> None:
    roster = load("roster")

    def refuse(ep, timeout):
        raise OSError("no mDNS")

    nokeys = lambda k: ""
    assert roster.stable_remote("box", reachable=lambda a: False, fields=lambda a: {"port": "22"}, connect=refuse,
                                read_key=nokeys) is None
    assert roster.stable_remote("box", reachable=lambda a: False, fields=lambda a: {"port": "2222"},
                                connect=lambda *a, **k: pytest.fail("dialled a custom port"),
                                read_key=lambda k: pytest.fail("read the list on a custom port")) is None
    assert roster.stable_remote("box-lan", reachable=lambda a: pytest.fail("probed -lan-lan"),
                                fields=lambda a: {}, connect=refuse, read_key=nokeys) is None


def test_stable_remote_spends_one_ssh_g_across_both_legs() -> None:
    roster = load("roster")
    asked = []

    def fields(a) -> dict[str, str]:
        asked.append(a)
        return {"hostname": "10.0.0.9", "port": "22", "user": "kim"}

    def connect(ep, timeout):
        if ep[0] != "box.local":
            raise OSError("lan down")

        class Sock:
            def close(self):
                pass

        return Sock()

    nokeys = lambda k: ""
    assert roster.stable_remote("box", fields=fields, connect=connect, read_key=nokeys) == "kim@box.local"
    assert asked == ["box-lan"]
    asked.clear()
    assert roster.stable_remote("me@box", fields=fields, connect=connect, read_key=nokeys) == "me@box.local"
    assert asked == ["me@box-lan"]


def test_fetch_roster_dials_the_lan_alias_by_default_and_the_tunnel_when_the_lan_is_down(monkeypatch: pytest.MonkeyPatch) -> None:
    roster = load("roster")
    argvs = []

    def run(argv, **kw) -> "CompletedProcess[bytes]":
        argvs.append(argv)
        return subprocess.CompletedProcess(argv, 0, b"", b"")

    monkeypatch.setattr(roster.subprocess, "run", run)
    monkeypatch.setattr(roster, "_is_win", lambda platform=None: False)
    monkeypatch.setattr(roster, "mux_options", lambda remote, key=None: [])
    monkeypatch.setattr(roster, "lan_reachable", lambda alias: True)
    roster.fetch_roster("lan", "k", "wg")
    assert "lan" in argvs[-1] and "wg" not in argvs[-1]
    monkeypatch.setattr(roster, "lan_reachable", lambda alias: False)
    roster.fetch_roster("lan", "k", "wg")
    assert "wg" in argvs[-1] and "lan" not in argvs[-1]


def test_tunnel_alias_comes_from_the_flag_else_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    roster = load("roster")
    monkeypatch.delenv(roster.TUNNEL_ENV, raising=False)
    assert roster.parse_args(["log.txt", "--remote", "lan"]).tunnel_remote is None
    monkeypatch.setenv(roster.TUNNEL_ENV, "wg-env")
    assert roster.parse_args(["log.txt", "--remote", "lan"]).tunnel_remote == "wg-env"
    assert roster.parse_args(["log.txt", "--remote", "lan", "--tunnel-remote", "wg"]).tunnel_remote == "wg"
    mirror_all = load("mirror-all")
    assert mirror_all.parse_args(["log.txt", "--remote", "lan"]).tunnel_remote == "wg-env"
    cmd = mirror_all.inbox_cmd({"pid": 1, "messagingSocketPath": "ep"}, "n", "d", "lan", "k", "wg")
    assert cmd[-2:] == ["--tunnel-remote", "wg"]


OLD_PEER_TOKEN = "a1" * 16
_ABSENT = object()


@pytest.mark.parametrize("far_key", ["SECRETKEY", json.dumps({"peerToken": OLD_PEER_TOKEN}), OLD_PEER_TOKEN, "", _ABSENT])
def test_roster_mirror_writes_entry_and_key_the_harness_accepts(
        sessions, monkeypatch: pytest.MonkeyPatch, far_key) -> None:
    roster = load("roster")
    ep = "\\\\.\\pipe\\LOCAL\\cc-msg-" + "a" * 32
    monkeypatch.setattr(roster, "sessions_dir", lambda: str(sessions))
    monkeypatch.setattr(roster, "spawn", lambda cmd: FakeProc(31337))
    monkeypatch.setattr(roster, "proc_start", lambda pid, platform=None: "132000000000000000")
    monkeypatch.setattr(roster.time, "sleep", lambda s: None)
    monkeypatch.setattr(roster, "local_endpoint", lambda sock, platform=None: ep)
    monkeypatch.setattr(roster, "_is_win", lambda platform=None: True)
    cfg = roster.parse_args(["bridge.log", "--remote", "farbox", "--key", "k"])
    row = {"entry": {"pid": 4242, "name": "far-1", "procStart": "x", "pidDomain": "darwin",
                     "messagingSocketPath": FAR_SOCK}}
    if far_key is not _ABSENT:
        row["key"] = far_key
    lines = []
    b = roster.mirror(row, cfg, lines.append)
    assert b.pid == 31337
    entry = json.loads((sessions / "31337.json").read_text())
    assert entry["procStart"] == "132000000000000000" and isinstance(entry["procStart"], str)
    assert entry["messagingSocketPath"] == ep and entry["macSocketPath"] == FAR_SOCK
    key_file = sessions / roster.key_name(31337, ep, platform="win32")
    credentials = json.loads(key_file.read_text())
    assert re.fullmatch(r"[0-9a-f]{32}", credentials["peerToken"])
    assert credentials["peerToken"] != OLD_PEER_TOKEN, "a far peer's token was persisted"
    field = "procStartFt" if sys.platform == "win32" else "procStart"
    assert credentials[field] == entry["procStart"]
    assert credentials["pidDomain"] == entry["pidDomain"]
    assert all("SECRETKEY" not in line for line in lines)


def _old_relay_roster(box):
    """What a relay without its re-export filter emits: every registry entry, mirrors included."""
    return [{"entry": e, "key": "K"} for e in box]


def _fake_box(prefix, n):
    return [{"pid": 1000 + i, "name": f"{prefix}-{i}", "messagingSocketPath": f"/tmp/cc-socks/{prefix}{i}.sock"}
            for i in range(n)]


def test_two_fake_boxes_sync_to_n_plus_m_rows_without_echoes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    roster = load("roster")
    n, m = 3, 2
    a_local, b_local = _fake_box("a", n), _fake_box("b", m)
    # Each box holds a mirror of every session on the other box.
    a_mirrors = [{**e, "pid": 5000 + i, "messagingSocketPath": f"/tmp/cc-socks/cc-msg-a{i}.sock",
                  roster.FAR_SOCKET_FIELD: e["messagingSocketPath"], "farPid": e["pid"]}
                 for i, e in enumerate(b_local)]
    b_mirrors = [{**e, "pid": 6000 + i, "messagingSocketPath": f"/tmp/cc-socks/cc-msg-b{i}.sock",
                  roster.FAR_SOCKET_FIELD: e["messagingSocketPath"], "farPid": e["pid"]}
                 for i, e in enumerate(a_local)]
    # A mirror recorded without the far-socket field, only marked by its relay.
    b_mirrors.append({**a_local[0], "pid": 6100, "messagingSocketPath": "pipe-x", "unimatrixMirror": True})
    for_a = roster.mirrorable(_old_relay_roster(b_local + b_mirrors), set(), set())
    assert sorted(r["entry"]["name"] for r in for_a.values()) == sorted(e["name"] for e in b_local)
    for_b = roster.mirrorable(_old_relay_roster(a_local + a_mirrors), set(), set())
    assert len(for_a) + len(a_local) == n + m and len(for_b) + len(b_local) == n + m


def test_mirrorable_drops_skipped_sockets_and_names_a_live_inbound_mirror_reaches() -> None:
    roster = load("roster")
    rows = _old_relay_roster(_fake_box("b", 3))
    got = roster.mirrorable(rows, {"/tmp/cc-socks/b0.sock"}, {"b-1"})
    assert [r["entry"]["name"] for r in got.values()] == ["b-2"]


def test_roster_poll_subscribes_only_to_the_session_and_reply_inbox(sessions, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("UNIMATRIX_LOOPBACK_SOCKS", str(tmp_path / "sockets"))
    roster = load("roster")
    owner = os.getpid()
    for pid, inbox in ((999971, False), (999972, True)):
        _put(sessions, f"{pid}.json", pid=pid, name=f"unimatrix-transport-local-{pid}",
             vendor="claude", macSocketPath=str(tmp_path / f"old-{pid}.sock"),
             unimatrixRemote="farbox", unimatrixRosterPid=owner,
             unimatrixRosterProcStart=roster.proc_start(owner), unimatrixReplyInbox=inbox,
             **roster.far_seen_fields())
    cases = [
        {"name": "unimatrix-transport-test"},
        {"unimatrixMirrorName": "unimatrix-transport-test"},
        {"sessionId": "peer-unimatrix-transport-test"},
        {"session_id": "peer-unimatrix-transport-test"},
        {"vendor": "transport"},
        {"unimatrixTransport": True},
        {"name": "unimatrix-transport-inbox", "unimatrixReplyInbox": True},
        {},
    ]
    sockets = [str(tmp_path / f"far-{index}.sock") for index in range(len(cases))]
    fetched = [{"entry": {"name": f"candidate-{index}", "pid": index + 1, "vendor": "claude",
                          "messagingSocketPath": sock, **fields}}
               for index, (sock, fields) in enumerate(zip(sockets, cases))]
    requests = []
    bridged = []

    def capture(request):
        requests.append(request)
        return {"ok": False}

    def bridge(row, *_):
        bridged.append(row["entry"]["messagingSocketPath"])
        return FakeProc(999980 + len(bridged))

    monkeypatch.setattr(roster, "link_probe", lambda *args: (True, "test"))
    monkeypatch.setattr(roster, "fetch_roster", lambda *args: fetched)
    monkeypatch.setattr(roster, "_mirror_control", capture)
    monkeypatch.setattr(roster, "mirror", bridge)
    monkeypatch.setattr(roster, "tree_kill_many", lambda pids: None)
    monkeypatch.setattr(roster, "wait_or_stop", lambda *args: True)
    monkeypatch.setattr(roster.signal, "signal", lambda *args: None)

    roster.main([str(tmp_path / "roster.log"), "--remote", "farbox", "--key", "test"])

    assert len(requests) == 1
    routes = {row[roster.FAR_SOCKET_FIELD]: row for row in requests[0]["routes"]}
    assert set(routes) == set(sockets[-2:])
    assert routes[sockets[-2]]["unimatrixReplyInbox"] is True
    assert bridged == sockets[-2:]
    assert not (sessions / "999971.json").exists()
    assert (sessions / "999972.json").is_file()


def test_inbound_names_counts_only_live_unimatrix_mirror_entries(sessions, monkeypatch: pytest.MonkeyPatch) -> None:
    roster = load("roster")
    monkeypatch.setattr(roster, "sessions_dir", lambda: str(sessions))
    monkeypatch.setattr(roster._liveness(), "pid_alive", lambda pid: pid != 2)
    for pid, extra in ((1, {"unimatrixMirror": True}), (2, {"unimatrixMirror": True}), (3, {}), (4, {"macSocketPath": "x"})):
        (sessions / f"{pid}.json").write_text(json.dumps({"pid": pid, "name": f"n{pid}", **extra}))
    (sessions / "5.json").write_text("not json")
    assert roster.inbound_names() == {"n1"}


def _put(sessions, fname, /, **entry) -> None:
    (sessions / fname).write_text(json.dumps(entry))


def _own(roster, **extra):
    me = os.getpid()
    return {"pid": me, "procStart": roster.proc_start(me), **extra}


def test_live_sessions_drops_a_recycled_pid_and_keeps_the_same_process(sessions, monkeypatch: pytest.MonkeyPatch) -> None:
    roster = load("roster")
    monkeypatch.setattr(roster, "sessions_dir", lambda: str(sessions))
    _put(sessions, "a.json", name="same", **_own(roster))
    _put(sessions, "b.json", name="recycled", **{**_own(roster), "procStart": "Mon Jan  1 00:00:00 1990"})
    assert roster.live_sessions() == [("same", None)]


def test_inbound_names_drops_a_recycled_pid(sessions, monkeypatch: pytest.MonkeyPatch) -> None:
    roster = load("roster")
    monkeypatch.setattr(roster, "sessions_dir", lambda: str(sessions))
    _put(sessions, "a.json", name="n1", unimatrixMirror=True, **_own(roster))
    _put(sessions, "b.json", name="n2", unimatrixMirror=True, **{**_own(roster), "procStart": "other"})
    assert roster.inbound_names() == {"n1"}


def test_a_mirror_needs_a_live_roster_supervisor_to_be_listed(sessions, monkeypatch: pytest.MonkeyPatch) -> None:
    roster = load("roster")
    monkeypatch.setattr(roster, "sessions_dir", lambda: str(sessions))
    me = os.getpid()
    sup = {"unimatrixRosterPid": me, "unimatrixRosterProcStart": roster.proc_start(me)}
    far = {roster.FAR_SOCKET_FIELD: FAR_SOCK, **roster.far_seen_fields()}
    _put(sessions, "live.json", name="live-sup", **_own(roster, **far, **sup))
    _put(sessions, "dead.json", name="dead-sup", **_own(roster, **far, unimatrixRosterPid=me,
                                                       unimatrixRosterProcStart="other"))
    _put(sessions, "legacy.json", name="legacy", **_own(roster, **far))
    _put(sessions, "local.json", name="local", **_own(roster))
    assert sorted(n for n, _ in roster.live_sessions()) == ["live-sup", "local"]


def test_a_bridge_only_mirror_with_no_fresh_far_sighting_is_not_listed(sessions, monkeypatch: pytest.MonkeyPatch) -> None:
    roster = load("roster")
    monkeypatch.setattr(roster, "sessions_dir", lambda: str(sessions))
    me = os.getpid()
    sup = {"unimatrixRosterPid": me, "unimatrixRosterProcStart": roster.proc_start(me)}
    far = {roster.FAR_SOCKET_FIELD: FAR_SOCK, **sup}
    stale = int(time.time() * 1000) - (roster.FAR_SEEN_MAX_AGE_SECONDS + 5) * 1000
    _put(sessions, "backed.json", name="backed", **_own(roster, **far, **roster.far_seen_fields()))
    _put(sessions, "unseen.json", name="unseen", **_own(roster, **far))
    _put(sessions, "gone.json", name="gone", **_own(roster, **far, **{roster.FAR_SEEN_FIELD: stale}))
    assert [n for n, _ in roster.live_sessions()] == ["backed"]
    assert roster.entry_listed(_own(roster, **far, **roster.far_seen_fields()))
    assert not roster.entry_listed(_own(roster, **far, **{roster.FAR_SEEN_FIELD: stale}))


def test_an_agy_router_face_is_listed_only_while_its_agy_process_lives(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    roster = load("roster")
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    base = tmp_path / "unimatrix"
    (base / "agy-legs").mkdir(parents=True)
    (base / "peers.json").write_text(json.dumps([{"name": "agy-x-on-box", "vendor": "agy", "target": "c1"}]))
    face = _own(roster, name="agy-x-on-box", vendor="agy", unimatrixRouterPid=7)
    (base / "agy-legs" / "c1.json").write_text(json.dumps({"agy_pid": os.getpid()}))
    assert roster.entry_listed(face)
    (base / "agy-legs" / "c1.json").write_text(json.dumps({"agy_pid": 2_000_000_000}))
    assert not roster.entry_listed(face)


def test_an_agy_router_face_with_no_peers_row_is_not_listed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    roster = load("roster")
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    base = tmp_path / "unimatrix"
    base.mkdir()
    (base / "peers.json").write_text(json.dumps([{"name": "agy-x-on-box", "vendor": "agy", "target": "c1"}]))
    assert not roster.entry_listed(_own(roster, name="agy-Temp-bafde89c04-on-machine-a", vendor="agy",
                                        unimatrixRouterPid=7))


def test_a_hand_started_relay_row_with_no_far_socket_is_listed_only_on_a_fresh_far_sighting(sessions, monkeypatch: pytest.MonkeyPatch) -> None:
    roster = load("roster")
    monkeypatch.setattr(roster, "sessions_dir", lambda: str(sessions))
    relay = _own(roster, name="codex-hand", unimatrixRemote="farbox")
    assert roster.FAR_SOCKET_FIELD not in relay
    assert not roster.entry_listed(relay)
    assert roster.entry_listed({**relay, **roster.far_seen_fields()})
    assert roster.entry_listed(_own(roster, name="plain-local"))


def test_supervisor_pass_reaps_unbacked_agy_faces_and_relay_rows_but_keeps_backed_ones(
        tmp_path: Path, sessions, monkeypatch: pytest.MonkeyPatch) -> None:
    roster = load("roster")
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    base = tmp_path / "unimatrix"
    (base / "agy-legs").mkdir(parents=True)
    (base / "peers.json").write_text(json.dumps([
        {"name": "agy-dead-on-machine-a", "vendor": "agy", "target": "c1"},
        {"name": "agy-live-on-machine-a", "vendor": "agy", "target": "c2"}]))
    (base / "agy-legs" / "c1.json").write_text(json.dumps({"agy_pid": 2_000_000_000}))
    (base / "agy-legs" / "c2.json").write_text(json.dumps({"agy_pid": os.getpid()}))
    old = int(time.time() * 1000) - 10 * 60 * 1000
    face = {"vendor": "agy", "unimatrixRouterPid": 1, "startedAt": old}
    _put(sessions, "999971.json", pid=999971, name="agy-dead-on-machine-a", procStart="x", **face)
    _put(sessions, "999972.json", pid=999972, name="agy-live-on-machine-a", procStart="x", **face)
    _put(sessions, "999973.json", pid=999973, name="agy-Temp-bafde89c04-on-machine-a", procStart="x", **face)
    _put(sessions, "999974.json", pid=999974, name="codex-hand", procStart="x", unimatrixRemote="farbox")
    monkeypatch.setattr(roster, "sessions_dir", lambda: str(sessions))
    monkeypatch.setattr(roster, "tree_kill_many", lambda pids: None)
    monkeypatch.setattr(roster, "_signal_pid", lambda pid, sig: None)  # survivor SIGKILL must not reach a real pid
    monkeypatch.setattr(roster, "fetch_roster", lambda *a, **k: [])
    monkeypatch.setattr(roster, "inbound_names", lambda: set())
    monkeypatch.setattr(roster.signal, "signal", lambda *a: None)

    class StopLoop(Exception):
        pass

    def stop(_seconds):
        raise StopLoop

    monkeypatch.setattr(roster.time, "sleep", stop)
    with pytest.raises(StopLoop):
        roster.main([str(tmp_path / "sup.log"), "--remote", "farbox", "--key", "k"])
    assert sorted(p.name for p in sessions.iterdir()) == ["999972.json"]


def test_sync_stamps_a_mirror_whose_far_row_is_present_and_stops_when_the_row_vanishes(sessions, monkeypatch: pytest.MonkeyPatch) -> None:
    roster = load("roster")
    cfg, killed = _sync_setup(roster, sessions, monkeypatch)
    roster._ABSENT.clear()
    me = os.getpid()
    sup = {"unimatrixRosterPid": me, "unimatrixRosterProcStart": "1"}
    old = int(time.time() * 1000) - (roster.FAR_SEEN_MAX_AGE_SECONDS + 5) * 1000
    path = _put_mirror(sessions, 55, "agy-peer", "/far/a.sock", 9)
    d = json.loads(path.read_text())
    d.update(sup, **{roster.FAR_SEEN_FIELD: old}, procStart="1")
    path.write_text(json.dumps(d))
    assert not roster.mirror_orphaned(d) and roster.mirror_unbacked({**d, roster.FAR_SOCKET_FIELD: FAR_SOCK})
    row = {"entry": {"pid": 9, "name": "agy-peer", "messagingSocketPath": "/far/a.sock"}, "key": "k"}
    roster.sync({"/far/a.sock": FakeProc(55)}, {"/far/a.sock": row}, cfg, lambda m: None)
    stamped = json.loads(path.read_text())
    assert stamped[roster.FAR_SEEN_FIELD] > old
    assert roster._liveness().stamp_fresh(stamped, roster.FAR_SEEN_FIELD, roster.POLL_SECONDS)


def test_an_address_alias_names_the_mirror_by_the_far_rows_box_id_and_folds_into_the_name_alias() -> None:
    roster = load("roster")
    roster._ADDRESS_BOXES.clear()
    try:
        stamp = roster._contract().BOX_FIELD
        entry = {"pid": 9, "name": "sess", "messagingSocketPath": FAR_SOCK, stamp: "gipsy"}
        scan = []
        assert roster.mirror_entry_name(entry, "192.168.0.144", FAR_SOCK, scan) == "sess.gipsy"
        bare = {k: v for k, v in entry.items() if k != stamp}
        assert roster.mirror_entry_name(bare, "192.168.0.144", FAR_SOCK, scan) == "sess.192.168.0.144"
        assert roster.mirror_entry_name(entry, "Gipsy", FAR_SOCK, scan) == "sess.Gipsy"

        ip_key = roster.mirror_scan_key("192.168.0.144", FAR_SOCK)
        assert not roster.alias_duplicate("Gipsy", FAR_SOCK, [("sess", ip_key)])
        roster.learn_address_box("192.168.0.144", [entry])
        assert roster.box_key("192.168.0.144") == roster.box_key("Gipsy") == "gipsy"
        assert roster.alias_duplicate("Gipsy", FAR_SOCK, [("sess", ip_key)])
        assert not roster.alias_duplicate("192.168.0.144", FAR_SOCK, [("sess", ip_key)])
    finally:
        roster._ADDRESS_BOXES.clear()


def test_an_address_alias_learns_no_box_from_disagreeing_or_unstamped_far_rows() -> None:
    roster = load("roster")
    roster._ADDRESS_BOXES.clear()
    stamp = roster._contract().BOX_FIELD
    roster.learn_address_box("10.0.0.7", [{stamp: "a"}, {stamp: "b"}])
    roster.learn_address_box("10.0.0.8", [{"name": "x"}, {stamp: "10.0.0.8"}])
    assert roster.box_key("10.0.0.7") == "10.0.0.7" and roster.box_key("10.0.0.8") == "10.0.0.8"
    roster.learn_address_box("farbox", [{stamp: "a"}])
    assert roster._ADDRESS_BOXES == {}
    roster.learn_address_box("10.0.0.9", [{stamp: "a"}])
    roster.learn_address_box("10.0.0.9", [{stamp: "a"}, {stamp: "b"}])
    assert roster.box_key("10.0.0.9") == "10.0.0.9"
    roster._ADDRESS_BOXES.clear()


def test_bridge_cmd_names_its_supervisor_only_when_given() -> None:
    roster = load("roster")
    cmd = roster.bridge_cmd("ep", "b.log", "farbox", "k", supervisor=4321)
    assert cmd[-2:] == ["--supervisor", "4321"]
    assert "--supervisor" not in roster.bridge_cmd("ep", "b.log", "farbox", "k")


def test_mirror_records_its_supervisor_and_launches_the_bridge_with_it(sessions, monkeypatch: pytest.MonkeyPatch) -> None:
    roster = load("roster")
    cmds = []
    monkeypatch.setattr(roster, "sessions_dir", lambda: str(sessions))
    monkeypatch.setattr(roster, "spawn", lambda cmd: cmds.append(cmd) or FakeProc(31340))
    monkeypatch.setattr(roster, "proc_start", lambda p, platform=None: f"start-{p}")
    monkeypatch.setattr(roster.time, "sleep", lambda s: None)
    cfg = roster.parse_args(["bridge.log", "--remote", "farbox", "--key", "k"])
    roster.mirror({"entry": {"pid": 7, "name": "far-s", "messagingSocketPath": FAR_SOCK}, "key": "K"},
                  cfg, lambda m: None)
    entry = json.loads((sessions / "31340.json").read_text())
    assert entry["unimatrixRosterPid"] == os.getpid()
    assert entry["unimatrixRosterProcStart"] == f"start-{os.getpid()}"
    assert cmds[0][-2:] == ["--supervisor", str(os.getpid())]


def test_rename_live_mirror_rewrites_a_legacy_mirror_with_the_supervisor(sessions, monkeypatch: pytest.MonkeyPatch) -> None:
    roster = load("roster")
    cfg, entry = _mirror_one(roster, sessions, monkeypatch, "farbox")
    path = sessions / "31339.json"
    legacy = {k: v for k, v in entry.items() if not k.startswith("unimatrixRoster")}
    path.write_text(json.dumps(legacy))
    row = {"entry": {"pid": 7, "name": "far-c", "messagingSocketPath": FAR_SOCK}}
    roster.rename_live_mirror(31339, FAR_SOCK, row, cfg, lambda m: None, [])
    after = json.loads(path.read_text())
    assert after["unimatrixRosterPid"] == os.getpid() and after["unimatrixRosterProcStart"] == "1"


def test_reap_removes_orphaned_mirrors_and_kills_only_a_bridge_that_is_still_its_process(sessions, monkeypatch: pytest.MonkeyPatch) -> None:
    roster = load("roster")
    killed = []
    monkeypatch.setattr(roster, "sessions_dir", lambda: str(sessions))
    monkeypatch.setattr(roster, "tree_kill_many", lambda pids: killed.extend(pids))
    monkeypatch.setattr(roster, "_signal_pid", lambda pid, sig: None)  # survivor SIGKILL must not reach a real pid
    me = os.getpid()
    base = {roster.FAR_SOCKET_FIELD: FAR_SOCK, "unimatrixRemote": "farbox"}
    _put(sessions, f"{me}.json", pid=me, procStart=roster.proc_start(me), **base)
    _put(sessions, f"{me}.k.key", x=1)
    _put(sessions, "999991.json", pid=999991, procStart="gone", **base)
    _put(sessions, "999992.json", pid=999992, procStart="gone", **{**base, "unimatrixRemote": "other-box"})
    sup = {"unimatrixRosterPid": me, "unimatrixRosterProcStart": roster.proc_start(me)}
    _put(sessions, "999993.json", pid=999993, procStart="x", **base, **sup)
    lines = []
    roster.reap_orphaned_mirrors("farbox", lines.append)
    assert killed == [me]
    assert sorted(p.name for p in sessions.iterdir()) == ["999992.json", "999993.json"]
    assert len(lines) == 2


def test_reap_unbacked_removes_the_registry_row_of_an_unseen_mirror_but_never_a_kept_or_seen_one(sessions, monkeypatch: pytest.MonkeyPatch) -> None:
    roster = load("roster")
    monkeypatch.setattr(roster, "sessions_dir", lambda: str(sessions))
    monkeypatch.setattr(roster, "tree_kill_many", lambda pids: None)
    monkeypatch.setattr(roster, "_signal_pid", lambda pid, sig: None)  # survivor SIGKILL must not reach a real pid
    me = os.getpid()
    sup = {"unimatrixRosterPid": me, "unimatrixRosterProcStart": roster.proc_start(me)}
    base = {roster.FAR_SOCKET_FIELD: FAR_SOCK, "unimatrixRemote": "farbox", **sup}
    _put(sessions, "999994.json", pid=999994, procStart="x", **base)
    _put(sessions, "999995.json", pid=999995, procStart="x", **base, **roster.far_seen_fields())
    _put(sessions, "999996.json", pid=999996, procStart="x", **base)
    roster.reap_orphaned_mirrors("farbox", lambda m: None)
    assert sorted(p.name for p in sessions.iterdir()) == ["999994.json", "999995.json", "999996.json"]
    roster.reap_orphaned_mirrors("farbox", lambda m: None, unbacked=True, keep={999996})
    assert sorted(p.name for p in sessions.iterdir()) == ["999995.json", "999996.json"]


def test_reap_unbacked_agy_faces_drops_a_dead_agent_face_but_spares_a_backed_or_new_one(sessions, monkeypatch: pytest.MonkeyPatch) -> None:
    roster = load("roster")
    monkeypatch.setattr(roster, "sessions_dir", lambda: str(sessions))
    monkeypatch.setattr(roster, "tree_kill_many", lambda pids: None)
    monkeypatch.setattr(roster, "_signal_pid", lambda pid, sig: None)  # survivor SIGKILL must not reach a real pid
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(sessions.parent / "settings-home"))
    liveness = roster._liveness()
    monkeypatch.setattr(liveness, "agy_face_unbacked", lambda d: d.get("name") != "agy-backed")
    old = int(time.time() * 1000) - 10 * 60 * 1000
    face = {"vendor": "agy", "unimatrixRouterPid": 1, "startedAt": old}
    _put(sessions, "999981.json", pid=999981, name="agy-dead", procStart="x", **face)
    _put(sessions, "999981.k.key", x=1)
    _put(sessions, "999982.json", pid=999982, name="agy-backed", procStart="x", **face)
    _put(sessions, "999983.json", pid=999983, name="agy-new", procStart="x",
         **{**face, "startedAt": int(time.time() * 1000)})
    lines = []
    roster.reap_unbacked_agy_faces(lines.append)
    assert sorted(p.name for p in sessions.iterdir()) == ["999982.json", "999983.json"]
    assert len(lines) == 1 and "agy-dead" in lines[0]


def _orphan_home(tmp_path, monkeypatch):
    home = tmp_path / "settings-home"
    (home / "unimatrix" / "agy-legs").mkdir(parents=True)
    (home / "unimatrix" / "agy-legs" / "live.json").write_text("{}")
    peers = home / "unimatrix" / "peers.json"
    peers.write_text(json.dumps({"peers": [
        {"name": "agy-orphan", "vendor": "agy", "target": "gone"},
        {"name": "agy-live", "vendor": "agy", "target": "live"},
        {"name": "codex-x", "vendor": "codex", "target": "gone"},
    ]}))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    return peers


def test_reap_unbacked_agy_faces_drops_an_orphaned_agy_peer_row_but_keeps_a_backed_or_non_agy_one(
        sessions, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    roster = load("roster")
    monkeypatch.setattr(roster, "sessions_dir", lambda: str(sessions))
    peers = _orphan_home(tmp_path, monkeypatch)
    lines = []
    roster.reap_unbacked_agy_faces(lines.append)
    kept = [r["name"] for r in json.loads(peers.read_text())["peers"]]
    assert kept == ["agy-live", "codex-x"]
    assert lines == ["reaped orphaned agy peer row agy-orphan (target gone)"]


def test_reap_unbacked_agy_faces_survives_a_failing_peer_row_drop(sessions, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    roster = load("roster")
    monkeypatch.setattr(roster, "sessions_dir", lambda: str(sessions))
    _orphan_home(tmp_path, monkeypatch)
    monkeypatch.setattr(roster._codex_hook(), "drop_peer_rows",
                        lambda *a: (_ for _ in ()).throw(OSError("locked")))
    lines = []
    roster.reap_unbacked_agy_faces(lines.append)
    assert len(lines) == 1 and "locked" in lines[0]


_DEAD_PID = 2_000_000_000


def _dead_leg_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rows: dict) -> Path:
    """Settings home whose peers.json holds one agy row per target and whose leg records are `rows` (target -> record or None)."""
    home = tmp_path / "settings-home"
    legs = home / "unimatrix" / "agy-legs"
    legs.mkdir(parents=True)
    (home / "unimatrix" / "peers.json").write_text(json.dumps(
        [{"name": f"agy-{t}", "vendor": "agy", "target": t} for t in rows]))
    for target, rec in rows.items():
        if rec is not None:
            (legs / f"{target}.json").write_text(json.dumps(rec))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    monkeypatch.setenv("AGY_BRAIN_DIR", str(tmp_path / "brain"))
    return home / "unimatrix" / "peers.json"


def test_reap_unbacked_agy_faces_reaps_a_fresh_face_only_when_both_pids_are_proven_dead(
        sessions, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    roster = load("roster")
    monkeypatch.setattr(roster, "sessions_dir", lambda: str(sessions))
    monkeypatch.setattr(roster, "tree_kill_many", lambda pids: None)
    _dead_leg_home(tmp_path, monkeypatch, {
        "both": {"pid": _DEAD_PID, "procStart": "x", "agy_pid": _DEAD_PID},
        "agylive": {"pid": _DEAD_PID, "procStart": "x", "agy_pid": os.getpid()},
        "norec": None,
    })
    fresh = {"vendor": "agy", "unimatrixRouterPid": 1, "startedAt": int(time.time() * 1000), "procStart": "x"}
    for pid, target in ((999991, "both"), (999992, "agylive"), (999993, "norec")):
        _put(sessions, f"{pid}.json", pid=pid, name=f"agy-{target}", **fresh)
    lines = []
    roster.reap_unbacked_agy_faces(lines.append)
    assert sorted(p.name for p in sessions.iterdir()) == ["999992.json", "999993.json"]
    assert any("agy-both" in line and "reaped unbacked agy face" in line for line in lines)


def test_reap_unbacked_agy_faces_drops_a_peer_row_only_when_no_agy_session_is_live(
        sessions, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    roster = load("roster")
    monkeypatch.setattr(roster, "sessions_dir", lambda: str(sessions))
    peers = _dead_leg_home(tmp_path, monkeypatch, {
        "both": {"pid": _DEAD_PID, "procStart": "x", "agy_pid": _DEAD_PID},
        "agylive": {"pid": _DEAD_PID, "procStart": "x", "agy_pid": os.getpid()},
    })
    lines = []
    roster.reap_unbacked_agy_faces(lines.append)
    assert [r["name"] for r in json.loads(peers.read_text())] == ["agy-agylive"]
    assert lines == ["reaped orphaned agy peer row agy-both (target both)"]


def _pending_face_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rec: dict) -> str:
    """Settings home with an empty peers.json (a pending leg has no peers row) and one pending leg record; returns the face name."""
    home = tmp_path / "settings-home"
    legs = home / "unimatrix" / "agy-legs"
    legs.mkdir(parents=True)
    (home / "unimatrix" / "peers.json").write_text("[]")
    (legs / "conv-pend.json").write_text(json.dumps({"conversation": "conv-pend", "mode": "pending", **rec}))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    monkeypatch.setenv("AGY_BRAIN_DIR", str(tmp_path / "brain"))
    short = hashlib.sha256(b"conv-pend").hexdigest()[:10]
    return f"agy-repo-{short}-on-aaa-near"


def _old_pending_face(name: str) -> dict:
    return {"vendor": "agy", "unimatrixRouterPid": 1, "procStart": "x", "leg_mode": "pending", "name": name,
            "startedAt": int(time.time() * 1000) - 10 * 60 * 1000}


def test_reap_unbacked_agy_faces_spares_a_pending_face_while_its_pending_leg_is_live(
        sessions, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    roster = load("roster")
    monkeypatch.setattr(roster, "sessions_dir", lambda: str(sessions))
    monkeypatch.setattr(roster, "tree_kill_many", lambda pids: None)
    me = os.getpid()
    name = _pending_face_home(tmp_path, monkeypatch, {"pid": me, "procStart": roster.proc_start(me), "agy_pid": me})
    _put(sessions, "999971.json", pid=999971, **_old_pending_face(name))
    lines = []
    roster.reap_unbacked_agy_faces(lines.append)
    assert [p.name for p in sessions.iterdir()] == ["999971.json"] and lines == []


def test_reap_unbacked_agy_faces_reaps_a_pending_face_whose_leg_is_gone_or_not_pending(
        sessions, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    roster = load("roster")
    monkeypatch.setattr(roster, "sessions_dir", lambda: str(sessions))
    monkeypatch.setattr(roster, "tree_kill_many", lambda pids: None)
    name = _pending_face_home(tmp_path, monkeypatch, {"pid": _DEAD_PID, "procStart": "x", "agy_pid": _DEAD_PID})
    _put(sessions, "999972.json", pid=999972, **_old_pending_face(name))
    lines = []
    roster.reap_unbacked_agy_faces(lines.append)
    assert list(sessions.iterdir()) == [] and any("reaped unbacked agy face" in line for line in lines)
    me = os.getpid()
    legs = tmp_path / "settings-home" / "unimatrix" / "agy-legs"
    (legs / "conv-pend.json").write_text(json.dumps({"conversation": "conv-pend", "mode": "live", "pid": me,
                                                     "procStart": roster.proc_start(me), "agy_pid": me}))
    _put(sessions, "999973.json", pid=999973, **_old_pending_face(name))
    roster.reap_unbacked_agy_faces(lines.append)
    assert list(sessions.iterdir()) == []  # a leg that left pending no longer backs the pending face


def test_pending_face_check_reads_each_unchanged_leg_record_once_and_never_a_log(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    roster = load("roster")
    me = os.getpid()
    name = _pending_face_home(tmp_path, monkeypatch, {"pid": me, "procStart": roster.proc_start(me), "agy_pid": me})
    legs = tmp_path / "settings-home" / "unimatrix" / "agy-legs"
    for i in range(40):
        (legs / f"dead-{i}.json").write_text(json.dumps({"conversation": f"dead-{i}", "mode": "live"}))
        (legs / f"dead-{i}.log").write_text("x" * 4096)
    settled = time.time() - 60  # a record written moments ago is re-read on purpose
    for record in legs.iterdir():
        os.utime(record, (settled, settled))
    opened = []
    real_open = open
    monkeypatch.setattr(roster, "open", lambda path, *a, **k: opened.append(str(path)) or real_open(path, *a, **k),
                        raising=False)
    face = _old_pending_face(name)
    for _ in range(25):  # one roster tick checks this once per row pair
        roster.pending_agy_face_backed(face)
    assert not any(p.endswith(".log") for p in opened)
    assert len(opened) == 41  # every record parsed once across all 25 calls
    (legs / "conv-pend.json").write_text(json.dumps({"conversation": "conv-pend", "mode": "live", "pid": me}))
    assert roster.pending_agy_face_backed(face) is False  # a rewritten record is re-read


def _far_pending_mirror(roster, **extra) -> dict:
    """A mirror row as `mirror()` writes it for a far agy face: bridge pid is this process, supervisor is this process."""
    me = os.getpid()
    return {"pid": me, "procStart": roster.proc_start(me), "vendor": "agy", "unimatrixVendor": "agy",
            "name": "agy-repo-abc-on-farbox.farbox", "unimatrixRemote": "farbox", roster.FAR_SOCKET_FIELD: FAR_SOCK, "messagingSocketPath": "/tmp/x.sock",
            "unimatrixBox": "farbox", **roster.supervisor_fields(), **roster.far_seen_fields(), **extra}


def test_a_far_mirror_of_a_pending_face_is_listed_and_projects_leg_mode_pending(sessions, monkeypatch: pytest.MonkeyPatch) -> None:
    roster = load("roster")
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(sessions.parent / "settings-home"))
    pending = _far_pending_mirror(roster, leg_mode="pending")
    live = _far_pending_mirror(roster, name="agy-live-on-farbox.farbox")
    assert roster.listed_row(pending, [pending, live]) is True
    assert roster.listed_row(live, [pending, live]) is True
    assert roster.session_identity(pending)["leg_mode"] == "pending" and "leg_mode" not in roster.session_identity(live)


def test_mirror_carries_a_far_faces_pending_leg_mode_and_a_refresh_follows_its_promotion(
        sessions, monkeypatch: pytest.MonkeyPatch) -> None:
    roster = load("roster")
    cfg, entry = _mirror_one(roster, sessions, monkeypatch, "farbox",
                             {"vendor": "agy", "leg_mode": "pending", "name": "agy-repo-abc-on-farbox"})
    assert entry["leg_mode"] == "pending" and entry["vendor"] == "agy"
    assert roster.session_identity({"vendor": "agy", "leg_mode": "pending"}, "farbox")["leg_mode"] == "pending"
    assert "leg_mode" not in roster.session_identity({"vendor": "agy", "leg_mode": "live"}, "farbox")
    live_row = {"entry": {"pid": 7, "name": "agy-repo-abc-on-farbox", "vendor": "agy", "messagingSocketPath": FAR_SOCK}}
    roster.rename_live_mirror(31339, FAR_SOCK, live_row, cfg, lambda m: None, [])
    assert "leg_mode" not in json.loads((sessions / "31339.json").read_text())
    pend_row = {"entry": {**live_row["entry"], "leg_mode": "pending"}}
    roster.rename_live_mirror(31339, FAR_SOCK, pend_row, cfg, lambda m: None, [])
    assert json.loads((sessions / "31339.json").read_text())["leg_mode"] == "pending"


def _mirror_one(roster, sessions, monkeypatch, remote, entry_extra=None, pid: int = 31339):
    monkeypatch.setattr(roster, "sessions_dir", lambda: str(sessions))
    monkeypatch.setattr(roster, "spawn", lambda cmd: FakeProc(pid))
    monkeypatch.setattr(roster, "proc_start", lambda p, platform=None: "1")
    monkeypatch.setattr(roster.time, "sleep", lambda s: None)
    cfg = roster.parse_args(["bridge.log", "--remote", remote, "--key", "k"])
    entry = {"pid": 7, "name": "far-c", "procStart": "x", "pidDomain": "darwin",
             "messagingSocketPath": FAR_SOCK, **(entry_extra or {})}
    roster.mirror({"entry": entry, "key": "K"}, cfg, lambda m: None)
    return cfg, json.loads((sessions / f"{pid}.json").read_text())


def test_mirror_records_the_far_boxs_resolved_ip_beside_its_label(sessions, monkeypatch: pytest.MonkeyPatch) -> None:
    _, entry = _mirror_one(load("roster"), sessions, monkeypatch, "me@farbox")
    assert entry["unimatrixRemote"] == "me@farbox" and entry["unimatrixRemoteIp"] == "10.9.0.5"


def test_mirror_omits_the_ip_when_the_remote_does_not_resolve(sessions, monkeypatch: pytest.MonkeyPatch) -> None:
    _, entry = _mirror_one(load("roster"), sessions, monkeypatch, "nowhere",
                           entry_extra={"unimatrixRemoteIp": "6.6.6.6"})
    assert "unimatrixRemoteIp" not in entry


def test_rename_live_mirror_refreshes_the_ip_when_the_remote_changes(sessions, monkeypatch: pytest.MonkeyPatch) -> None:
    roster = load("roster")
    cfg, _ = _mirror_one(roster, sessions, monkeypatch, "farbox")
    cfg.remote = "other"
    row = {"entry": {"pid": 7, "name": "far-c", "messagingSocketPath": FAR_SOCK}}
    roster.rename_live_mirror(31339, FAR_SOCK, row, cfg, lambda m: None, [])
    after = json.loads((sessions / "31339.json").read_text())
    assert after["unimatrixRemote"] == "other" and after["unimatrixRemoteIp"] == "10.9.0.6"
    cfg.remote = "nowhere"
    roster.rename_live_mirror(31339, FAR_SOCK, row, cfg, lambda m: None, [])
    after = json.loads((sessions / "31339.json").read_text())
    assert after["unimatrixRemote"] == "nowhere" and "unimatrixRemoteIp" not in after


@pytest.mark.parametrize("remote", ["example-operator@Machine-b-LAN.local", "machine-b", "Machine-b.local", "u@machine-b-lan"])
def test_mirror_stamps_the_normalised_far_box_from_any_alias(sessions, monkeypatch: pytest.MonkeyPatch, remote) -> None:
    _, entry = _mirror_one(load("roster"), sessions, monkeypatch, remote)
    assert entry["unimatrixBox"] == "machine-b"


def test_mirror_keeps_a_far_vendor_and_a_far_box_stamp(sessions, monkeypatch: pytest.MonkeyPatch) -> None:
    _, entry = _mirror_one(load("roster"), sessions, monkeypatch, "machine-b",
                           {"unimatrixVendor": "codex", "unimatrixBox": "elsewhere"})
    assert entry["unimatrixVendor"] == "codex" and entry["unimatrixBox"] == "elsewhere"


@pytest.mark.parametrize("vendor", ["agy", "grok", "unknown"])
def test_registered_provider_survives_cross_box_mirror_and_cli_listing(sessions, monkeypatch, capsys, vendor):
    roster, router, send = load("roster"), load("peer-router"), load("send")
    far = router.Registration("root-em", FAR_SOCK, str(sessions), vendor=vendor, owner_start="stamp")
    cfg = roster.parse_args(["bridge.log", "--remote", "farbox", "--key", "k"])
    advertised = {**far.data, **roster.session_identity(far.data)}
    mirrored = roster.mirror_record({"entry": advertised}, cfg, [], {"pid": os.getpid()}, None)
    assert "unimatrixVendor" not in mirrored
    monkeypatch.setattr(send, "_session_entries", lambda: [mirrored])
    send._list_from_sessions()
    columns = capsys.readouterr().out.splitlines()[1].split("\t")
    assert columns[:4] == [mirrored["name"], "farbox", "no", vendor]


def test_rename_live_mirror_preserves_box_and_vendor(sessions, monkeypatch: pytest.MonkeyPatch) -> None:
    roster = load("roster")
    cfg, entry = _mirror_one(roster, sessions, monkeypatch, "u@Machine-b-LAN", {"unimatrixVendor": "codex"})
    row = {"entry": {"pid": 7, "name": "far-c", "messagingSocketPath": FAR_SOCK}}
    scan = [("far-c", "/other.sock")]
    roster.rename_live_mirror(31339, FAR_SOCK, row, cfg, lambda m: None, scan)
    after = json.loads((sessions / "31339.json").read_text())
    assert after["name"] == entry["name"] == "far-c.Machine-b-LAN"
    assert after["unimatrixBox"] == "machine-b" and after["unimatrixVendor"] == "codex"


def test_roster_loads_the_contract_lazily_not_at_import(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delitem(sys.modules, "_unimatrix.protocol", raising=False)
    roster = load("roster")
    assert "_unimatrix.protocol" not in sys.modules
    assert roster._contract() is sys.modules["_unimatrix.protocol"]


def test_mirror_records_the_far_pid_for_a_win32_pipe_far_socket(sessions, monkeypatch: pytest.MonkeyPatch) -> None:
    roster = load("roster")
    pipe = "\\\\.\\pipe\\LOCAL\\cc-msg-" + "c" * 32
    monkeypatch.setattr(roster, "sessions_dir", lambda: str(sessions))
    monkeypatch.setattr(roster, "spawn", lambda cmd: FakeProc(31338))
    monkeypatch.setattr(roster, "proc_start", lambda pid, platform=None: "1")
    monkeypatch.setattr(roster.time, "sleep", lambda s: None)
    monkeypatch.setattr(roster, "_is_win", lambda platform=None: True)
    cfg = roster.parse_args(["bridge.log", "--remote", "farbox", "--key", "k"])
    row = {"entry": {"pid": 7777, "name": "far-w", "procStart": "x", "pidDomain": "win32:box",
                     "messagingSocketPath": pipe}, "key": "K"}
    roster.mirror(row, cfg, lambda m: None)
    assert json.loads((sessions / "31338.json").read_text())["farPid"] == 7777


@pytest.mark.parametrize("far_socket,stored,expect", [
    ("\\\\.\\pipe\\LOCAL\\cc-msg-" + "d" * 32, 7777, "7777"),
    ("/tmp/cc-socks/4242.sock", None, "4242"),
])
def test_relay_send_addresses_the_far_session_by_stored_far_pid(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, far_socket, stored, expect) -> None:
    import types
    spec = importlib.util.spec_from_file_location("unimatrix_bridge", BIN / "unimatrix-bridge.py")
    bridge = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bridge)
    d = tmp_path / "sessions"
    d.mkdir()
    entry = {"pid": os.getpid(), "messagingSocketPath": "/m.sock", "macSocketPath": far_socket, "unimatrixFarName": "far",
             "name": "far", "sessionId": "sid-far"}
    if stored:
        entry["farPid"] = stored
    (d / f"{os.getpid()}.json").write_text(json.dumps(entry))
    monkeypatch.setattr(bridge, "SESSIONS", str(d))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setattr(bridge._box_mux(), "IS_WIN", False)  # the stubbed subprocess.run is the direct channel's spawn
    bridge.cfg = types.SimpleNamespace(endpoint="/m.sock", key="k", remote="lan", tunnel_remote=None, port=None)
    bridge.log = open(tmp_path / "b.log", "a", encoding="utf-8")
    argvs = []
    monkeypatch.setattr(bridge, "pick_remote", lambda lan, tun, key=None: lan)
    monkeypatch.setattr(bridge.subprocess, "run", lambda argv, **kw: argvs.append(argv) or subprocess.CompletedProcess(argv, 0, b'{"ok": true}\n', b""))

    class Conn:
        chunks = [b'{"from": "uds:/s.sock", "message": "hi"}\n', b""]

        def read(self) -> bytes:
            return self.chunks.pop(0)

        def close(self):
            pass

    bridge.relay_send(Conn())
    digest = hashlib.sha256(far_socket.encode("utf-8")).hexdigest()[:16]
    name_digest = hashlib.sha256(b"far").hexdigest()[:16]
    # sends[0]: a bare-ok reply is then reconciled by a `receipts` call, which comes second.
    sends = [argv for argv in argvs if "-G" not in argv]  # route lookup asks `ssh -G` first
    assert sends[0][-1] == f"send-session {expect} {digest} {name_digest} sid-far"


def test_roster_sync_unmirrors_a_vanished_far_session(sessions, monkeypatch: pytest.MonkeyPatch) -> None:
    roster = load("roster")
    killed = []
    monkeypatch.setattr(roster, "sessions_dir", lambda: str(sessions))
    monkeypatch.setattr(roster, "tree_kill", killed.append)
    (sessions / "55.json").write_text("{}")
    (sessions / "55.deadbeef.key").write_text("k")
    (sessions / "56.json").write_text("{}")
    bridges = {"/far/a.sock": FakeProc(55)}
    roster._ABSENT.clear()
    for _ in range(roster.ABSENT_POLLS_BEFORE_UNMIRROR):
        roster.sync(bridges, {}, None, lambda m: None)
    assert bridges == {} and killed == [55]
    assert sorted(p.name for p in sessions.iterdir()) == ["56.json"]


def test_roster_sync_keeps_a_live_peer_mirror_across_one_missed_poll_and_a_respawn(sessions, monkeypatch: pytest.MonkeyPatch) -> None:
    roster = load("roster")
    cfg, killed = _sync_setup(roster, sessions, monkeypatch)
    roster._ABSENT.clear()
    (sessions / "55.json").write_text("{}")  # a held mirror has its registry entry
    log = []
    bridges = {"/far/a.sock": FakeProc(55)}
    roster.sync(bridges, {}, cfg, log.append)  # far router/engine respawn: the row is missing for one poll
    assert list(bridges) == ["/far/a.sock"] and killed == []
    row = {"entry": {"pid": 9, "name": "agy-peer", "messagingSocketPath": "/far/a.sock"}, "key": "k"}
    roster.sync(bridges, {"/far/a.sock": row}, cfg, log.append)  # re-registered: the miss count restarts
    assert roster._ABSENT == {} and killed == []
    roster.sync(bridges, {}, cfg, log.append)
    assert killed == [] and "/far/a.sock" in bridges


def test_roster_sync_unmirrors_a_row_missing_past_the_grace_and_a_dead_bridge_at_once(sessions, monkeypatch: pytest.MonkeyPatch) -> None:
    roster = load("roster")
    cfg, killed = _sync_setup(roster, sessions, monkeypatch)
    roster._ABSENT.clear()
    bridges = {"/far/a.sock": FakeProc(55), "/far/b.sock": FakeProc(56, alive=False)}
    roster.sync(bridges, {}, cfg, lambda m: None)
    assert killed == [56] and list(bridges) == ["/far/a.sock"]
    roster.sync(bridges, {}, cfg, lambda m: None)
    assert killed == [56, 55] and bridges == {}


def _sync_setup(roster, sessions, monkeypatch):
    killed = []
    monkeypatch.setattr(roster, "sessions_dir", lambda: str(sessions))
    monkeypatch.setattr(roster, "tree_kill", killed.append)
    monkeypatch.setattr(roster, "proc_start", lambda p, platform=None: "1")
    cfg = roster.parse_args(["bridge.log", "--remote", "farbox", "--key", "k"])
    return cfg, killed


def _put_mirror(sessions, pid, name, sock, far_pid):
    path = sessions / f"{pid}.json"
    path.write_text(json.dumps({"pid": pid, "name": name, "farPid": far_pid, "unimatrixRemote": "farbox",
                                "unimatrixFarSocket": sock}))
    return path


def test_sync_repairs_far_pid_reuse_in_place_without_a_misroute(sessions, monkeypatch: pytest.MonkeyPatch) -> None:
    roster = load("roster")
    cfg, killed = _sync_setup(roster, sessions, monkeypatch)
    _put_mirror(sessions, 60, "far-c", FAR_SOCK, 7)
    lines = []
    row = {"entry": {"pid": 9, "name": "far-c", "messagingSocketPath": FAR_SOCK}, "key": "K"}
    roster.sync({FAR_SOCK: FakeProc(60)}, {FAR_SOCK: row}, cfg, lines.append)
    assert json.loads((sessions / "60.json").read_text())["farPid"] == 9
    assert killed == [] and not any("MISROUTE" in m for m in lines)


def test_sync_logs_misroute_and_unmirrors_a_mirror_whose_far_pid_is_not_its_rows(sessions, monkeypatch: pytest.MonkeyPatch) -> None:
    roster = load("roster")
    cfg, killed = _sync_setup(roster, sessions, monkeypatch)
    _put_mirror(sessions, 60, "far-c", FAR_SOCK, 7)
    monkeypatch.setattr(roster, "rename_live_mirror", lambda *a, **kw: None)
    lines = []
    bridges = {FAR_SOCK: FakeProc(60)}
    row = {"entry": {"pid": 9, "name": "far-c", "messagingSocketPath": FAR_SOCK}, "key": "K"}
    roster.sync(bridges, {FAR_SOCK: row}, cfg, lines.append)
    assert f"MISROUTE far-c {FAR_SOCK}" in lines
    assert killed == [60] and bridges == {}
    assert not (sessions / "60.json").exists()


def test_sync_unmirrors_a_misroute_marked_mirror_then_rebuilds_it_from_the_row(sessions, monkeypatch: pytest.MonkeyPatch) -> None:
    roster = load("roster")
    cfg, killed = _sync_setup(roster, sessions, monkeypatch)
    _put_mirror(sessions, 60, "far-c", FAR_SOCK, 9)
    (sessions / "60.misroute").write_text("{}")
    monkeypatch.setattr(roster, "rename_live_mirror", lambda *a, **kw: None)
    lines = []
    bridges = {FAR_SOCK: FakeProc(60)}
    row = {"entry": {"pid": 9, "name": "far-c", "messagingSocketPath": FAR_SOCK}, "key": "K"}
    roster.sync(bridges, {FAR_SOCK: row}, cfg, lines.append)
    assert f"MISROUTE far-c {FAR_SOCK}" in lines
    assert killed == [60] and bridges == {}
    assert not (sessions / "60.json").exists() and not (sessions / "60.misroute").exists()
    rebuilt = []
    monkeypatch.setattr(roster, "mirror", lambda r, c, s, scan: rebuilt.append(r) or FakeProc(61))
    roster.sync(bridges, {FAR_SOCK: row}, cfg, lines.append)
    assert rebuilt == [row] and bridges[FAR_SOCK].pid == 61


def test_sync_keeps_an_unmarked_mirror_whose_far_pid_matches(sessions, monkeypatch: pytest.MonkeyPatch) -> None:
    roster = load("roster")
    cfg, killed = _sync_setup(roster, sessions, monkeypatch)
    _put_mirror(sessions, 60, "far-c", FAR_SOCK, 9)
    monkeypatch.setattr(roster, "rename_live_mirror", lambda *a, **kw: None)
    lines = []
    bridges = {FAR_SOCK: FakeProc(60)}
    row = {"entry": {"pid": 9, "name": "far-c", "messagingSocketPath": FAR_SOCK}, "key": "K"}
    roster.sync(bridges, {FAR_SOCK: row}, cfg, lines.append)
    assert killed == [] and not any("MISROUTE" in m for m in lines)


def test_sync_logs_misroute_for_two_mirrors_sharing_one_session_name(sessions, monkeypatch: pytest.MonkeyPatch) -> None:
    roster = load("roster")
    cfg, killed = _sync_setup(roster, sessions, monkeypatch)
    sock_b = "/tmp/cc-socks/5555.sock"
    _put_mirror(sessions, 60, "group-em-ad", FAR_SOCK, 7)
    _put_mirror(sessions, 61, "group-em-ad", sock_b, 8)
    monkeypatch.setattr(roster, "rename_live_mirror", lambda *a, **kw: None)
    lines = []
    bridges = {FAR_SOCK: FakeProc(60), sock_b: FakeProc(61)}
    rows = {FAR_SOCK: {"entry": {"pid": 7, "name": "group-em-ad", "messagingSocketPath": FAR_SOCK}, "key": "K"},
            sock_b: {"entry": {"pid": 8, "name": "group-em-ad", "messagingSocketPath": sock_b}, "key": "K"}}
    roster.sync(bridges, rows, cfg, lines.append)
    assert f"MISROUTE group-em-ad {FAR_SOCK}" in lines and f"MISROUTE group-em-ad {sock_b}" in lines
    assert sorted(killed) == [60, 61] and bridges == {}


def test_sync_keeps_a_box_labelled_twin_of_a_bare_named_mirror(sessions, monkeypatch: pytest.MonkeyPatch) -> None:
    roster = load("roster")
    cfg, killed = _sync_setup(roster, sessions, monkeypatch)
    sock_b = "/tmp/cc-socks/5555.sock"
    _put_mirror(sessions, 60, "group-em-ad", FAR_SOCK, 7)
    _put_mirror(sessions, 61, "group-em-ad.farbox", sock_b, 8)
    monkeypatch.setattr(roster, "rename_live_mirror", lambda *a, **kw: None)
    lines = []
    bridges = {FAR_SOCK: FakeProc(60), sock_b: FakeProc(61)}
    rows = {FAR_SOCK: {"entry": {"pid": 7, "name": "group-em-ad", "messagingSocketPath": FAR_SOCK}, "key": "K"},
            sock_b: {"entry": {"pid": 8, "name": "group-em-ad", "messagingSocketPath": sock_b}, "key": "K"}}
    roster.sync(bridges, rows, cfg, lines.append)
    assert killed == [] and len(bridges) == 2 and not any("MISROUTE" in m for m in lines)


def test_roster_requires_remote() -> None:
    with pytest.raises(SystemExit):
        load("roster").parse_args(["log.txt"])


def test_mirror_all_selects_only_live_local_named_sessions(sessions, monkeypatch: pytest.MonkeyPatch) -> None:
    mirror_all = load("mirror-all")
    monkeypatch.setattr(mirror_all.R, "sessions_dir", lambda: str(sessions))
    monkeypatch.setattr(mirror_all.R, "pid_alive", lambda pid: pid != 3)

    def put(pid, **kw) -> None:
        (sessions / f"{pid}.json").write_text(json.dumps({"pid": pid, "messagingSocketPath": f"ep{pid}", **kw}))

    put(1, name="local-a")
    put(2, name="skipped")
    put(3, name="dead")
    put(4, name="mirror-of-far", macSocketPath=FAR_SOCK)
    put(5)
    put(6, name="../escape")
    put(8, name="pushed-by-far.farbox", unimatrixMirror=True, unimatrixMirrorName="pushed-by-far")
    put(9, name="reply-inbox", unimatrixMirror=True, unimatrixReplyInbox=True)
    (sessions / "7.json").write_text("not json")
    live = mirror_all.live_sessions({"skipped"})
    assert sorted(live) == ["local-a", "reply-inbox"]


def test_mirror_all_starts_client_with_deliver_endpoint_and_kills_it_on_exit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mirror_all = load("mirror-all")
    started, killed = [], []

    def fake_spawn(cmd) -> FakeProc:
        started.append(cmd)
        return FakeProc(900 + len(started))

    monkeypatch.setattr(mirror_all.R, "spawn", fake_spawn)
    monkeypatch.setattr(mirror_all.R, "tree_kill", killed.append)
    monkeypatch.setitem(mirror_all._STATE, "mux_off", True)  # pins the per-name fallback client
    cfg = mirror_all.parse_args([str(tmp_path / "m.log"), "--remote", "farbox", "--key", "k"])
    clients = {}
    live = {"local-a": {"pid": 11, "name": "local-a", "messagingSocketPath": "ep11"}}
    mirror_all.sync(clients, live, cfg, lambda m: None)
    cmd = started[0]
    assert cmd[2:4] == ["11", "local-a"] and cmd[5] == "ep11" and cmd[-4:] == ["--remote", "farbox", "--key", "k"]
    mirror_all.sync(clients, live, cfg, lambda m: None)
    assert len(started) == 1
    for _ in range(mirror_all.ABSENT_POLLS_BEFORE_UNMIRROR):
        mirror_all.sync(clients, {}, cfg, lambda m: None)
    assert clients == {} and killed == [901]


def test_mirror_all_keeps_a_client_across_one_missed_poll_of_its_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mirror_all = load("mirror-all")
    started, killed = [], []

    def fake_spawn(cmd) -> FakeProc:
        started.append(cmd)
        return FakeProc(900 + len(started))

    monkeypatch.setattr(mirror_all.R, "spawn", fake_spawn)
    monkeypatch.setattr(mirror_all.R, "tree_kill", killed.append)
    cfg = mirror_all.parse_args([str(tmp_path / "m.log"), "--remote", "farbox", "--key", "k"])
    clients = {}
    live = {"agy-peer": {"pid": 11, "messagingSocketPath": "ep11"}}
    mirror_all.sync(clients, live, cfg, lambda m: None)
    mirror_all.sync(clients, {}, cfg, lambda m: None)  # router/engine respawn: one poll without the session
    assert killed == [] and list(clients) == ["agy-peer"]
    mirror_all.sync(clients, live, cfg, lambda m: None)  # same pid back: no redial, miss count restarts
    assert len(started) == 1 and mirror_all._STATE["absent"] == {}
    mirror_all.sync(clients, {}, cfg, lambda m: None)
    mirror_all.sync(clients, {}, cfg, lambda m: None)
    assert killed == [901] and clients == {}


def test_mirror_all_restarts_a_client_whose_session_pid_changed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mirror_all = load("mirror-all")
    killed, n = [], [0]

    def fake_spawn(cmd) -> FakeProc:
        n[0] += 1
        return FakeProc(700 + n[0])

    monkeypatch.setattr(mirror_all.R, "spawn", fake_spawn)
    monkeypatch.setattr(mirror_all.R, "tree_kill", killed.append)
    monkeypatch.setitem(mirror_all._STATE, "mux_off", True)  # pins the per-name fallback client
    cfg = mirror_all.parse_args([str(tmp_path / "m.log"), "--remote", "farbox"])
    clients = {}
    mirror_all.sync(clients, {"a": {"pid": 1, "messagingSocketPath": "e"}}, cfg, lambda m: None)
    mirror_all.sync(clients, {"a": {"pid": 2, "messagingSocketPath": "e"}}, cfg, lambda m: None)
    assert killed == [701] and clients["a"][0] == 2


def _two_box_side(tmp_path, monkeypatch, me, far, mux_off):
    """One side of a two-box fixture: (module, cfg, spawned commands) with hostname `me` dialling `far`."""
    mirror_all = load("mirror-all")
    started = []

    def fake_spawn(cmd) -> FakeProc:
        started.append(cmd)
        return FakeProc(800 + len(started))

    monkeypatch.setattr(mirror_all.R, "spawn", fake_spawn)
    monkeypatch.setattr(mirror_all.R, "tree_kill", lambda pid: None)
    monkeypatch.setattr(socket, "gethostname", lambda: me)
    monkeypatch.setitem(mirror_all._STATE, "mux_off", mux_off)
    monkeypatch.setattr(mirror_all.sys, "platform", "darwin")  # owner dedup is a two-inbox-host rule
    cfg = mirror_all.parse_args([str(tmp_path / f"{me}.log"), "--remote", far, "--key", "k"])
    return mirror_all, cfg, started


LIVE = {"a": {"pid": 11, "name": "a", "messagingSocketPath": "ep11"}}


@pytest.mark.parametrize("mux_off", [False, True], ids=["mux", "per-name"])
def test_a_link_opened_from_both_sides_starts_exactly_one_mirror_on_the_owner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mux_off) -> None:
    lower, lower_cfg, lower_started = _two_box_side(tmp_path, monkeypatch, "alpha", "zulu", mux_off)
    lower.sync({}, LIVE, lower_cfg, lambda m: None)
    higher, higher_cfg, higher_started = _two_box_side(tmp_path, monkeypatch, "zulu", "alpha", mux_off)
    higher.sync({}, LIVE, higher_cfg, lambda m: None)
    assert len(lower_started) == 1 and higher_started == []


@pytest.mark.parametrize("mux_off", [False, True], ids=["mux", "per-name"])
def test_the_owner_starts_its_mirror_though_the_far_side_never_syncs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mux_off) -> None:
    owner, cfg, started = _two_box_side(tmp_path, monkeypatch, "alpha", "zulu", mux_off)
    owner.sync({}, LIVE, cfg, lambda m: None)
    assert len(started) == 1


def test_the_non_owner_alone_starts_no_mirror_and_says_who_owns_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    side, cfg, started = _two_box_side(tmp_path, monkeypatch, "zulu", "alpha", False)
    said = []
    clients = {}
    side.sync(clients, LIVE, cfg, said.append)
    side.sync(clients, LIVE, cfg, said.append)
    assert started == [] and clients == {}
    assert said == ["alpha owns the zulu/alpha mirror; this side starts none"]


def test_a_windows_non_owner_still_mirrors_because_it_hosts_no_inboxes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    side, cfg, started = _two_box_side(tmp_path, monkeypatch, "zulu", "alpha", False)
    monkeypatch.setattr(side.sys, "platform", "win32")
    side.sync({}, LIVE, cfg, lambda m: None)
    assert len(started) == 1


def test_owner_is_decided_on_box_ids_not_alias_spelling(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    side, cfg, started = _two_box_side(tmp_path, monkeypatch, "Zulu.local", "u@Alpha-LAN.local", False)
    side.sync({}, LIVE, cfg, lambda m: None)
    assert started == []
    side, cfg, started = _two_box_side(tmp_path, monkeypatch, "Alpha.local", "u@zulu-lan.local", False)
    side.sync({}, LIVE, cfg, lambda m: None)
    assert len(started) == 1


def test_reshape_repoints_entry_key_and_stops_the_old_bridge(sessions, monkeypatch: pytest.MonkeyPatch) -> None:
    reshape = load("reshape")
    R = reshape.R
    ep = "\\\\.\\pipe\\LOCAL\\cc-msg-" + "b" * 32
    killed, cmds = [], []
    monkeypatch.setattr(R, "sessions_dir", lambda: str(sessions))
    monkeypatch.setattr(R, "tree_kill", killed.append)
    monkeypatch.setattr(R, "spawn", lambda cmd: cmds.append(cmd) or FakeProc(8080))
    monkeypatch.setattr(R, "proc_start", lambda pid, platform=None: "132111")
    monkeypatch.setattr(R, "local_endpoint", lambda sock, platform=None: ep)
    monkeypatch.setattr(R, "key_name", lambda pid, e, platform=None: f"{pid}.newhash.key")
    monkeypatch.setattr(reshape.sys, "platform", "win32")
    (sessions / "50.json").write_text(json.dumps({"pid": 50, "name": "far-1", "macSocketPath": FAR_SOCK,
                                                  "messagingSocketPath": "old-readable-name"}))
    (sessions / "50.oldhash.key").write_text("KEY")
    cfg = reshape.parse_args(["50", "b.log", "--return-port", "18991", "--inbox", "inbox-ep",
                              "--remote", "farbox", "--key", "k"])
    out = reshape.reshape(cfg, settle_seconds=0)
    assert killed == [50] and "50 -> 8080" in out
    assert cmds[0][2:5] == [ep, "relay", "b.log"] and cmds[0][5:7] == ["18991", "inbox-ep"]
    entry = json.loads((sessions / "8080.json").read_text())
    assert entry["pid"] == 8080 and entry["procStart"] == "132111" and entry["messagingSocketPath"] == ep
    credentials = json.loads((sessions / "8080.newhash.key").read_text())
    assert re.fullmatch(r"[0-9a-f]{32}", credentials["peerToken"])
    assert credentials["procStartFt"] == entry["procStart"]
    assert credentials["pidDomain"] == entry["pidDomain"]
    assert sorted(p.name for p in sessions.iterdir()) == ["8080.json", "8080.newhash.key"]


def test_reshape_refuses_before_killing_anything(sessions, monkeypatch: pytest.MonkeyPatch) -> None:
    reshape = load("reshape")
    killed = []
    monkeypatch.setattr(reshape.R, "sessions_dir", lambda: str(sessions))
    monkeypatch.setattr(reshape.R, "tree_kill", killed.append)
    (sessions / "50.json").write_text(json.dumps({"pid": 50, "macSocketPath": FAR_SOCK}))
    cfg = reshape.parse_args(["50", "b.log", "--remote", "farbox"])
    with pytest.raises(SystemExit, match="key file"):
        reshape.reshape(cfg, settle_seconds=0)
    (sessions / "50.json").write_text(json.dumps({"pid": 50}))
    with pytest.raises(SystemExit, match="not a mirror"):
        reshape.reshape(cfg, settle_seconds=0)
    assert killed == []


def test_reshape_return_leg_flags_go_together() -> None:
    with pytest.raises(SystemExit):
        load("reshape").parse_args(["50", "b.log", "--return-port", "1", "--remote", "farbox"])


@pytest.mark.parametrize("name", NAMES)
def test_scripts_have_no_top_level_win32_import_or_powershell(name) -> None:
    src = (BIN / f"unimatrix-{name}.py").read_text(encoding="utf-8")
    assert not [l for l in src.splitlines() if re.match(r"(import|from)\s+(pywintypes|win32)", l)]
    assert "powershell" not in src.lower()
    # .ps1 twins are generated python-direct launchers (test_bin_launcher_parity
    # requires them); a hand-written PowerShell implementation is the violation.
    handwritten = [p.name for p in BIN.glob("unimatrix-*.ps1")
                   if "Generated by coordinator/bin/gen-launcher-shim.py" not in p.read_text(encoding="utf-8")]
    assert not handwritten


IPV4 = re.compile(r"\b\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\b")
USER_AT_HOST = re.compile(r"\b[A-Za-z0-9_.-]+@[A-Za-z0-9][A-Za-z0-9.-]*\b")


@pytest.mark.parametrize("name", NAMES)
def test_no_ip_literal_or_user_at_host(name) -> None:
    src = (BIN / f"unimatrix-{name}.py").read_text(encoding="utf-8")
    assert IPV4.findall(src) == []
    assert USER_AT_HOST.findall(src) == []


def test_publish_targets_ship_every_unimatrix_script_and_test() -> None:
    targets = REPO / "setup" / "publish-targets.portable"
    if not targets.exists():
        pytest.skip("publish targets are not part of the released plugin")
    row = next((l for l in targets.read_text(encoding="utf-8").splitlines()
                if l.startswith("agent-klabauter-coordinator-bin|mirror|")), None)
    if row is None:
        pytest.skip("publish-targets.portable has no agent-klabauter-coordinator-bin|mirror row")
    listed = row.split("|")[-1].split(",")
    assert not [e for e in listed if e.startswith("!") and "unimatrix" in e]
    for p in BIN.glob("unimatrix-*.py"):
        assert p.name in listed, p.name


def test_roster_failure_names_the_ssh_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    roster = load("roster")
    monkeypatch.setattr(roster, "_is_win", lambda platform=None: False)
    monkeypatch.setattr(roster, "mux_options", lambda remote, key=None: [])
    monkeypatch.setattr(roster, "lan_reachable", lambda alias: True)
    monkeypatch.setattr(roster.subprocess, "run", lambda argv, **kw: subprocess.CompletedProcess(
        argv, 255, b"", b"debug\nssh: connect to host lan port 22: Operation timed out\n"))
    with pytest.raises(OSError, match=r"rc=255: ssh: connect to host lan port 22: Operation timed out"):
        roster.fetch_roster("lan", "k", None)


class _StopLoop(Exception):
    pass


def _main_harness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, killed: list):
    """The mirror-all module with settings home, router, sessions and signals stubbed; sync parks one client."""
    mirror = load("mirror-all")
    roster = mirror._roster()
    home = tmp_path / "home"
    (home / "unimatrix").mkdir(parents=True)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    monkeypatch.setattr(signal, "signal", lambda *a, **k: None)
    monkeypatch.setattr(mirror, "ensure_router", lambda say: False)
    monkeypatch.setattr(mirror, "live_sessions", lambda skip: {})
    monkeypatch.setattr(mirror, "boot_prune", lambda *a, **k: None)
    monkeypatch.setattr(roster, "tree_kill", killed.append)
    calls = []

    def sync(clients, live, cfg, say) -> None:
        calls.append(1)
        clients["s"] = (1, FakeProc(4321))

    monkeypatch.setattr(mirror, "sync", sync)
    return mirror, roster, home, calls


def _run_main(mirror, tmp_path: Path):
    log = tmp_path / "sup.log"
    mirror.main([str(log), "--remote", "farbox", "--key", "k"])
    return log.read_text(encoding="utf-8")


def test_a_stop_request_ends_the_loop_after_one_pass_and_reaps_only_its_own_clients(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    killed: list = []
    mirror, roster, home, calls = _main_harness(tmp_path, monkeypatch, killed)
    own = roster.proc_start(os.getpid())
    real_sync = mirror.sync

    def sync_then_request(clients, live, cfg, say) -> None:
        real_sync(clients, live, cfg, say)
        roster.request_stop(os.getpid(), own, "inbox", "farbox")

    monkeypatch.setattr(mirror, "sync", sync_then_request)
    text = _run_main(mirror, tmp_path)
    assert calls == [1] and "STOPPED-BY-REQUEST" in text
    assert killed == [4321]  # its own client's pid, nothing else
    assert not (home / "unimatrix" / f"stop-{os.getpid()}.json").exists()
    assert not (home / "unimatrix" / f"supervisor-{os.getpid()}.json").exists()


def test_a_stop_request_already_pending_stops_before_any_sync(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    killed: list = []
    mirror, roster, home, calls = _main_harness(tmp_path, monkeypatch, killed)
    own = roster.proc_start(os.getpid())
    real_stamp = roster.stamp_supervisor

    def stamp_then_request(remote, role=None) -> None:
        real_stamp(remote, role)
        assert json.loads((home / "unimatrix" / f"supervisor-{os.getpid()}.json").read_text(encoding="utf-8"))["role"] == "inbox"
        roster.request_stop(os.getpid(), own, "inbox", remote)

    monkeypatch.setattr(roster, "stamp_supervisor", stamp_then_request)
    assert "STOPPED-BY-REQUEST" in _run_main(mirror, tmp_path)
    assert calls == [] and killed == []


def test_a_request_for_another_procstart_is_ignored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    killed: list = []
    mirror, roster, home, calls = _main_harness(tmp_path, monkeypatch, killed)
    roster.request_stop(os.getpid(), "some other process life", "inbox", "farbox")

    def sync(clients, live, cfg, say) -> None:
        calls.append(1)
        if len(calls) == 3:
            raise _StopLoop

    monkeypatch.setattr(mirror, "sync", sync)
    monkeypatch.setattr(roster, "wait_or_stop", lambda seconds, own, sleep=None: roster.stop_requested(own))
    with pytest.raises(_StopLoop):
        _run_main(mirror, tmp_path)
    assert len(calls) == 3
    assert (home / "unimatrix" / f"stop-{os.getpid()}.json").exists()


def test_fetch_roster_retries_one_transient_stall_but_not_a_persistent_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    roster = load("roster")
    monkeypatch.setattr(roster, "_is_win", lambda platform=None: False)
    monkeypatch.setattr(roster, "mux_options", lambda remote, key=None: [])
    monkeypatch.setattr(roster, "lan_reachable", lambda alias: True)
    calls = []

    def far_answers(dial):
        def run(argv, **kw) -> "CompletedProcess[bytes]":
            if argv[1] == "-G":  # the route, asked only while no earlier dial left an answer
                return subprocess.CompletedProcess(argv, 0, b"hostname lan\n", b"")
            calls.append(argv)
            return dial(argv)

        monkeypatch.setattr(roster.subprocess, "run", run)

    def flaky(argv) -> "CompletedProcess[bytes]":
        if len(calls) == 1:
            raise subprocess.TimeoutExpired(argv, 20)
        return subprocess.CompletedProcess(argv, 0, b'{"entry": {}}\n', b"")

    far_answers(flaky)
    assert roster.fetch_roster("lan", "k", None) == [{"entry": {}}]
    assert len(calls) == 2 and f"ConnectTimeout={roster.ROSTER_CONNECT_TIMEOUT_SECONDS}" in calls[0] and "ServerAliveInterval=5" in calls[0]

    calls.clear()
    far_answers(lambda argv: subprocess.CompletedProcess(
        argv, 255, b"", b"ssh: connect to host lan port 22: Operation timed out\n"))
    with pytest.raises(OSError, match="rc=255"):
        roster.fetch_roster("lan", "k", None)
    assert len(calls) == 2


def _router_harness(tmp_path, monkeypatch, answers):
    mirror_all = load("mirror-all")
    started = []
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    monkeypatch.delenv("UNIMATRIX_ROUTER_SUPERVISION", raising=False)
    monkeypatch.setattr(mirror_all, "router_answers", lambda ctl: answers())
    monkeypatch.setattr(mirror_all.R, "spawn", lambda cmd, **kw: started.append(cmd) or FakeProc(555))
    monkeypatch.setattr(mirror_all, "kickstart_router_agent", lambda say: False)
    return mirror_all, started


@pytest.mark.skipif(sys.platform == "win32", reason="router supervision is POSIX-only")
def test_ensure_router_defers_to_launchd_when_the_login_agent_is_loaded(tmp_path, monkeypatch):
    seen = iter([False, True])
    mirror_all, started = _router_harness(tmp_path, monkeypatch, lambda: next(seen))
    kicked = []
    monkeypatch.setattr(mirror_all, "kickstart_router_agent", lambda say: kicked.append(1) or True)
    assert mirror_all.ensure_router(lambda m: None) is True
    assert kicked == [1] and started == []


def test_kickstart_router_agent_is_false_off_darwin(monkeypatch):
    mirror_all = load("mirror-all")
    monkeypatch.setattr(mirror_all.sys, "platform", "linux")
    assert mirror_all.kickstart_router_agent(lambda m: None) is False


@pytest.mark.skipif(sys.platform == "win32", reason="router supervision is POSIX-only")
def test_ensure_router_spawns_a_silent_router_detached_and_leaves_an_answering_one(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = iter([False, True])
    mirror_all, started = _router_harness(tmp_path, monkeypatch, lambda: next(seen))
    assert mirror_all.ensure_router(lambda m: None) is True
    assert len(started) == 1 and started[0][1].endswith("unimatrix-peer-router.py")
    mirror_all, started = _router_harness(tmp_path, monkeypatch, lambda: True)
    assert mirror_all.ensure_router(lambda m: None) is False and started == []


@pytest.mark.skipif(sys.platform == "win32", reason="router supervision is POSIX-only")
def test_ensure_router_defers_to_a_supervisor_holding_the_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import fcntl
    mirror_all, started = _router_harness(tmp_path, monkeypatch, lambda: False)
    lock_dir = tmp_path / "unimatrix" / "router"
    lock_dir.mkdir(parents=True)
    with open(lock_dir / "supervisor.lock", "a", encoding="utf-8") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert mirror_all.ensure_router(lambda m: None) is False
    assert started == []


def test_ensure_router_is_supervised_on_win32(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = iter([False, True])
    mirror_all, started = _router_harness(tmp_path, monkeypatch, lambda: next(seen))
    transport = mirror_all._router_module()._transport()
    monkeypatch.setattr(transport, "lock_file", lambda file: True)
    monkeypatch.setattr(transport, "unlock_file", lambda file: None)
    monkeypatch.setattr(mirror_all.sys, "platform", "win32")
    assert mirror_all.ensure_router(lambda m: None) is True and len(started) == 1


def test_ensure_router_waits_for_a_draining_routers_lifetime_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mirror_all, started = _router_harness(tmp_path, monkeypatch, lambda: False)
    lock_dir = tmp_path / "unimatrix" / "router"
    lock_dir.mkdir(parents=True)
    transport = mirror_all._router_module()._transport()
    with (lock_dir / "router.lock").open("a+b") as held:
        assert transport.lock_file(held)
        try:
            assert mirror_all.ensure_router(lambda m: None) is False
        finally:
            transport.unlock_file(held)
    assert started == []


class ExitedProc:
    def __init__(self, pid, rc) -> None:
        self.pid = pid
        self.rc = rc

    def poll(self):
        return self.rc


def _sync_rig(tmp_path, monkeypatch, rcs):
    mirror_all = load("mirror-all")
    started, clock = [], [1000.0]

    def fake_spawn(cmd) -> ExitedProc:
        started.append(cmd)
        return ExitedProc(800 + len(started), rcs[min(len(started) - 1, len(rcs) - 1)])

    monkeypatch.setattr(mirror_all.R, "spawn", fake_spawn)
    monkeypatch.setattr(mirror_all.R, "tree_kill", lambda pid: None)
    monkeypatch.setitem(mirror_all._STATE, "mux_off", True)  # pins the per-name fallback client
    monkeypatch.setattr(mirror_all, "_now", lambda: clock[0])
    cfg = mirror_all.parse_args([str(tmp_path / "m.log"), "--remote", "farbox", "--key", "k"])
    return mirror_all, started, clock, cfg


def test_unsupported_host_exit_marks_the_remote_and_is_never_redialed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mirror_all, started, clock, cfg = _sync_rig(tmp_path, monkeypatch, [3])
    live = {"a": {"pid": 1, "messagingSocketPath": "e"}, "b": {"pid": 2, "messagingSocketPath": "e"}}
    clients = {}
    mirror_all.sync(clients, live, cfg, lambda m: None)
    first = len(started)
    for _ in range(3):
        clock[0] += 10000
        mirror_all.sync(clients, live, cfg, lambda m: None)
    assert first == 2 and len(started) == 2 and mirror_all._STATE["unsupported"]


def test_other_exit_waits_a_doubling_capped_backoff_before_respawn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mirror_all, started, clock, cfg = _sync_rig(tmp_path, monkeypatch, [255])
    live = {"a": {"pid": 1, "messagingSocketPath": "e"}}
    clients = {}
    mirror_all.sync(clients, live, cfg, lambda m: None)
    assert len(started) == 1
    mirror_all.sync(clients, live, cfg, lambda m: None)  # death seen, 30s wait starts
    clock[0] += 29
    mirror_all.sync(clients, live, cfg, lambda m: None)
    assert len(started) == 1
    clock[0] += 2
    mirror_all.sync(clients, live, cfg, lambda m: None)
    assert len(started) == 2 and not mirror_all._STATE["unsupported"]
    mirror_all.sync(clients, live, cfg, lambda m: None)  # second death: 60s
    clock[0] += 59
    mirror_all.sync(clients, live, cfg, lambda m: None)
    assert len(started) == 2
    clock[0] += 2
    mirror_all.sync(clients, live, cfg, lambda m: None)
    assert len(started) == 3
    assert [mirror_all.backoff_seconds(n) for n in (0, 1, 4, 5, 9)] == [30, 60, 480, 600, 600]


def test_a_client_refused_by_the_far_owner_parks_at_the_cap_and_other_exits_do_not(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mirror_all, started, clock, cfg = _sync_rig(tmp_path, monkeypatch, [1])
    live = {"a": {"pid": 1, "messagingSocketPath": "e"}, "b": {"pid": 2, "messagingSocketPath": "e"}}
    (tmp_path / "unimatrix-inbox-a.log").write_text("far: name a belongs to a live local session\n", encoding="utf-8")
    (tmp_path / "unimatrix-inbox-b.log").write_text("ssh: connection reset\n", encoding="utf-8")
    clients = {}
    mirror_all.sync(clients, live, cfg, lambda m: None)
    mirror_all.sync(clients, live, cfg, lambda m: None)
    assert mirror_all._STATE["fails"] == {"b": 1}
    clock[0] += 31
    mirror_all.sync(clients, live, cfg, lambda m: None)
    dials = lambda n: sum(1 for c in started if c[3] == n)
    assert (dials("a"), dials("b")) == (1, 2)  # b redialed after 30s, a stays parked
    clock[0] += mirror_all.BACKOFF_CAP_SECONDS
    mirror_all.sync(clients, live, cfg, lambda m: None)
    assert dials("a") == 2


def test_a_client_that_stayed_up_stable_seconds_resets_the_backoff(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mirror_all, started, clock, cfg = _sync_rig(tmp_path, monkeypatch, [255])
    live = {"a": {"pid": 1, "messagingSocketPath": "e"}}
    clients = {}
    mirror_all.sync(clients, live, cfg, lambda m: None)
    mirror_all.sync(clients, live, cfg, lambda m: None)
    assert mirror_all._STATE["fails"] == {"a": 1}
    clients["a"] = (1, FakeProc(5))
    mirror_all.sync(clients, live, cfg, lambda m: None)
    assert mirror_all._STATE["fails"] == {"a": 1}
    clock[0] += mirror_all.STABLE_SECONDS
    mirror_all.sync(clients, live, cfg, lambda m: None)
    assert mirror_all._STATE["fails"] == {}


def test_relay_inbox_exits_3_on_a_pipe_host_and_the_code_matches_the_supervisor(monkeypatch) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO('{}\n\n'))
    relay = importlib.util.module_from_spec(importlib.util.spec_from_file_location("unimatrix_relay_c4", BIN / "unimatrix-relay.py"))
    relay.__spec__.loader.exec_module(relay)
    assert relay.UNSUPPORTED_HOST_RC == 3 == load("mirror-all").UNSUPPORTED_HOST_RC
    relay.endpoint_kind = lambda: "pipe"
    relay.pipe_host_ready = lambda: False  # a pipe host that cannot serve, on every machine
    with pytest.raises(SystemExit) as e:
        relay.inbox("x")
    assert e.value.code == 3


def test_remote_ip_retries_a_failed_lookup_and_refreshes_a_stale_hit(monkeypatch: pytest.MonkeyPatch) -> None:
    roster = load("roster")
    clock = [1000.0]
    monkeypatch.setattr(roster.time, "monotonic", lambda: clock[0])
    assert roster.remote_ip("u@flaky") == ""
    clock[0] += 5
    FAKE_DNS["flaky"] = "10.9.0.7"
    try:
        assert roster.remote_ip("u@flaky") == ""
        clock[0] += roster.REMOTE_IP_FAIL_TTL_S
        assert roster.remote_ip("u@flaky") == "10.9.0.7"
        FAKE_DNS["flaky"] = "10.9.0.8"
        assert roster.remote_ip("u@flaky") == "10.9.0.7"
        clock[0] += roster.REMOTE_IP_TTL_S
        assert roster.remote_ip("u@flaky") == "10.9.0.8"
    finally:
        FAKE_DNS.pop("flaky", None)


def test_stable_remote_tries_at_most_the_capped_addresses_then_dot_local() -> None:
    roster = load("roster")
    tried = []

    class Sock:
        def close(self):
            pass

    listed = ", ".join(f"192.0.2.{i}" for i in range(1, 9))
    got = roster.stable_remote("box", reachable=lambda a: False, fields=lambda a: {"user": "kim", "port": "22"},
                               connect=lambda ep, timeout: Sock(), read_key=lambda k: listed,
                               verify=lambda t: tried.append(t) or ("unreachable", ""), tcp=lambda a: True)
    assert got == "kim@box.local"
    assert len(tried) == roster.FAR_ADDRESSES_TRIED


def test_alias_identity_takes_a_pinned_per_box_key_and_refuses_stock_or_missing(tmp_path: Path) -> None:
    roster = load("roster")
    pinned = tmp_path / "unimatrix-zero-box"
    pinned.write_text("k")
    stock = tmp_path / "id_ed25519"
    stock.write_text("k")
    assert roster.alias_identity("kim@box", lambda a: {"identityfile": str(pinned)}) == str(pinned)
    assert roster.alias_identity("kim@box", lambda a: {"identityfile": str(stock)}) is None
    assert roster.alias_identity("kim@box", lambda a: {"identityfile": str(tmp_path / "absent")}) is None
    assert roster.alias_identity("kim@box", lambda a: {}) is None


def test_stable_remote_verifies_listed_addresses_with_the_alias_key_not_the_shared_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    roster = load("roster")
    pinned = tmp_path / "unimatrix-zero-box"
    pinned.write_text("k")
    monkeypatch.setattr(roster, "default_key", lambda: pytest.fail("shared default key used"))

    class Sock:
        def close(self):
            pass

    got = roster.stable_remote(
        "kim@box", reachable=lambda a: False, fields=lambda a: {"port": "22", "identityfile": str(pinned)},
        connect=lambda ep, timeout: Sock(), read_key=lambda k: "192.0.2.7", tcp=lambda a: False)
    assert got == "kim@box.local"


def test_linux_pid_domain_carries_machine_id_and_pid_namespace_like_the_harness() -> None:
    roster = load("roster")
    files = {"/etc/machine-id": "93151647abcd\n", "/proc/self/ns/pid": "pid:[4026531836]"}
    assert roster.linux_pid_domain(read=files.__getitem__) == "linux:93151647abcd:pid:[4026531836]"


def test_linux_pid_domain_falls_back_to_the_bare_label_when_unreadable() -> None:
    roster = load("roster")
    def gone(path):
        raise FileNotFoundError(path)
    assert roster.linux_pid_domain(read=gone) == "linux"


def test_pid_domain_on_this_linux_host_is_the_harness_form(monkeypatch) -> None:
    roster = load("roster")
    monkeypatch.setattr(roster.sys, "platform", "linux")
    monkeypatch.setattr(roster, "linux_pid_domain", lambda read=None: "linux:mid:pid:[1]")
    assert roster.pid_domain() == "linux:mid:pid:[1]"


class _Cfg:
    remote = "farbox"
    key = "k"
    tunnel_remote = None

    def __init__(self, tmp_path: Path) -> None:
        self.log = str(tmp_path / "mirror.log")


def _pipe_mirror_all(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caps, rows, far_name="aaa-far"):
    """A fresh mirror-all whose far relay answers `caps` and whose far roster is `rows`; this box is a non-owner Mac."""
    mirror_all = load("mirror-all")
    monkeypatch.setattr(socket, "gethostname", lambda: "zzz-mac")
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(mirror_all, "_far_capabilities_probe", lambda cfg: caps)
    monkeypatch.setattr(mirror_all, "_far_roster_rows", lambda cfg: rows)
    monkeypatch.setattr(mirror_all._box_mux_module(), "box_of", lambda name: far_name if name == "farbox" else "zzz-mac")
    return mirror_all


WIN_ROW = [{"entry": {"pidDomain": "win32:box"}}]
MAC_ROW = [{"entry": {"pidDomain": "linux:abc"}}]


def test_a_far_windows_owner_advertising_inbox_pipe_does_not_make_this_side_defer(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    mirror_all = _pipe_mirror_all(monkeypatch, tmp_path, ["capabilities", "inbox-pipe"], WIN_ROW)
    said: list = []
    assert mirror_all.far_owns_mirror(_Cfg(tmp_path), said.append) is False
    assert any("inbox-pipe" in m for m in said)


def test_a_far_windows_owner_lacking_inbox_pipe_still_owns_the_mirror(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    mirror_all = _pipe_mirror_all(monkeypatch, tmp_path, ["capabilities"], WIN_ROW)
    assert mirror_all.far_owns_mirror(_Cfg(tmp_path), lambda m: None) is True


def test_a_far_non_windows_owner_still_owns_the_mirror_whatever_it_advertises(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    mirror_all = _pipe_mirror_all(monkeypatch, tmp_path, ["capabilities", "inbox-pipe"], MAC_ROW)
    assert mirror_all.far_owns_mirror(_Cfg(tmp_path), lambda m: None) is True


def _mux_exits(mirror_all, cfg, tmp_path: Path, rc: int):
    class Dead:
        pid = 5

        def poll(self):
            return rc

    m = {"proc": Dead(), "fails": 0, "retry_at": None, "up_since": 0, "names": {}}
    said: list = []
    fell_back = mirror_all._mux_reap(m, {}, {"n": {"pid": 1}}, cfg, str(tmp_path), said.append)
    return fell_back, said, m


def test_a_far_box_answering_inbox_pipe_gets_its_mux_client_retried_not_latched(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    mirror_all = _pipe_mirror_all(monkeypatch, tmp_path, ["capabilities", "inbox-pipe"], WIN_ROW)
    _, said, m = _mux_exits(mirror_all, _Cfg(tmp_path), tmp_path, mirror_all.UNSUPPORTED_HOST_RC)
    assert mirror_all._STATE["unsupported"] is False
    assert m["retry_at"] is not None and m["fails"] == 1
    assert any("advertises inbox-pipe" in x for x in said)


def test_a_far_box_without_inbox_pipe_latches_unsupported_and_says_the_skew(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    mirror_all = _pipe_mirror_all(monkeypatch, tmp_path, ["capabilities"], WIN_ROW)
    _, said, _m = _mux_exits(mirror_all, _Cfg(tmp_path), tmp_path, mirror_all.UNSUPPORTED_HOST_RC)
    assert mirror_all._STATE["unsupported"] is True
    assert any("far relay lacks inbox-pipe" in x for x in said)


def test_an_unreadable_capabilities_answer_keeps_todays_latch(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    mirror_all = _pipe_mirror_all(monkeypatch, tmp_path, None, WIN_ROW)
    _mux_exits(mirror_all, _Cfg(tmp_path), tmp_path, mirror_all.UNSUPPORTED_HOST_RC)
    assert mirror_all._STATE["unsupported"] is True


def test_the_far_capabilities_are_probed_once_per_supervisor_life(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    mirror_all = _pipe_mirror_all(monkeypatch, tmp_path, None, WIN_ROW)
    calls: list = []
    monkeypatch.setattr(mirror_all, "_far_capabilities_probe", lambda cfg: calls.append(1) or ["inbox-pipe"])
    cfg = _Cfg(tmp_path)
    assert mirror_all.far_skew(cfg) == "" and mirror_all.far_skew(cfg) == ""
    assert len(calls) == 1


def test_the_far_capabilities_probe_reads_the_relay_reply(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    mirror_all = load("mirror-all")
    reply = json.dumps({"ok": True, "capabilities": ["inbox-pipe"]}).encode()
    monkeypatch.setattr(mirror_all, "_send_stale_mark", lambda cfg, command: subprocess.CompletedProcess([command], 0, reply, b""))
    assert mirror_all._far_capabilities_probe(_Cfg(tmp_path)) == ["inbox-pipe"]
    monkeypatch.setattr(mirror_all, "_send_stale_mark", lambda cfg, command: subprocess.CompletedProcess([command], 2, b"usage: roster", b""))
    assert mirror_all._far_capabilities_probe(_Cfg(tmp_path)) is None
