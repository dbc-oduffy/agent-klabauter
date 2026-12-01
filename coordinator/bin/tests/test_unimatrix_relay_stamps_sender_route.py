"""A relayed message carries the sender's roster route name and repo, and a send to that route is enqueued."""
import asyncio
import importlib.util
import json
import os
import re
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]
SID = "3ccd2f5f-2b11-4c1e-9a77-0d3f6a1b2c4d"
ROUTE = "vibe-example-fleet-1"
FAR_PEER = "mac-peer"


def load(filename, modname):
    spec = importlib.util.spec_from_file_location(modname, BIN / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


router = load("unimatrix-peer-router.py", "relay_stamps_router")
send = load("unimatrix-send.py", "relay_stamps_send")


def write_session(directory, filename, name, endpoint, **extra) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    mirrored = "macSocketPath" in extra
    stamps = {**router._roster().supervisor_fields(), **router._roster().far_seen_fields()} if mirrored else {}
    entry = {"pid": os.getpid(), "name": name, "messagingSocketPath": endpoint, **stamps, **extra}
    (directory / filename).write_text(json.dumps(entry))
    (directory / router._roster().key_name(os.getpid(), endpoint)).write_text(json.dumps({"peerToken": "a" * 32}))


def make_router(tmp_path, monkeypatch):
    monkeypatch.setattr(router._transport(), "endpoint_exists", lambda ep: True)
    sessions = tmp_path / "sessions"
    write_session(sessions, "mirror.json", FAR_PEER, router.endpoint_path("mac-mirror", tmp_path),
                  macSocketPath="/tmp/cc-socks/mac-peer.sock", farPid=80954)
    write_session(sessions, "vibe.json", ROUTE, router.endpoint_path("vibe-face", tmp_path),
                  sessionId=SID, vendor="mistral", cwd="/work/Machine-b")
    r = router.Router([], sessions_dir=sessions, state_dir=tmp_path / "state", endpoint_dir=tmp_path)
    delivered = []

    async def face(source, to):
        return "unimatrix-transport-3ccd2f5f2b-on-machine-b"

    async def deliver(peer, endpoint, frame):
        delivered.append(frame)

    r._transport_face, r._deliver_as_peer = face, deliver
    r.endpoint_of = lambda name: "/tmp/face.sock"
    return r, delivered


def test_vibe_sender_frame_carries_its_route_name_and_repo(tmp_path, monkeypatch):
    r, delivered = make_router(tmp_path, monkeypatch)
    reply = asyncio.run(r._dispatch({"op": "send", "as": "cli", "as_target": SID, "as_session": ROUTE,
                                     "to": FAR_PEER, "text": "memo"}))
    assert reply["ok"], reply
    content = delivered[0]["message"]["content"]
    name = re.search(r'from-name="([^"]+)"', content)[1]
    assert name.partition(".")[0] == ROUTE and "unimatrix-transport" not in name, content
    assert 'from-repo="Machine-b"' in content, content


def test_send_to_the_stamped_route_is_enqueued(tmp_path, monkeypatch):
    r, delivered = make_router(tmp_path, monkeypatch)
    reply = asyncio.run(r._dispatch({"op": "send", "as": "cli", "to": ROUTE, "text": "reply to your memo"}))
    assert reply["ok"] and reply.get("written"), reply
    assert delivered


def test_a_bare_cli_with_no_session_still_stamps_the_transport_face(tmp_path, monkeypatch):
    r, delivered = make_router(tmp_path, monkeypatch)
    reply = asyncio.run(r._dispatch({"op": "send", "as": "cli", "to": FAR_PEER, "text": "memo"}))
    assert reply["ok"], reply
    content = delivered[0]["message"]["content"]
    assert 'from-name="unimatrix-transport-3ccd2f5f2b-on-machine-b"' in content
    assert "from-repo" not in content


def test_an_unresolvable_as_session_is_never_trusted(tmp_path, monkeypatch):
    r, delivered = make_router(tmp_path, monkeypatch)
    reply = asyncio.run(r._dispatch({"op": "send", "as": "cli", "as_session": "group-em-09",
                                     "to": FAR_PEER, "text": "memo"}))
    assert reply["ok"], reply
    assert 'from-name="unimatrix-transport-3ccd2f5f2b-on-machine-b"' in delivered[0]["message"]["content"]


def test_unimatrix_send_from_a_vibe_session_sends_its_route_beside_its_target(monkeypatch):
    from types import SimpleNamespace
    requests = []
    fake = SimpleNamespace(ROUTER_ENDPOINT_SEED="seed", endpoint_path=lambda *a: "ctl",
                           request_line=lambda endpoint, request: requests.append(request) or {"ok": True, "written": True})
    monkeypatch.setattr(send, "_router", lambda: fake)
    monkeypatch.setattr(send, "own_target", lambda *a, **k: SID)
    monkeypatch.setattr(send, "_vibe_route", lambda target: ROUTE if target == SID else "")
    monkeypatch.setattr(send, "own_session_name", lambda *a, **k: "")
    assert send.main(["--to", FAR_PEER, "memo"]) == 0
    assert requests[-1]["as_target"] == SID and requests[-1]["as_session"] == ROUTE


def test_session_route_bound_refuses_an_as_target_that_is_not_the_sessions_own(tmp_path, monkeypatch):
    r, _ = make_router(tmp_path, monkeypatch)
    other = "9e8d7c6b-5a49-4382-9171-0a1b2c3d4e5f"
    assert r._session_route_bound(ROUTE, SID) is True
    assert r._session_route_bound(ROUTE, "") is True
    assert r._session_route_bound(ROUTE, other) is False


def test_a_spoofed_as_session_not_bound_to_its_as_target_is_never_stamped(tmp_path, monkeypatch):
    r, delivered = make_router(tmp_path, monkeypatch)
    other = "9e8d7c6b-5a49-4382-9171-0a1b2c3d4e5f"
    reply = asyncio.run(r._dispatch({"op": "send", "as": "cli", "as_target": other, "as_session": ROUTE,
                                     "to": FAR_PEER, "text": "memo"}))
    assert not delivered and reply["ok"] is False, reply
