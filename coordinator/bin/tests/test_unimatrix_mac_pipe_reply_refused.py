"""Off Windows a Grok leg's reply to a Windows-pipe sender is refused with a clear log line, or relayed through a live mirror row.

Hermetic: tmp_path sessions dir, delivery and the turn monkeypatched; drives Router.handle_inbound.
"""
import asyncio
import importlib.util
import json
import os
import time
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]
PIPE = r"\\.\pipe\LOCAL\cc-msg-machine-a"
MIRROR_EP = "/tmp/cc-test/machine-a-mirror.sock"
SENDER = "group-em-5a.Machine-a"
SID = "11111111-0000-4000-8000-0000000000aa"
GROK = {"name": "grok-a", "vendor": "grok", "target": "conv-1"}


def _load(filename, modname):
    spec = importlib.util.spec_from_file_location(modname, BIN / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


router = _load("unimatrix-peer-router.py", "mac_pipe_reply_router")
transport = _load("_unimatrix/transport.py", "mac_pipe_reply_transport")


def _row(sessions, filename, endpoint, **extra):
    (sessions / filename).write_text(json.dumps({
        "pid": os.getpid(), "name": SENDER, "sessionId": SID, "messagingSocketPath": endpoint, **extra}),
        encoding="utf-8")


def _run(tmp_path, monkeypatch, with_mirror):
    monkeypatch.setattr(router, "_off_windows", lambda: True)
    monkeypatch.setattr(router._transport(), "endpoint_exists", lambda ep: True)
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    _row(sessions, "pipe.json", PIPE)
    if with_mirror:
        _row(sessions, "mirror.json", MIRROR_EP, unimatrixRemote="machine-a-box", box="machine-a-box",
             **router._roster().supervisor_fields(), unimatrixFarSeen=int(time.time() * 1000))
    r = router.Router([GROK], sessions_dir=sessions, state_dir=tmp_path / "state", endpoint_dir=tmp_path / "eps")
    sent, logs = [], []

    async def deliver(peer, endpoint, frame) -> None:
        sent.append(endpoint)

    async def turn(peer, text, addressed=None, *, source_name) -> str:
        return "answer"
    monkeypatch.setattr(r, "_deliver_as_peer", deliver)
    monkeypatch.setattr(r, "turn", turn)
    monkeypatch.setattr(r, "log", lambda *a: logs.append(" ".join(str(x) for x in a)))
    frame = router._contract().build_frame(PIPE, SENDER, "question")
    asyncio.run(r.handle_inbound("grok-a", frame))
    return sent, logs


def test_reply_to_a_pipe_sender_with_no_mirror_is_refused_not_attribute_error(tmp_path, monkeypatch):
    sent, logs = _run(tmp_path, monkeypatch, with_mirror=False)
    assert sent == []
    assert any(line.startswith("REPLY-REFUSED") and "Windows pipe endpoint" in line for line in logs)
    assert not any("POST-FAILED" in line or "AttributeError" in line for line in logs)


def test_reply_to_a_pipe_sender_with_a_live_mirror_row_goes_to_the_mirror_endpoint(tmp_path, monkeypatch):
    sent, logs = _run(tmp_path, monkeypatch, with_mirror=True)
    assert sent == [MIRROR_EP]
    assert not any(line.startswith("REPLY-REFUSED") for line in logs)


def test_pipe_exchange_off_windows_raises_oserror_naming_the_endpoint(monkeypatch):
    monkeypatch.setattr(transport.sys, "platform", "darwin")
    with pytest.raises(OSError, match="Windows pipe endpoint unreachable off Windows") as err:
        transport.pipe_exchange(PIPE, b"x\n", 1)
    assert PIPE in str(err.value)
