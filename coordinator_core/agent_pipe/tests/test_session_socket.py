"""session_socket.push: one authenticated frame on the socket, else one mailbox route."""

from __future__ import annotations

import hashlib
import json
import socket
import subprocess
import threading
from types import SimpleNamespace

import pytest

from coordinator_core.agent_pipe import bridge, session_socket
from coordinator_core.session.harness_registry import RegistryRecord

pytestmark = pytest.mark.complete

_TOKEN = "a" * 32
_needs_unix = pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="no AF_UNIX")


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.chdir(tmp_path)  # a relative socket name stays under the AF_UNIX path limit
    (tmp_path / "cfg" / "sessions").mkdir(parents=True)
    routed = []

    def _route(msg):
        routed.append(msg)
        return SimpleNamespace(status="delivered", reason=None)

    monkeypatch.setattr(bridge, "route", _route)

    def _no_spawn(*a, **k):
        raise AssertionError("push spawned a process")

    monkeypatch.setattr(subprocess, "Popen", _no_spawn)
    return SimpleNamespace(sessions=tmp_path / "cfg" / "sessions", routed=routed)


def _record(endpoint):
    return RegistryRecord(pid=4242, start_epoch=1.0, cwd=None, name=None, messaging_socket_path=endpoint)


def _write_key(env, endpoint):
    hashed = endpoint.lower() if session_socket.sys.platform == "win32" else endpoint
    name = f"4242.{hashlib.sha256(hashed.encode()).hexdigest()}.key"
    (env.sessions / name).write_text(json.dumps({"peerToken": _TOKEN}), encoding="utf-8")


def _listen(reply):
    server = socket.socket(socket.AF_UNIX)
    server.bind("s.sock")
    server.listen(4)
    received = []
    done = threading.Event()

    def _serve():
        conn, _ = server.accept()
        with conn:
            chunks = b""
            while chunk := conn.recv(65536):
                chunks += chunk
            received.append(chunks)
            if reply is None:
                done.wait(2)
            else:
                conn.sendall(reply)

    thread = threading.Thread(target=_serve, daemon=True)
    thread.start()

    def _finish():
        done.set()
        thread.join(5)
        server.close()
        return received

    return _finish


def _push():
    return session_socket.push("sid-1", _record("s.sock"), "LOW-DISK free=1GB", "low-disk")


@_needs_unix
@pytest.mark.parametrize("reply", [None, b'{"ok": true}\n'])
def test_one_authenticated_frame_and_no_mailbox(env, reply):
    _write_key(env, "s.sock")
    finish = _listen(reply)
    assert _push() == "socket"
    received = finish()
    assert len(received) == 1
    auth, frame = [json.loads(line) for line in received[0].splitlines()]
    assert auth == {"type": "auth", "token": _TOKEN}
    assert "LOW-DISK free=1GB" in frame["message"]["content"]
    assert env.routed == []


@_needs_unix
def test_refusing_reply_falls_back_once(env):
    _write_key(env, "s.sock")
    finish = _listen(b'{"ok": false}\n')
    assert _push() == "mailbox"
    finish()
    assert len(env.routed) == 1
    assert env.routed[0].to_identity == "sid-1"


@_needs_unix
def test_missing_socket_falls_back_once(env):
    _write_key(env, "s.sock")
    assert _push() == "mailbox"
    assert len(env.routed) == 1


def test_record_without_socket_falls_back_once(env):
    assert session_socket.push("sid-1", _record(None), "x", "low-disk") == "mailbox"
    assert len(env.routed) == 1


@pytest.mark.parametrize("stalls", ["connect", "sendall"])
def test_timeout_falls_back_once(env, monkeypatch, stalls):
    class _Stalled:
        def __init__(self, *a):
            pass

        def settimeout(self, value):
            pass

        def connect(self, endpoint):
            if stalls == "connect":
                raise TimeoutError

        def sendall(self, data):
            raise TimeoutError

        def close(self):
            pass

    _write_key(env, "s.sock")
    monkeypatch.setattr(socket, "AF_UNIX", 1, raising=False)
    monkeypatch.setattr(session_socket.socket, "socket", _Stalled)
    assert _push() == "mailbox"
    assert len(env.routed) == 1


def test_pipe_endpoint_uses_the_pipe_exchange(env, monkeypatch):
    endpoint = "\\\\.\\pipe\\claude-test"
    _write_key(env, endpoint)
    sent = []
    transport = session_socket._unimatrix("transport")
    monkeypatch.setattr(transport, "pipe_exchange", lambda ep, data, t, r: sent.append(data) or b"")
    assert session_socket.push("sid-1", _record(endpoint), "hello", "low-disk") == "socket"
    assert len(sent) == 1 and _TOKEN.encode() in sent[0]
    assert env.routed == []


@pytest.mark.parametrize("status", ["refused", "unroutable"])
def test_undelivered_mailbox_is_reported_failed(env, monkeypatch, status):
    monkeypatch.setattr(bridge, "route", lambda msg: SimpleNamespace(status=status, reason="why"))
    assert session_socket.push("sid-1", _record(None), "x", "low-disk") == f"failed:{status}: why"


def test_never_raises_when_the_route_raises(env, monkeypatch):
    def _boom(msg):
        raise RuntimeError("boom")

    monkeypatch.setattr(bridge, "route", _boom)
    assert session_socket.push("sid-1", _record(None), "x", "low-disk").startswith("failed:")
