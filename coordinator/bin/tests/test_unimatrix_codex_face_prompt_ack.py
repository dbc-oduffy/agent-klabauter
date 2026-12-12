"""The Codex face closes a SendMessage client's connection at once and runs the Codex turn afterwards, once.

Pins: a client that writes one NDJSON user frame and half-closes sees the server close within 1s while the turn is
still blocked, the turn starts exactly once per frame, a stale peer still gets its written refusal, and a turn that
yields no native receipt after the close is logged as TURN-FAILED-AFTER-ACK.
"""
import asyncio
import importlib.util
import json
import os
import socket
import sys
import time
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))


def _load(filename, name):
    spec = importlib.util.spec_from_file_location(name, BIN / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


pr = _load("unimatrix-peer-router.py", "unimatrix_peer_router_prompt_ack")
THR = "01a1b6aa-0000-7000-8000-0000000000ee"
NAME = "codex-ack-peer"
_CLEANUP = []


def _frame(text="ping"):
    return {"msgV": 1, "msg_id": "ack-m1", "type": "user", "message": {"role": "user", "content": text},
            "priority": "next", "from": "uds:/tmp/claude-sender.sock"}


@pytest.fixture(autouse=True)
def _remove_short_dirs():
    yield
    import shutil
    while _CLEANUP:
        shutil.rmtree(_CLEANUP.pop(), ignore_errors=True)


def _router(tmp_path, monkeypatch, stale=False, vendor="codex"):
    import tempfile
    monkeypatch.setattr(pr, "codex_thread_metadata", lambda home, targets=None: {THR: {}})
    monkeypatch.setattr(pr, "codex_is_sendable_root", lambda row: True)
    short = tempfile.mkdtemp(prefix="ua", dir="/tmp" if os.name != "nt" else None)
    _CLEANUP.append(short)

    async def adapter(peer, text):
        return "reply"

    row = {"name": NAME, "vendor": vendor, "target": THR, "codexPid": 1}
    (tmp_path / "state").mkdir(exist_ok=True)
    r = pr.Router([row], sessions_dir=tmp_path / "sessions", state_dir=tmp_path / "state",
                  endpoint_dir=short, adapters={vendor: adapter})
    monkeypatch.setattr(r, "peer_stale", lambda name: stale)
    return r


async def _serve_face(r, tmp_path):
    (tmp_path / "sessions").mkdir(exist_ok=True)
    endpoint = r.endpoint_of(NAME)
    if not pr._transport().is_pipe(endpoint):
        os.makedirs(os.path.dirname(endpoint), exist_ok=True)
    reg = pr.Registration(NAME, endpoint, tmp_path / "sessions", vendor=r.peers[NAME]["vendor"], peer=r.peers[NAME],
                          owner_start="s")
    reg.write()
    server = await pr.start_private_server(pr.face_handler(reg, r._dispatch), endpoint)
    return reg, server, endpoint


def _send_like_claude_code(endpoint, reg, frame, wait_s=5.0):
    """Write the frame and a newline, half-close, read until the server closes; return (bytes read, seconds to close)."""
    payload = json.dumps({"type": "auth", "token": reg.token}).encode() + b"\n" + json.dumps(frame).encode() + b"\n"
    if pr._transport().is_pipe(endpoint):
        start = time.monotonic()
        try:
            data = pr._transport().pipe_exchange(endpoint, payload, wait_s)
        except (OSError, TimeoutError):
            return b"", None
        return data, time.monotonic() - start
    s = socket.socket(socket.AF_UNIX)
    s.settimeout(wait_s)
    try:
        s.connect(endpoint)
        start = time.monotonic()
        s.sendall(json.dumps({"type": "auth", "token": reg.token}).encode() + b"\n"
                  + json.dumps(frame).encode() + b"\n")
        s.shutdown(socket.SHUT_WR)
        data = b""
        while True:
            try:
                chunk = s.recv(4096)
            except socket.timeout:
                return data, None
            if not chunk:
                return data, time.monotonic() - start
            data += chunk
    finally:
        s.close()


@pytest.mark.parametrize("vendor", ["codex", "mistral"])
def test_the_face_closes_the_client_before_the_blocked_turn_and_runs_it_once(tmp_path, monkeypatch, vendor):
    started, release = [], None

    async def go():
        nonlocal release
        release = asyncio.Event()
        r = _router(tmp_path, monkeypatch, vendor=vendor)

        async def turn(peer, text, *a, **kw):
            started.append(text)
            await release.wait()
            return {"ok": True, "queued": True, "msg_id": "n1"}

        monkeypatch.setattr(r, "turn", turn)
        reg, server, endpoint = await _serve_face(r, tmp_path)
        try:
            data, closed_s = await asyncio.to_thread(_send_like_claude_code, endpoint, reg, _frame("nonce-ack-1"))
            assert closed_s is not None and closed_s < 1.0, f"server did not close within 1s: {closed_s}"
            assert json.loads(data.splitlines()[0])["ok"] is True
            await asyncio.sleep(0.2)
            assert len(started) == 1 and not release.is_set()
        finally:
            release.set()
            server.close()
            await asyncio.gather(*r.tasks, return_exceptions=True)

    asyncio.run(go())
    assert len(started) == 1 and "nonce-ack-1" in started[0]


def test_a_stale_peer_frame_still_gets_its_written_refusal(tmp_path, monkeypatch):
    async def go():
        r = _router(tmp_path, monkeypatch, stale=True)
        turns = []

        async def turn(peer, text, *a, **kw):
            turns.append(text)
            return {"ok": True, "queued": True, "msg_id": "n1"}

        monkeypatch.setattr(r, "turn", turn)
        reg, server, endpoint = await _serve_face(r, tmp_path)
        try:
            data, closed_s = await asyncio.to_thread(_send_like_claude_code, endpoint, reg, _frame())
        finally:
            server.close()
            await asyncio.gather(*r.tasks, return_exceptions=True)
        assert closed_s is not None
        assert json.loads(data.splitlines()[0])["ok"] is False
        assert turns == []

    asyncio.run(go())


def test_a_turn_that_blocks_the_router_loop_synchronously_still_follows_the_close(tmp_path, monkeypatch):
    started = []

    async def go():
        r = _router(tmp_path, monkeypatch)

        async def turn(peer, text, *a, **kw):
            started.append(text)
            time.sleep(2.0)
            return {"ok": True, "queued": True, "msg_id": "n1"}

        monkeypatch.setattr(r, "turn", turn)
        reg, server, endpoint = await _serve_face(r, tmp_path)
        try:
            data, closed_s = await asyncio.to_thread(_send_like_claude_code, endpoint, reg, _frame("nonce-ack-2"))
            assert closed_s is not None and closed_s < 1.0, f"server did not close within 1s: {closed_s}"
        finally:
            server.close()
            await asyncio.gather(*r.tasks, return_exceptions=True)

    asyncio.run(go())
    assert len(started) == 1


def test_a_turn_with_no_receipt_after_the_close_is_logged_with_msg_id_and_peer(tmp_path, monkeypatch):
    async def go():
        r = _router(tmp_path, monkeypatch, vendor="mistral")

        async def turn(peer, text, *a, **kw):
            return {"ok": True}

        monkeypatch.setattr(r, "turn", turn)
        reg, server, endpoint = await _serve_face(r, tmp_path)
        try:
            data, closed_s = await asyncio.to_thread(_send_like_claude_code, endpoint, reg, _frame("nonce-ack-3"))
            assert closed_s is not None and json.loads(data.splitlines()[0])["ok"] is True
        finally:
            server.close()
            await asyncio.gather(*r.tasks, return_exceptions=True)
        return Path(r.log_path).read_text(encoding="utf-8")

    log = asyncio.run(go())
    line = next(x for x in log.splitlines() if "TURN-FAILED-AFTER-ACK" in x)
    assert "ack-m1" in line and NAME in line
