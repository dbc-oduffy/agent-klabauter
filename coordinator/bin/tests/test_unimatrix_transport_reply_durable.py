"""A reply to a far sender's released transport name still reaches the origin session.

Pins both sides: a released far transport name resolves to its origin session, while a gone origin or a
same-named session with another id is refused.
"""
import importlib.util
import json
import os
import re
import time
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("transport_reply_durable_router", BIN / "unimatrix-peer-router.py")
router = importlib.util.module_from_spec(spec)
spec.loader.exec_module(router)

FAR_BOX = "machine-b"
ORIGIN = "vibe-em"
ORIGIN_ADDRESS = f"{ORIGIN}.{FAR_BOX}"
ORIGIN_SID = "sid-far-origin"
FAR_SOCK = "/tmp/cc-socks/cc-msg-" + "d" * 32 + ".sock"
LOCAL_TARGET = "local-target"
LOCAL_SID = "sid-local-target"


def far_row(name=ORIGIN_ADDRESS, sid=ORIGIN_SID, sock=FAR_SOCK):
    return {"name": name, "sessionId": sid, "pid": os.getpid(), "messagingSocketPath": sock,
            "box": FAR_BOX, "unimatrixRemote": f"me@{FAR_BOX}",
            "unimatrixFarSeen": int(time.time() * 1000), "startedAt": int((time.time() - 3600) * 1000)}


def write_row(sessions, row):
    (sessions / (row["sessionId"] + ".json")).write_text(json.dumps(row), encoding="utf-8")


def make_router(tmp_path):
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    r = router.Router([], sessions_dir=sessions, state_dir=tmp_path / "state", endpoint_dir=tmp_path / "eps")
    return r, sessions


def released_binding(r):
    """A saved far-origin return whose face is gone: persisted, loaded on restart, never served."""
    binding = {"source": ORIGIN_ADDRESS, "destination": LOCAL_TARGET,
               "source_id": ["claude", FAR_BOX, ORIGIN_SID], "destination_id": ["claude", router._contract().local_box(), LOCAL_SID]}
    name = r._transport_name(binding)
    receipts = Path(r.state_dir) / "transport-origins"
    receipts.mkdir(parents=True)
    (receipts / (name + ".json")).write_text(json.dumps(binding), encoding="utf-8")
    r._load_transport_origins()
    assert name in r.transport_origins and name not in r.transport_sources
    return name


def far_transport_frame(transport):
    """What a far box's transport face sends when its origin session is unregistered: the face is the `from`."""
    frame = router._contract().build_frame("/tmp/far-face.sock", transport, "ping", from_box=FAR_BOX)
    frame = router.routable_from(frame, transport)
    return router._contract().stamp(frame, transport, "transport", ORIGIN_ADDRESS, 4242, from_box=FAR_BOX)


def trailer_address(text):
    return re.search(r"--to (\S+) '<your reply>'", text).group(1)


def test_origin_session_name_resolves_today(tmp_path):
    r, sessions = make_router(tmp_path)
    write_row(sessions, far_row())
    target = r.resolve_send_target(ORIGIN_ADDRESS)
    assert target["ok"], target
    assert target["endpoint"] == FAR_SOCK


def test_inbound_trailer_names_origin_session_not_transport_name(tmp_path):
    r, _ = make_router(tmp_path)
    transport = f"unimatrix-transport-53dc564d5c-on-{FAR_BOX}"
    _, sender_name, body, reply_to = r._inbound_origin(far_transport_frame(transport), [])
    assert sender_name == transport
    text = router.wrap_inbound(sender_name, body, reply_to)
    assert trailer_address(text) == ORIGIN_ADDRESS


def test_released_transport_name_routes_to_origin_session(tmp_path):
    r, sessions = make_router(tmp_path)
    write_row(sessions, far_row())
    name = released_binding(r)
    target = r.resolve_send_target(name)
    assert target["ok"], target
    assert target["endpoint"] == FAR_SOCK
    assert target["name"] == ORIGIN_ADDRESS


def test_released_transport_name_routes_to_origin_session_on_relay(tmp_path):
    r, sessions = make_router(tmp_path)
    write_row(sessions, far_row())
    name = released_binding(r)
    target = r.resolve_relay_target(name)
    assert target["ok"], target
    assert target["endpoint"] == FAR_SOCK


def test_released_transport_name_with_origin_gone_is_refused(tmp_path):
    r, sessions = make_router(tmp_path)
    name = released_binding(r)
    assert not r.resolve_send_target(name)["ok"]
    assert not r.resolve_relay_target(name)["ok"]


def test_released_transport_name_never_redirects_to_a_same_named_session(tmp_path):
    r, sessions = make_router(tmp_path)
    write_row(sessions, far_row(sid="sid-someone-else"))
    name = released_binding(r)
    assert not r.resolve_send_target(name)["ok"]
    assert not r.resolve_relay_target(name)["ok"]
