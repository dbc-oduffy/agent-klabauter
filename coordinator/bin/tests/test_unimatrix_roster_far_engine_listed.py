"""A far agent-klabauter session pushed through the relay's per-name `inbox` mode is listed as a live row, however long it lives.

The per-name `inbox` registration is what a near client falls back to when the far relay lacks `inbox-mux`.
Its entry must carry the same `unimatrixFarLiveAt` stamp the mux path writes, and each heartbeat must keep
it fresh, or the router's roster row for the session is `mirror_only` (never reachable) after the TTL.
"""
import importlib.util
import json
import os
import shutil
import socket
import tempfile
import threading
import time
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]


def _load(filename, modname):
    spec = importlib.util.spec_from_file_location(modname, BIN / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


relay = _load("unimatrix-relay.py", "far_agent_klabauter_listed_relay")
router = _load("unimatrix-peer-router.py", "far_agent_klabauter_listed_router")
protocol = relay._core_module("protocol")
roster = _load("unimatrix-roster.py", "far_agent_klabauter_listed_roster")

pytestmark = pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="AF_UNIX required")

NAME = "agent-klabauter-e7"
FAR_BOX = "mac-mini"
RAW = {"sessionId": "23248255-fd03-4686-9983-430104ffa89d", "version": "2.1.332", "startedAt": 1796037007092,
       "status": "busy", "kind": "interactive", "entrypoint": "cli"}


class FakeProc:
    stdout = "Thu Nov 12 13:00:00 2026"


class Out:
    def write(self, b) -> None:
        pass

    def flush(self) -> None:
        pass


class Wall:
    def __init__(self, t: float) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    scratch = Path(__file__).resolve().parents[3] / "scratch"
    scratch.mkdir(exist_ok=True)
    sock_root = Path(tempfile.mkdtemp(prefix="fm", dir=scratch))
    if len(str(sock_root / "s" / f"unimatrix-{NAME}.sock")) > 100:
        shutil.rmtree(sock_root, ignore_errors=True)
        pytest.skip("repo path too deep for an AF_UNIX socket")
    sess, socks = tmp_path / "sess", sock_root / "s"
    sess.mkdir()
    monkeypatch.setattr(relay, "SESS", str(sess))
    monkeypatch.setattr(relay, "SOCKS", str(socks))
    monkeypatch.setattr(relay, "endpoint_kind", lambda platform=None: "unix")
    monkeypatch.setattr(relay, "client_address", lambda: FAR_BOX)
    monkeypatch.setattr(relay.subprocess, "run", lambda *a, **k: FakeProc())
    monkeypatch.setattr(relay, "proc_start", lambda pid: None)

    class Helpers:
        @staticmethod
        def local_peer_key(body, ps, domain) -> str:
            return f"{body}|{ps}|{domain}"

        @staticmethod
        def write_peer_key(path, value) -> None:
            Path(path).write_text(value, encoding="utf-8")

    monkeypatch.setattr(relay, "load_roster", lambda: Helpers)
    monkeypatch.setattr(relay, "check_name_free", lambda name, client="", own_pid=None: [])
    monkeypatch.setattr(router._contract(), "local_box", lambda: "machine-a")
    yield sess
    shutil.rmtree(sock_root, ignore_errors=True)


def _entry(sess: Path) -> dict:
    (path,) = sess.glob("*.json")
    return json.loads(path.read_text(encoding="utf-8"))


def _rows(tmp_path: Path, sess: Path) -> list:
    r = router.Router([], sessions_dir=sess, state_dir=tmp_path / "state", endpoint_dir=tmp_path / "eps")
    return r.roster_rows()[1]


def _wait(pred, timeout=5.0) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.02)
    return False


def test_a_per_name_inbox_registration_stamps_far_liveness(host) -> None:
    m = relay.register_name(NAME, dict(RAW), "K", now=1000.0)
    try:
        assert _entry(host)[protocol.FAR_LIVE_AT_FIELD] == 1000.0
    finally:
        m.retire()


def test_a_far_agent_klabauter_session_registered_per_name_is_a_backed_roster_row(host, tmp_path) -> None:
    m = relay.register_name(NAME, dict(RAW), "K")
    try:
        (row,) = [r for r in _rows(tmp_path, host) if r["name"].startswith(NAME)]
        assert row["vendor"] == "claude"
        assert "mirror_only" not in row
    finally:
        m.retire()


def test_a_heartbeat_keeps_a_long_lived_per_name_mirror_backed(host, tmp_path) -> None:
    wall = Wall(time.time())
    m = relay.register_name(NAME, dict(RAW), "K", now=wall.t)
    r, w = os.pipe()
    t = threading.Thread(target=relay.serve, args=(m.srv, r, Out()),
                         kwargs={"name": NAME, "mirror": m, "wall": wall}, daemon=True)
    t.start()
    try:
        wall.t += protocol.FAR_LIVE_TTL_S * 3
        os.write(w, relay.PING_LINE)
        assert _wait(lambda: protocol.far_liveness_fresh(_entry(host), now=wall.t))
    finally:
        os.close(w)
        t.join(5)
        m.retire()


def test_a_per_name_mirror_nobody_heartbeats_expires_to_mirror_only(host, tmp_path) -> None:
    m = relay.register_name(NAME, dict(RAW), "K", now=time.time() - protocol.FAR_LIVE_TTL_S * 3)
    try:
        (row,) = [r for r in _rows(tmp_path, host) if r["name"].startswith(NAME)]
        assert row.get("mirror_only") is True
    finally:
        m.retire()


def test_muse_session_registered_needs_a_vendorless_entry_with_a_registry_row(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    sid = "5b0d3f64-2f6e-4f0e-9a43-6a1d4a0c9b11"
    reg = tmp_path / "host-sessions" / "muse"
    reg.mkdir(parents=True)
    (reg / f"{sid}.json").write_text(json.dumps({"provider": "muse", "session_id": sid}), encoding="utf-8")
    assert roster.muse_session_registered({"sessionId": sid}) is True
    assert roster.muse_session_registered({"sessionId": sid, "vendor": "claude"}) is False
    assert roster.muse_session_registered({"sessionId": "6b0d3f64-2f6e-4f0e-9a43-6a1d4a0c9b11"}) is False
    (reg / f"{sid}.json").write_text(json.dumps({"provider": "vibe", "session_id": sid}), encoding="utf-8")
    assert roster.muse_session_registered({"sessionId": sid}) is False
