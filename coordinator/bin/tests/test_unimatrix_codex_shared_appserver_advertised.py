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
