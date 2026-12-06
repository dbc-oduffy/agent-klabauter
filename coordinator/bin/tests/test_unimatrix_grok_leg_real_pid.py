"""A Grok leg's registry row carries the real Grok pid additively; the router pid stays the row key."""
import importlib.util
import json
import os
import socket
import sys
import tempfile
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

BIN = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _live_grok_rows_are_roots(monkeypatch):
    """grok's summary.json names each fixture session a root, which session_role requires before a row enrolls."""
    sys.path.insert(0, str(BIN))
    from _unimatrix.adapters import grok
    monkeypatch.setattr(grok, "native_session_kind", lambda *a, **k: "headless")
SID = "01a1c000-0000-7000-8000-00000000c0c0"
GROK_PID = 89415


def load(filename, modname):
    spec = importlib.util.spec_from_file_location(modname, BIN / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def router():
    return load("unimatrix-peer-router.py", "unimatrix_router_grok_real_pid")


@pytest.fixture(scope="module")
def pg():
    return load("unimatrix-peer-grok.py", "unimatrix_peer_grok_real_pid")


def discovered_peer(pg, tmp_path, pid=GROK_PID):
    repo = tmp_path / "myrepo"
    (repo / ".git").mkdir(parents=True)
    (tmp_path / "active_sessions.json").write_text(
        json.dumps([{"session_id": SID, "pid": pid, "cwd": str(repo)}]), encoding="utf-8")
    peers = pg.discover_peers(tmp_path, pid_alive=lambda p: p == pid)
    assert len(peers) == 1
    return peers[0]


def test_discovered_peer_carries_the_grok_pid(pg, tmp_path):
    assert discovered_peer(pg, tmp_path)["pid"] == GROK_PID


def test_grok_registration_adds_host_fields_and_keeps_router_pid_keys(router, pg, tmp_path, monkeypatch):
    monkeypatch.setattr(router._roster(), "proc_start", lambda pid: f"start-{pid}")
    peer = discovered_peer(pg, tmp_path)
    sessions = tmp_path / "sessions"
    reg = router.Registration(peer["name"], "test-endpoint", str(sessions), cwd=peer["cwd"], vendor="grok", peer=peer)
    assert reg.data["hostPid"] == GROK_PID and reg.data["hostProcStart"] == f"start-{GROK_PID}"
    assert reg.pid == os.getpid() != GROK_PID
    assert reg.data["pid"] == os.getpid()
    assert reg.data["sessionId"] == f"peer-{peer['name']}-{os.getpid()}"
    assert reg.data["procStart"] == f"start-{os.getpid()}"
    assert Path(reg.entry).name == f"{os.getpid()}.json"
    assert str(GROK_PID) not in Path(reg.key).name


def test_unreadable_host_start_still_records_host_pid(router, pg, tmp_path, monkeypatch):
    real = router._roster().proc_start

    def start(pid):
        if pid == GROK_PID:
            raise OSError("gone")
        return real(pid)

    monkeypatch.setattr(router._roster(), "proc_start", start)
    peer = discovered_peer(pg, tmp_path)
    reg = router.Registration(peer["name"], "test-endpoint", str(tmp_path / "s"), vendor="grok", peer=peer)
    assert reg.data["hostPid"] == GROK_PID and "hostProcStart" not in reg.data


def test_other_vendors_and_pidless_grok_peers_get_no_host_fields(router, pg, tmp_path):
    peer = discovered_peer(pg, tmp_path)
    codex_like = router.Registration(peer["name"], "ep", str(tmp_path / "s"), vendor="agy", peer=dict(peer))
    assert "hostPid" not in codex_like.data
    no_pid = {k: v for k, v in peer.items() if k != "pid"}
    plain = router.Registration(peer["name"], "ep", str(tmp_path / "s"), vendor="grok", peer=no_pid)
    assert "hostPid" not in plain.data and plain.data["pid"] == os.getpid()


def test_journal_reader_stamps_host_pid_when_the_row_has_one():
    relay = load("unimatrix-relay.py", "unimatrix_relay_grok_real_pid")
    assert relay._host_pid({"pid": 54821, "hostPid": GROK_PID}) == GROK_PID
    assert relay._host_pid({"pid": 54821}) == 54821
    assert relay._host_pid({"pid": 54821, "hostPid": "x"}) == 54821


@pytest.mark.skipif(sys.platform == "win32", reason="unix socket endpoint")
def test_send_batch_delivery_row_reports_host_pid(monkeypatch):
    relay = load("unimatrix-relay.py", "unimatrix_relay_grok_real_pid_send")
    sock_dir = tempfile.mkdtemp(dir="/tmp")
    path = os.path.join(sock_dir, "face.sock")
    server = socket.socket(socket.AF_UNIX)
    server.bind(path)
    try:
        row = {"pid": 54821, "hostPid": GROK_PID, "sessionId": "peer-grok-54821", "name": "grok-myrepo",
               "messagingSocketPath": path}
        monkeypatch.setattr(relay, "entries", lambda: [(54821, row, {})])
        monkeypatch.setattr(relay, "session_sock_dirs", lambda: {os.path.realpath(sock_dir)})
        monkeypatch.setattr(relay, "_write_line", lambda p, line: None)
        journal, replies = [], []
        monkeypatch.setattr(relay, "record_delivery", journal.append)
        relay.send_batch(54821, lines=[b'{"type":"message"}\n'], emit=replies.append)
        assert journal and journal[-1]["pid"] == GROK_PID
        row.pop("hostPid")
        relay.send_batch(54821, lines=[b'{"type":"message"}\n'], emit=replies.append)
        assert journal[-1]["pid"] == 54821
    finally:
        server.close()
        os.unlink(path)
        os.rmdir(sock_dir)


def test_bridge_delivery_target_leads_with_host_pid_when_mirror_carries_one():
    bridge = load("unimatrix-bridge.py", "unimatrix_bridge_grok_real_pid")
    mine = {"name": "grok.far", "farPid": 54821, "sessionId": "s1", bridge.FAR_SOCKET_FIELD: "/tmp/x/54821.sock"}
    assert bridge._target_of(mine) == ("54821", "s1", "grok.far (pid 54821, session s1)")
    far_pid, _, target = bridge._target_of({**mine, "hostPid": GROK_PID})
    assert far_pid == "54821" and target == f"grok.far (pid {GROK_PID}, session s1)"
