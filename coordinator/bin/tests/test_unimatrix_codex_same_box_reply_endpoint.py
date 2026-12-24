"""A Claude-style reply written to the from= a Codex peer stamps is served by the router and reaches that peer.

Pins: the face listener answers a sender that never half-closes its socket (the SendMessage shape), the frame is
dispatched to the Codex peer's inbound handler, a bind the fd budget refused is a typed error instead of an
unreachable from=, and a TUI-held active Codex flushes held messages at its next echo.
"""
import asyncio
import importlib.util
import json
import os
import socket
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

BIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))


def _load(filename, name):
    spec = importlib.util.spec_from_file_location(name, BIN / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


pr = _load("unimatrix-peer-router.py", "unimatrix_peer_router_same_box_reply")
THR = "01a1b6aa-0000-7000-8000-0000000000dd"
NAME = "codex-reply-peer"
CLAUDE = "claude-sender"


def _frame(text="ping", sender=CLAUDE):
    return {"type": "user", "message": {"role": "user", "content": text}, "from": f"uds:/tmp/{sender}.sock",
            "msg_id": "m1"}


def _short_dir():
    """A socket directory short enough for a Unix socket path on every OS."""
    import tempfile
    path = tempfile.mkdtemp(prefix="ur", dir="/tmp" if os.name != "nt" else None)
    _CLEANUP.append(path)
    return path


_CLEANUP = []


@pytest.fixture(autouse=True)
def _remove_short_dirs():
    yield
    import shutil
    while _CLEANUP:
        shutil.rmtree(_CLEANUP.pop(), ignore_errors=True)


def _router(tmp_path, monkeypatch, **peer_over):
    monkeypatch.setattr(pr, "codex_thread_metadata", lambda home, targets=None: {THR: {}})
    monkeypatch.setattr(pr, "codex_is_sendable_root", lambda row: True)

    async def adapter(peer, text):
        return "reply"

    row = {"name": NAME, "vendor": "codex", "target": THR, "codexPid": 1, **peer_over}
    r = pr.Router([row], sessions_dir=tmp_path / "sessions", state_dir=tmp_path / "state",
                  endpoint_dir=_short_dir(), adapters={"codex": adapter})
    monkeypatch.setattr(r, "peer_stale", lambda name: False)
    return r


async def _serve_face(r, tmp_path):
    (tmp_path / "sessions").mkdir(exist_ok=True)
    endpoint = r.endpoint_of(NAME)
    os.makedirs(os.path.dirname(endpoint), exist_ok=True)
    reg = pr.Registration(NAME, endpoint, tmp_path / "sessions", vendor="codex", peer=r.peers[NAME], owner_start="s")
    reg.write()
    server = await pr.start_private_server(pr.face_handler(reg, r._dispatch), endpoint)
    return reg, server, endpoint


def _write_frame(endpoint, reg, frame, half_close, wait_s=3.0):
    """Connect, write the auth header and one frame, optionally half-close; return the first reply line or None."""
    s = socket.socket(socket.AF_UNIX)
    s.settimeout(wait_s)
    try:
        s.connect(endpoint)
        s.sendall(json.dumps({"type": "auth", "token": reg.token}).encode() + b"\n" + json.dumps(frame).encode() + b"\n")
        if half_close:
            s.shutdown(socket.SHUT_WR)
        try:
            return s.recv(4096).split(b"\n", 1)[0] or None
        except socket.timeout:
            return None
    finally:
        s.close()


@pytest.mark.parametrize("half_close", [True, False], ids=["half_close", "never_half_closes"])
def test_a_frame_written_to_the_stamped_endpoint_reaches_the_codex_peer(tmp_path, monkeypatch, half_close):
    seen = []

    async def go():
        r = _router(tmp_path, monkeypatch)

        async def inbound(peer, frame):
            seen.append((peer, frame["message"]["content"]))

        monkeypatch.setattr(r, "handle_inbound", inbound)
        reg, server, endpoint = await _serve_face(r, tmp_path)
        try:
            answer = await asyncio.to_thread(_write_frame, endpoint, reg, _frame("reply-nonce-1"), half_close)
            await asyncio.sleep(0.05)
        finally:
            server.close()
            await asyncio.gather(*r.tasks, return_exceptions=True)
        assert answer is not None, "the face never answered the sender"
        assert json.loads(answer) == {"ok": True}

    asyncio.run(go())
    assert seen == [(NAME, "reply-nonce-1")]


def _write_in_parts(endpoint, reg, frame, parts, gap_s, wait_s=3.0):
    """Write the auth header, then the frame bytes in `parts` pieces `gap_s` apart; return the first reply line or None."""
    s = socket.socket(socket.AF_UNIX)
    s.settimeout(wait_s)
    try:
        s.connect(endpoint)
        raw = json.dumps(frame).encode() + b"\n"
        s.sendall(json.dumps({"type": "auth", "token": reg.token}).encode() + b"\n")
        step = max(1, len(raw) // parts)
        chunks = [raw[i:i + step] for i in range(0, len(raw), step)]
        for chunk in chunks:
            s.sendall(chunk)
            time.sleep(gap_s)
        try:
            return s.recv(4096).split(b"\n", 1)[0] or None
        except socket.timeout:
            return None
    finally:
        s.close()


@pytest.mark.parametrize("parts,gap_s", [(1, pr.FACE_FRAME_IDLE_S * 2), (3, pr.FACE_FRAME_IDLE_S * 1.6)],
                         ids=["frame_after_idle_window", "partial_frame_across_idle_window"])
def test_a_frame_arriving_late_or_in_pieces_is_delivered_whole_once(tmp_path, monkeypatch, parts, gap_s):
    seen = []

    async def go():
        r = _router(tmp_path, monkeypatch)

        async def inbound(peer, frame):
            seen.append(frame["message"]["content"])

        monkeypatch.setattr(r, "handle_inbound", inbound)
        reg, server, endpoint = await _serve_face(r, tmp_path)
        try:
            answer = await asyncio.to_thread(_write_in_parts, endpoint, reg, _frame("late-nonce"), parts, gap_s)
            await asyncio.sleep(0.05)
        finally:
            server.close()
            await asyncio.gather(*r.tasks, return_exceptions=True)
        assert answer is not None and json.loads(answer) == {"ok": True}

    asyncio.run(go())
    assert seen == ["late-nonce"]


def test_a_sender_without_the_face_key_is_still_refused_in_writing(tmp_path, monkeypatch):
    async def go():
        r = _router(tmp_path, monkeypatch)
        reg, server, endpoint = await _serve_face(r, tmp_path)
        wrong = SimpleNamespace(token="0" * 32)
        try:
            answer = await asyncio.to_thread(_write_frame, endpoint, wrong, _frame(), False)
        finally:
            server.close()
        assert answer is not None and json.loads(answer)["ok"] is False

    asyncio.run(go())


def test_a_blank_liveness_probe_gets_no_answer_and_a_closed_connection(tmp_path, monkeypatch):
    async def go():
        r = _router(tmp_path, monkeypatch)
        reg, server, endpoint = await _serve_face(r, tmp_path)

        def probe():
            s = socket.socket(socket.AF_UNIX)
            s.settimeout(3)
            s.connect(endpoint)
            s.shutdown(socket.SHUT_WR)
            try:
                return s.recv(10)
            finally:
                s.close()

        try:
            assert await asyncio.to_thread(probe) == b""
        finally:
            server.close()

    asyncio.run(go())


def test_a_peer_send_whose_listener_the_fd_budget_refused_is_a_typed_error(tmp_path, monkeypatch):
    async def go():
        r = _router(tmp_path, monkeypatch)
        r.fd_unbound.add(NAME)
        stamped = []

        async def rebind(address):
            return None

        async def deliver(peer, endpoint, frame):
            stamped.append(frame["from"])

        monkeypatch.setattr(r, "_fd_rebind", rebind)
        monkeypatch.setattr(r, "_deliver_as_peer", deliver)
        monkeypatch.setattr(r, "resolve_send_target", lambda to: {"ok": True, "endpoint": "/tmp/claude.sock"})
        monkeypatch.setattr(r, "relay_route", lambda ep, to: (ep, None))
        out = await r._peer_send_to_session(NAME, CLAUDE, "hello")
        assert out["ok"] is False and "no listener bound" in out["error"] and NAME in out["error"]
        assert stamped == []

    asyncio.run(go())


def test_a_bound_peer_send_stamps_the_endpoint_the_face_listens_on(tmp_path, monkeypatch):
    async def go():
        r = _router(tmp_path, monkeypatch)
        stamped = []

        async def deliver(peer, endpoint, frame):
            stamped.append(frame["from"])

        monkeypatch.setattr(r, "_deliver_as_peer", deliver)
        monkeypatch.setattr(r, "resolve_send_target", lambda to: {"ok": True, "endpoint": "/tmp/claude.sock"})
        monkeypatch.setattr(r, "relay_route", lambda ep, to: (ep, None))
        out = await r._peer_send_to_session(NAME, CLAUDE, "hello")
        assert out["ok"] is True
        assert stamped == [f"uds:{r.endpoint_of(NAME)}"]

    asyncio.run(go())


def test_an_active_tui_held_codex_flushes_held_messages_at_its_next_echo(tmp_path, monkeypatch):
    queue = []

    async def adapter(peer, text):
        started = asyncio.get_running_loop().create_future()
        queue.append((text, started))
        if peer["on_queued"] is not None:
            peer["on_queued"]()
        await started
        peer["on_echoed"]()
        return "reply"

    async def refuse_steer(peer, text):
        return None

    async def spin(n=40):
        for _ in range(n):
            await asyncio.sleep(0.005)

    async def go():
        r = _router(tmp_path, monkeypatch, tui=True)
        r.adapters["codex"] = adapter
        r.adapters["codex_steer"] = refuse_steer
        first = asyncio.create_task(r._dispatch({"op": "send", "to": NAME, "text": "one", "as": "g-em"}))
        await spin()
        held = await r._dispatch({"op": "send", "to": NAME, "text": "two", "as": "g-em"})
        assert held["held"] is True and r.codex_pending(NAME)["pending"] == 2
        text, started = queue.pop(0)
        started.set_result(None)
        await spin()
        assert r.codex_pending(NAME)["pending"] == 1
        assert [t for t, _ in queue] and "two" in queue[0][0]
        text, started = queue.pop(0)
        started.set_result(None)
        await spin()
        await first
        assert r.codex_pending(NAME)["pending"] == 0
        for t in list(r.tasks):
            t.cancel()
        await asyncio.gather(*r.tasks, return_exceptions=True)

    asyncio.run(go())
