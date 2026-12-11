"""A local (same-box) Codex-origin message carries the sender's registered name as the wrapper reply address.

The frame `from` stays the authenticated face (`face_handler` checks it); only the wrapper's
`<cross-session-message from="...">` is rewritten, so a Claude reply to that address reaches the Codex leg queue.
"""
import asyncio
import importlib.util
import json
import os
import re
import socket
import sys
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]
if str(BIN) not in sys.path:
    sys.path.insert(0, str(BIN))


def _load(filename, name):
    spec = importlib.util.spec_from_file_location(name, BIN / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


pr = _load("unimatrix-peer-router.py", "unimatrix_peer_router_local_reply")

THR = "01a1b6aa-0000-7000-8000-0000000000ef"
NAME = "w-codex-box-1"
ADDRESS = {"schema_version": 1, "provider": "codex", "session_id": THR, "address_version": 1, "name": NAME,
           "box": socket.gethostname()}
WRAPPER_FROM = re.compile(r'<cross-session-message from="([^"]*)"')


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


class FakeLeg:
    """A Codex leg whose adapter records each text the router queues for it."""

    def __init__(self):
        self.queued = []

    async def adapter(self, peer, text):
        self.queued.append(text)
        if peer.get("on_queued"):
            peer["on_queued"]()
        return "ack"


@pytest.fixture
def world(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    (sessions / "em.json").write_text(json.dumps(
        {"name": "em", "pid": os.getpid(), "messagingSocketPath": str(tmp_path / "em.sock"), "startedAt": 1}))
    monkeypatch.setattr(pr, "codex_thread_metadata", lambda h, targets=None: {THR: {}})
    monkeypatch.setattr(pr, "codex_is_sendable_root", lambda row: True)
    leg = FakeLeg()
    bindings = home / "host-sessions" / "codex"
    bindings.mkdir(parents=True)
    (bindings / f"{THR}.json").write_text(json.dumps({**ADDRESS, "role": "em"}), encoding="utf-8")
    r = pr.Router([{"name": NAME, "vendor": "codex", "target": THR, "codexPid": 1, **ADDRESS, "name": NAME}],
                  sessions_dir=sessions,
                  state_dir=tmp_path, endpoint_dir=tmp_path / "eps", adapters={"codex": leg.adapter})
    monkeypatch.setattr(r, "peer_stale", lambda name: False)
    sent = []

    async def capture(peer, endpoint, frame):
        sent.append(frame)
    monkeypatch.setattr(r, "_deliver_as_peer", capture)
    monkeypatch.setattr(r, "_transport_face", lambda source, destination: asyncio.sleep(0, "transport-x"))
    return r, leg, sent


def _reply_address(frame) -> str:
    return WRAPPER_FROM.search(frame["message"]["content"]).group(1)


def _registered_name() -> str:
    return pr._roster().labelled(NAME, socket.gethostname())


def _claude_replies_to(r, address):
    """The Claude session `em` answers the wrapper address, as a SendMessage reply would."""
    return run(r._dispatch({"op": "send", "as": "em", "to": address, "text": "the answer"}))


def test_peer_path_wrapper_names_the_registered_sender_and_the_frame_from_stays_the_face(world):
    r, leg, sent = world
    assert run(r._peer_send_to_session(NAME, "em", "hello"))["ok"] is True
    assert _reply_address(sent[0]) == _registered_name()
    assert sent[0]["from"] == f"uds:{r.endpoint_of(NAME)}"


def test_peer_path_reply_to_the_wrapper_address_lands_in_the_codex_leg_queue(world):
    r, leg, sent = world
    run(r._peer_send_to_session(NAME, "em", "hello"))
    resp = _claude_replies_to(r, _reply_address(sent[0]))
    assert resp.get("ok") is True, resp
    assert any("the answer" in text for text in leg.queued)


def test_transport_path_wrapper_names_the_registered_sender_and_the_frame_from_stays_the_face(world):
    r, leg, sent = world
    resp = run(r._transport_send_to_session(NAME, "em", "hello", bound_target=THR))
    assert resp["ok"] is True, resp
    assert _reply_address(sent[0]) == _registered_name()
    assert sent[0]["from"] != _registered_name() and sent[0]["from"].startswith("uds:")


def test_transport_path_reply_to_the_wrapper_address_lands_in_the_codex_leg_queue(world):
    r, leg, sent = world
    run(r._transport_send_to_session(NAME, "em", "hello", bound_target=THR))
    resp = _claude_replies_to(r, _reply_address(sent[0]))
    assert resp.get("ok") is True, resp
    assert any("the answer" in text for text in leg.queued)


def test_transport_path_keeps_the_face_for_a_sender_that_names_no_session(world):
    # The refusal side: `cli` is no registered session and no roster row, so a name would route to a ghost.
    r, leg, sent = world
    run(r._transport_send_to_session("cli", "em", "hello"))
    assert _reply_address(sent[0]).startswith("uds:")
