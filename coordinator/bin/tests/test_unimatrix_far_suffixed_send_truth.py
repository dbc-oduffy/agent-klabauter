"""A send to `<claude-name>.<receiving-box>` reaches the live session, and the sender says delivered only on injection evidence."""
import asyncio
import importlib.util
import io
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
SID = "23248255-0000-4000-8000-00000000e7e7"
NAME = "agent-klabauter-e7"
BOX = "mac-mini"
NONCE = "nonce-4f1c9a"
MSG = "0cd09ab1-099a-4026-ac7d-ab8ca47a7513"


def _load(filename, modname):
    spec = importlib.util.spec_from_file_location(modname, BIN / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Inbox:
    """A fake live Claude session inbox: a unix socket whose reader records every line it is written."""

    def __init__(self, directory):
        self.path = os.path.join(directory, f"{NAME}.sock")
        self.lines = []
        self.server = socket.socket(socket.AF_UNIX)
        self.server.bind(self.path)
        self.server.listen(4)
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                conn, _ = self.server.accept()
            except OSError:
                return
            with conn:
                data = b""
                while chunk := conn.recv(4096):
                    data += chunk
                self.lines.extend(data.splitlines())

    def close(self):
        self.server.close()


@pytest.fixture
def socks():
    directory = tempfile.mkdtemp(prefix="umx", dir=None if os.name == "nt" else "/tmp")
    yield directory
    shutil.rmtree(directory, ignore_errors=True)


def test_suffixed_own_box_name_reaches_the_live_session_inbox(tmp_path, monkeypatch):
    router = _load("unimatrix-peer-router.py", "far_suffixed_router")
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    live = {"name": NAME, "sessionId": SID, "vendor": "claude", "messagingSocketPath": "/near/cc-msg-e7.sock",
            "pid": os.getpid()}
    (sessions / "0.json").write_text(json.dumps(live), encoding="utf-8")
    r = router.Router([], sessions_dir=sessions, state_dir=tmp_path / "state", endpoint_dir=tmp_path / "eps")
    reached = []

    async def deliver(peer, endpoint, frame) -> None:
        reached.append((endpoint, json.dumps(frame)))

    async def face(source, destination) -> str:
        return "transport-face"
    monkeypatch.setattr(r, "_deliver_as_peer", deliver)
    monkeypatch.setattr(r, "_transport_face", face)
    local = router._contract().local_box()

    for to in (NAME, f"{NAME}.{local}"):
        reached.clear()
        resp = asyncio.run(r._dispatch({"op": "send", "as": "cli", "to": to, "text": NONCE}))
        assert resp.get("ok") is True, f"{to}: {resp}"
        assert [e for e, frame in reached if NONCE in frame] == [live["messagingSocketPath"]], f"{to}: live inbox got nothing"


def _relay_reply(relay, monkeypatch, capsys, tmp_path, write_to, live_path):
    """One relay send_batch that writes to `write_to` while the live roster row names `live_path`; returns its reply."""
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "far"))
    monkeypatch.setattr(relay, "_session_path", lambda *a, **k: (
        relay._REACHED.update(pid=7, name=NAME, session=SID), write_to)[1])
    monkeypatch.setattr(relay, "entries", lambda: [(7, {"name": NAME, "sessionId": SID, "pid": 7,
                                                        "messagingSocketPath": live_path}, live_path)])
    monkeypatch.setattr(relay, "local_box", lambda: BOX)
    monkeypatch.setattr(relay, "local_reply_address", lambda line: line)
    monkeypatch.setattr(relay, "endpoint_kind", lambda platform=None: "socket")
    monkeypatch.setattr(relay, "_socket_peer_pid", lambda s: 7)
    frame = json.dumps({"message": {"content": NONCE}}).encode() + b"\n"

    class Stdin:
        buffer = io.BytesIO(frame)
    monkeypatch.setattr(relay.sys, "stdin", Stdin)
    relay.send_batch(7, "d" * 16, "e" * 16, SID)
    (reply,) = [json.loads(x) for x in capsys.readouterr().out.splitlines()]
    return reply


def _sender_status(send, monkeypatch, tmp_path, reply, capsys):
    """The default `unimatrix-send <name>.<box> <nonce>` run against the far relay's `reply`; returns (rc, stdout, stderr)."""
    home = tmp_path / "near"
    (home / "unimatrix").mkdir(parents=True)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    mirror = f"{NAME}.{BOX}"
    row = {**reply, "msg_id": MSG, "target": f"{mirror} (pid 7, session {SID})", "at": time.time() + 5,
           "box": BOX, "transport": "ssh"}
    (home / "unimatrix" / "deliveries.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")

    class FakeRouter:
        ROUTER_ENDPOINT_SEED = "seed"

        @staticmethod
        def endpoint_path(seed, directory):
            return "ctl"

        @staticmethod
        def request_line(ctl, req):
            return {"ok": True, "written": True, "msg_id": MSG, "reached": NAME, "reached_box": BOX}
    monkeypatch.setattr(send, "_router", lambda: FakeRouter)
    monkeypatch.setattr(send, "_mirror_name", lambda name, entries=None: mirror)
    monkeypatch.setattr(send, "_session_entries", lambda: [])
    monkeypatch.setattr(send, "own_target", lambda *a, **k: "cli-target")
    monkeypatch.setattr(send, "own_session_name", lambda *a, **k: None)
    monkeypatch.setattr(send, "_vibe_route", lambda target: "")
    monkeypatch.setattr(send, "RELAY_SETTLE_SECONDS", 0)
    rc = send.main(["--to", mirror, NONCE])
    out = capsys.readouterr()
    return rc, out.out, out.err


@pytest.fixture
def relay():
    return _load("unimatrix-relay.py", "far_suffixed_relay")


@pytest.fixture
def send():
    return _load("unimatrix-send.py", "far_suffixed_send")


needs_unix_socket = pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="the inbox is a unix socket")


@needs_unix_socket
def test_sender_says_delivered_only_when_the_live_inbox_took_the_nonce(
        relay, send, socks, tmp_path, monkeypatch, capsys):
    inbox = Inbox(socks)
    try:
        reply = _relay_reply(relay, monkeypatch, capsys, tmp_path, inbox.path, inbox.path)
        deadline = time.time() + 2
        while not inbox.lines and time.time() < deadline:
            time.sleep(0.02)
        assert any(NONCE.encode() in line for line in inbox.lines), "the live inbox received nothing"
        assert reply.get("reached_session") == SID and reply.get("injected") is True, f"no injection evidence: {reply}"
        rc, out, err = _sender_status(send, monkeypatch, tmp_path, reply, capsys)
        assert rc == 0 and "handed to" in out and "delivered" not in out, (rc, out, err)
    finally:
        inbox.close()


@needs_unix_socket
def test_a_write_to_a_stale_path_is_never_reported_delivered(relay, send, socks, tmp_path, monkeypatch, capsys):
    stale, live = Inbox(socks), os.path.join(socks, "live-elsewhere.sock")
    try:
        reply = _relay_reply(relay, monkeypatch, capsys, tmp_path, stale.path, live)
        assert reply.get("ok") is True and reply.get("injected") is not True
        rc, out, err = _sender_status(send, monkeypatch, tmp_path, reply, capsys)
        assert rc != 0 and "delivered" not in out.replace("not delivered", ""), (rc, out, err)
    finally:
        stale.close()


def test_an_ok_row_without_injection_evidence_is_not_reported_delivered(send, tmp_path, monkeypatch, capsys):
    reply = {"ok": True, "written": True, "reached": NAME, "reached_session": SID}
    rc, out, err = _sender_status(send, monkeypatch, tmp_path, reply, capsys)
    assert rc != 0 and not out.startswith("sent to") and "delivered" not in out.replace("not delivered", ""), (rc, out, err)
