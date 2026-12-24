"""Codex threads sharing one app-server pid are advertised ready and deliverable, not stale.

Falsifier: three codex peer rows record the same app-server `codexPid`, whose writer lock on every thread is held by
that daemon (argv/lock-survey seams faked). Drives the real `harness_registry._ready_codex_targets` and the real
Router.peer_stale.
"""
import json
import socket
from pathlib import Path

import pytest

from coordinator_core.session import harness_registry

DAEMON_PID = 424242
DAEMON_START = "daemon-start-1"
THREADS = [f"01a23c2e-0000-7000-8000-00000000000{i}" for i in range(3)]
NAMES = {t: f"proj-codex-machine-a-{3084 + i}" for i, t in enumerate(THREADS)}


def _row(thread, host):
    return {"name": NAMES[thread], "vendor": "codex", "provider": "codex", "target": thread,
            "session_id": thread, "schema_version": 1, "address_version": 1, "box": host,
            "codexPid": DAEMON_PID, "codexProcStart": DAEMON_START}


@pytest.fixture
def shared_server(tmp_path, monkeypatch):
    router = harness_registry._unimatrix_router_module()
    proc = router._liveness()
    host = socket.gethostname()
    peers_file = tmp_path / "peers.json"
    peers_file.write_text(json.dumps({"peers": [_row(t, host) for t in THREADS]}), encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setattr(router, "codex_thread_metadata", lambda _, ids: {i: {"source": "cli"} for i in ids})
    monkeypatch.setattr(proc, "pid_alive", lambda pid: True)
    monkeypatch.setattr(proc, "proc_start", lambda pid: DAEMON_START)
    monkeypatch.setattr(proc, "_process_argv", lambda pid: ["codex", "app-server", "--managed-daemon"])
    monkeypatch.setattr(proc, "agy_presence_held", lambda target, presence_dir=None: True)
    monkeypatch.setattr(proc, "lock_holder_pids", lambda path: [DAEMON_PID])
    hub = router.Router([_row(t, host) for t in THREADS], sessions_dir=tmp_path / "sessions",
                        state_dir=tmp_path / "state", endpoint_dir=tmp_path / "eps")
    return router, hub, peers_file, host


def test_threads_on_one_app_server_are_engine_ready(shared_server):
    _, _, peers_file, host = shared_server
    ready = harness_registry._ready_codex_targets(dict(NAMES), peers_file, host.casefold())
    assert ready == set(THREADS)


def test_threads_on_one_app_server_are_not_stale_to_the_router(shared_server):
    _, hub, _, _ = shared_server
    assert [hub.peer_stale(NAMES[t]) for t in THREADS] == [False, False, False]


def test_batch_and_per_row_verdicts_agree(shared_server, monkeypatch):
    router, hub, _, _ = shared_server
    proc = router._liveness()
    monkeypatch.setattr(proc, "lock_holders_by_path", lambda paths: {p: [DAEMON_PID] for p in paths})
    rows = {NAMES[t]: _row(t, socket.gethostname()) for t in THREADS}
    batch = proc.codex_holders_live(rows)
    assert batch == {n: proc.codex_holder_live(r) for n, r in rows.items()}
    assert set(batch.values()) == {True}


def test_a_lock_nobody_holds_stays_stale(shared_server, monkeypatch):
    router, hub, peers_file, host = shared_server
    proc = router._liveness()
    monkeypatch.setattr(proc, "agy_presence_held", lambda target, presence_dir=None: False)
    assert harness_registry._ready_codex_targets(dict(NAMES), peers_file, host.casefold()) == set()
    assert [hub.peer_stale(NAMES[t]) for t in THREADS] == [True, True, True]


def test_a_lock_held_by_a_stranger_stays_stale(shared_server, monkeypatch):
    router, hub, _, _ = shared_server
    proc = router._liveness()
    monkeypatch.setattr(proc, "lock_holder_pids", lambda path: [DAEMON_PID + 1])
    assert [hub.peer_stale(NAMES[t]) for t in THREADS] == [True, True, True]


def test_a_reused_daemon_pid_stays_stale(shared_server, monkeypatch):
    router, hub, _, _ = shared_server
    proc = router._liveness()
    monkeypatch.setattr(proc, "proc_start", lambda pid: "someone-else")
    assert [hub.peer_stale(NAMES[t]) for t in THREADS] == [True, True, True]


MACHINE_A_LISTEN = "ws://127.0.0.1:59884"
MACHINE_A_DAEMON = ["codex.EXE", "app-server", "-c", "agents.max_concurrent_threads_per_session=8",
                  "--listen", MACHINE_A_LISTEN]
ROUTER_PID = DAEMON_PID + 7


@pytest.fixture
def machine_a(shared_server, monkeypatch):
    """The Machine-a shape: an unmanaged app-server on a ws listener; the lock holders are it and the router."""
    router, hub, peers_file, host = shared_server
    proc = router._liveness()
    monkeypatch.setattr(proc, "_process_argv", lambda pid: list(MACHINE_A_DAEMON))
    monkeypatch.setattr(proc, "lock_holder_pids", lambda path: [DAEMON_PID, ROUTER_PID])
    monkeypatch.setattr(proc, "codex_cli_process", lambda pid: False)
    monkeypatch.setattr(proc, "_established_to_port", lambda pid, port: False)
    _clients(monkeypatch, proc, [])
    return router, hub, peers_file, host, proc


def _clients(monkeypatch, proc, argvs):
    class _Proc:
        def __init__(self, argv):
            self.info = {"name": Path(argv[0].replace("\\", "/")).name}
            self._argv = argv

        def cmdline(self):
            return self._argv

    import psutil
    monkeypatch.setattr(proc, "_REMOTE_CLIENTS", None)
    monkeypatch.setattr(psutil, "process_iter", lambda attrs=None: [_Proc(a) for a in argvs])


def test_an_attached_remote_client_makes_an_unmanaged_app_server_live(machine_a, monkeypatch):
    router, hub, peers_file, host, proc = machine_a
    _clients(monkeypatch, proc, [
        ["codex-coordinator.exe", "--remote", MACHINE_A_LISTEN],
        ["codex.exe", f"--remote={MACHINE_A_LISTEN}/", "resume"]])
    assert harness_registry._ready_codex_targets(dict(NAMES), peers_file, host.casefold()) == set(THREADS)
    assert [hub.peer_stale(NAMES[t]) for t in THREADS] == [False, False, False]


def test_a_daemon_retaining_the_lock_with_no_attached_client_stays_stale(machine_a, monkeypatch):
    router, hub, peers_file, host, proc = machine_a
    _clients(monkeypatch, proc, [
        ["codex-coordinator.exe", "--remote", "ws://127.0.0.1:60000"],
        ["codex.exe", "app-server", "--remote", MACHINE_A_LISTEN]])
    assert harness_registry._ready_codex_targets(dict(NAMES), peers_file, host.casefold()) == set()
    assert [hub.peer_stale(NAMES[t]) for t in THREADS] == [True, True, True]


def test_an_established_connection_to_the_listen_port_makes_an_unmanaged_app_server_live(machine_a, monkeypatch):
    router, hub, _, _, proc = machine_a
    seen = []
    monkeypatch.setattr(proc, "_established_to_port", lambda pid, port: seen.append((pid, port)) or True)
    assert [hub.peer_stale(NAMES[t]) for t in THREADS] == [False, False, False]
    assert set(seen) == {(DAEMON_PID, 59884)}


def test_established_to_port_counts_only_established_connections_on_that_port(machine_a, monkeypatch):
    import psutil
    from types import SimpleNamespace as NS
    _, _, _, _, proc = machine_a
    monkeypatch.undo()
    conns = [NS(status="LISTEN", laddr=NS(port=59884)), NS(status="ESTABLISHED", laddr=NS(port=1234))]

    class _Process:
        def __init__(self, pid):
            pass

        def net_connections(self, kind="tcp"):
            return conns

    monkeypatch.setattr(psutil, "Process", _Process)
    assert proc._established_to_port(1, 59884) is False
    conns.append(NS(status="ESTABLISHED", laddr=NS(port=59884)))
    assert proc._established_to_port(1, 59884) is True


def test_a_unix_listener_daemon_with_no_client_stays_stale(machine_a, monkeypatch):
    router, hub, _, _, proc = machine_a
    monkeypatch.setattr(proc, "_process_argv", lambda pid: ["codex", "app-server", "--listen", "unix://"])
    _clients(monkeypatch, proc, [["codex", "--remote", "unix://"]])
    assert [hub.peer_stale(NAMES[t]) for t in THREADS] == [True, True, True]


def test_a_unix_socket_daemon_is_live_when_a_client_is_attached_to_that_socket(machine_a, monkeypatch):
    router, hub, _, _, proc = machine_a
    sock = "unix:///run/user/501/codex/app-server.sock"
    monkeypatch.setattr(proc, "_process_argv", lambda pid: ["/usr/bin/codex", "app-server", "--listen", sock])
    _clients(monkeypatch, proc, [["/usr/bin/codex", "--remote", sock]])
    assert [hub.peer_stale(NAMES[t]) for t in THREADS] == [False, False, False]
    _clients(monkeypatch, proc, [["/usr/bin/codex", "--remote", "unix:///other.sock"]])
    assert [hub.peer_stale(NAMES[t]) for t in THREADS] == [True, True, True]


def test_a_router_pid_alone_among_lock_holders_is_not_proof(machine_a, monkeypatch):
    router, hub, _, _, proc = machine_a
    monkeypatch.setattr(proc, "lock_holder_pids", lambda path: [ROUTER_PID])
    _clients(monkeypatch, proc, [["codex-coordinator.exe", "--remote", MACHINE_A_LISTEN]])
    assert [hub.peer_stale(NAMES[t]) for t in THREADS] == [True, True, True]


def test_batch_and_per_row_agree_for_an_attached_client(machine_a, monkeypatch):
    router, _, _, host, proc = machine_a
    _clients(monkeypatch, proc, [["codex-coordinator.exe", "--remote", MACHINE_A_LISTEN]])
    monkeypatch.setattr(proc, "lock_holders_by_path", lambda paths: {p: [DAEMON_PID, ROUTER_PID] for p in paths})
    rows = {NAMES[t]: _row(t, host) for t in THREADS}
    assert proc.codex_holders_live(rows) == {n: proc.codex_holder_live(r) for n, r in rows.items()}
    assert set(proc.codex_holders_live(rows).values()) == {True}


# Outbound: a holderless Codex's transport frame reaches the Claude session's real socket (no delivery stub).
import asyncio  # noqa: E402
import os  # noqa: E402
import sys  # noqa: E402
import tempfile  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_unimatrix_codex_route_listed_ready_send import (  # noqa: E402
    CODEX, THREAD, Fixture, router as _listed_router,
)

GROUP = "group-em-5a"



def _listen(path):
    srv = socket.socket(socket.AF_UNIX)
    srv.bind(path)
    srv.listen(4)
    got = []

    def serve():
        while True:
            try:
                conn, _ = srv.accept()
            except OSError:
                return
            buf = b""
            conn.settimeout(2)
            try:
                while True:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    buf += chunk
            except OSError:
                pass
            got.append(buf)
            conn.close()

    threading.Thread(target=serve, daemon=True).start()
    return srv, got


needs_unix_socket = pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="binds a Unix socket")


@needs_unix_socket
@pytest.mark.parametrize("bound", [True, False], ids=["as_target", "raw_as"])
def test_transport_frame_from_a_holderless_codex_reaches_the_session_socket(tmp_path, monkeypatch, bound):
    fx = Fixture(tmp_path, monkeypatch)
    sock_dir = tempfile.mkdtemp(prefix="gem", dir="/tmp")
    ep = str(Path(sock_dir) / "g.sock")
    srv, got = _listen(ep)
    try:
        sessions = fx.router.sessions_dir
        (Path(sessions) / "claude.json").write_text(json.dumps(
            {"pid": os.getpid(), "name": GROUP, "messagingSocketPath": ep,
             "sessionId": "claude-sid", "startedAt": 1}), encoding="utf-8")
        async def spawn(name):
            fx.router.transport_servers[name] = None, None

        monkeypatch.setattr(fx.router, "_spawn_face", spawn)
        fx.router.dead_holders.add(CODEX)
        monkeypatch.setattr(fx.router, "_deliver_as_peer", _listed_router.Router._deliver_as_peer.__get__(fx.router))
        out = asyncio.run(fx.router._dispatch({"op": "send", "as": CODEX, "to": GROUP, "text": "ping",
                                               **({"as_target": THREAD} if bound else {})}))
        assert out.get("ok") is True, out
        for _ in range(50):
            if got:
                break
            time.sleep(0.05)
        assert got, out
        wire = json.loads(got[0].split(b"\n", 1)[0])
        assert "ping" in wire["message"]["content"]
        assert wire["from_name"] == out["sender"]
    finally:
        srv.close()


@needs_unix_socket
def test_transport_frame_through_a_real_transport_face_reaches_the_session_socket(tmp_path, monkeypatch):
    """No `_spawn_face`/`_deliver_as_peer` stub: the lazily bound transport face itself writes to group-em-5a."""
    fx = Fixture(tmp_path, monkeypatch)
    sock_dir = tempfile.mkdtemp(prefix="gem", dir="/tmp")
    ep = str(Path(sock_dir) / "g.sock")
    srv, got = _listen(ep)
    hub = fx.router
    try:
        (Path(hub.sessions_dir) / "claude.json").write_text(json.dumps(
            {"pid": os.getpid(), "name": GROUP, "messagingSocketPath": ep,
             "sessionId": "claude-sid", "startedAt": 1}), encoding="utf-8")
        hub.dead_holders.add(CODEX)
        hub.endpoint_dir = sock_dir
        monkeypatch.setattr(hub, "_spawn_face", _listed_router.Router._spawn_face.__get__(hub))
        monkeypatch.setattr(hub, "_deliver_as_peer", _listed_router.Router._deliver_as_peer.__get__(hub))
        hub.lease = open(tmp_path / "router.lock", "a+b")
        hub.owner_start = harness_registry._unimatrix_router_module()._roster().proc_start(os.getpid())

        async def run():
            try:
                return await hub._dispatch({"op": "send", "as": CODEX, "to": GROUP, "text": "ping",
                                            "as_target": THREAD})
            finally:
                await hub.stop()

        out = asyncio.run(run())
        assert out.get("ok") is True, out
        for _ in range(50):
            if got:
                break
            time.sleep(0.05)
        assert got, out
        wire = json.loads(got[0].split(b"\n", 1)[0])
        assert "ping" in wire["message"]["content"]
        assert wire["from_name"] == out["sender"]
    finally:
        srv.close()


def test_a_router_queue_send_is_not_an_attached_client(machine_a, monkeypatch):
    router, hub, _, _, proc = machine_a
    _clients(monkeypatch, proc, [["codex", "--remote", MACHINE_A_LISTEN, "queue", "--thread", THREADS[0], "--message", "hi"]])
    assert [hub.peer_stale(NAMES[t]) for t in THREADS] == [True, True, True]
