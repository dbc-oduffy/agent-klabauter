"""A cross-box send's hand-off notice reaches the sending session after its transport face is released.

Real local endpoints and the router control endpoint; only the bridge's ssh leg is replaced.
"""
import asyncio
import hashlib
import importlib.util
import json
import os
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

BIN = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("sender_notice_origin_router", BIN / "unimatrix-peer-router.py")
router = importlib.util.module_from_spec(spec)
spec.loader.exec_module(router)

FAR_SID = "5a1f0c2e-1111-4222-8333-444455556666"
LOCAL_SID = "7b2e1d3f-1111-4222-8333-444455556666"
FAR = "far.remote"


async def until(predicate):
    async with asyncio.timeout(10):
        while not predicate():
            await asyncio.sleep(0.01)


class Rig:
    """A router with one live local session `sender` and one mirrored far session `far.remote`."""

    def __init__(self, router_, sessions, endpoint):
        self.r = router_
        self.sender_row = sessions / (LOCAL_SID + ".json")
        self.endpoint = endpoint
        self.inbox = []
        self.logged = []
        self.ssh = []
        self.gate = threading.Event()
        self.on_far_leg = lambda: None
        self.fail = False

    def ssh_relay(self, command, data):
        if not command.startswith("send-session"):
            return subprocess.CompletedProcess([], 255, b"", b"ssh: connect to host remote: Connection refused")
        self.ssh.append(command)
        assert self.gate.wait(10)
        self.on_far_leg()
        if self.fail:
            return subprocess.CompletedProcess([], 255, b"", b"ssh: connect to host remote: Connection refused")
        acks = "".join(json.dumps({"ok": True, "digest": hashlib.sha256(line).hexdigest()}) + "\n"
                       for line in data.splitlines())
        return subprocess.CompletedProcess([], 0, acks.encode(), b"")

    async def send(self):
        """What unimatrix-send puts on the control endpoint for a registered session with default arguments."""
        reply = await asyncio.to_thread(router.request_line, self.r.ctl, {
            "op": "send", "to": FAR, "text": "hi", "as": "cli", "as_session": "sender", "as_target": LOCAL_SID})
        assert reply["ok"], reply
        return reply

    def notices(self):
        return [f["message"] for f in self.inbox if isinstance(f.get("message"), str)]

    async def face_gone(self, face):
        """Releases `face` as a full listener set does, once its send has ended."""
        await until(lambda: not self.r.transport_sending.get(face))
        self.r._release_listener_for_room(face)
        assert face not in self.r.transport_servers

    def lost_lines(self):
        return [line for line in self.logged if "sender notice not handed off" in line]


def run(tmp_path, monkeypatch, scenario):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    roster = router._roster()
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    monkeypatch.setattr(roster, "sessions_dir", lambda: str(sessions))

    async def main(endpoints):
        r = router.Router([], sessions_dir=sessions, state_dir=tmp_path / "state", endpoint_dir=endpoints)
        rig = Rig(r, sessions, router.endpoint_path(LOCAL_SID, endpoints))

        async def inbox(reader, writer):
            while line := await reader.readline():
                row = json.loads(line)
                if row.get("type") != "auth":
                    rig.inbox.append(row)
            writer.close()

        original_log = r.log

        def log(*parts):
            rig.logged.append(" ".join(str(p) for p in parts))
            original_log(*parts)

        monkeypatch.setattr(r, "log", log)
        bridge = router._sibling("unimatrix-bridge.py", "unimatrix_bridge")
        monkeypatch.setattr(bridge, "_ssh_relay", rig.ssh_relay)
        sink = await router.start_private_server(inbox, rig.endpoint)
        try:
            rig.sender_row.write_text(json.dumps(
                {"name": "sender", "sessionId": LOCAL_SID, "pid": os.getpid(),
                 "messagingSocketPath": rig.endpoint}), encoding="utf-8")
            (sessions / roster.key_name(os.getpid(), rig.endpoint)).write_text("sender-token", encoding="utf-8")
            await r.start()
            owner = roster.supervisor_fields()
            entry = {**owner, roster.FAR_SOCKET_FIELD: "/far/4242.sock",
                     roster.FAR_SEEN_FIELD: int(time.time() * 1000), "sessionId": FAR_SID,
                     "unimatrixFarName": "far", "name": FAR, "farPid": 4242, "unimatrixRemote": "remote"}
            synced = await r._sync_mirrors({"remote": "remote", "key": "unused", "owner": owner, "routes": [entry]})
            assert synced["ok"], synced
            await scenario(rig)
        finally:
            rig.gate.set()
            if r.tasks:
                await asyncio.wait(set(r.tasks), timeout=10)
            sink.close()
            await r.stop()

    with tempfile.TemporaryDirectory(prefix="um-", dir=None if os.name == "nt" else "/tmp") as endpoints:
        asyncio.run(main(endpoints))


@pytest.mark.parametrize("fail, expected", [(False, "Handed to"), (True, "Hand-off failed")])
def test_notice_reaches_the_sending_session_after_the_face_is_released(tmp_path, monkeypatch, fail, expected):
    async def scenario(rig):
        rig.fail = fail
        reply = await rig.send()
        await rig.face_gone(reply["sender"])
        rig.gate.set()
        await until(lambda: rig.notices() or rig.lost_lines())
        assert rig.lost_lines() == []
        (notice,) = rig.notices()
        assert notice.startswith(expected)

    run(tmp_path, monkeypatch, scenario)


def test_notice_for_a_gone_sending_session_logs_endpoint_and_msg_id(tmp_path, monkeypatch):
    async def scenario(rig):
        rig.on_far_leg = rig.sender_row.unlink
        reply = await rig.send()
        await rig.face_gone(reply["sender"])
        rig.gate.set()
        await until(rig.lost_lines)
        (line,) = rig.lost_lines()
        assert f"endpoint={rig.r.endpoint_of(reply['sender'])} msg_id={reply['msg_id']}: " in line
        assert rig.notices() == []

    run(tmp_path, monkeypatch, scenario)


def test_an_unwritable_notice_logs_endpoint_and_msg_id():
    bridge = router._sibling("unimatrix-bridge.py", "unimatrix_bridge")
    logged = []

    def refuse(endpoint, data):
        raise FileNotFoundError("gone")

    route = SimpleNamespace(endpoint="mirror-ep", deliver=refuse, log=SimpleNamespace(write=logged.append))
    token = bridge._shared_route.set(route)
    try:
        bridge._tell_sender(json.dumps({"from": "uds:sender-ep", "msg_id": "m-1"}).encode(), "text")
        bridge._tell_sender(b"{}", "text")
    finally:
        bridge._shared_route.reset(token)
    assert logged == ["sender notice not handed off: endpoint=sender-ep msg_id=m-1: gone\n",
                      "sender notice not handed off: endpoint=unknown msg_id=unknown: sender unknown\n"]


@pytest.mark.parametrize("source_sid, destination_sid", [(FAR_SID, FAR_SID), (LOCAL_SID, LOCAL_SID), (None, None)])
def test_a_face_without_exactly_one_sending_end_resolves_to_nothing(tmp_path, source_sid, destination_sid):
    r = router.Router([], sessions_dir=tmp_path, state_dir=tmp_path / "state", endpoint_dir=tmp_path)
    r.transport_origins["face"] = {
        "source": "a", "source_id": source_sid and ["claude", "box", source_sid],
        "destination": "b", "destination_id": destination_sid and ["claude", "box", destination_sid]}
    endpoint = r.endpoint_of("face")
    lookup = r._notice_lookup(json.dumps({"from": "uds:" + endpoint}).encode(), {"sessionId": FAR_SID})
    assert lookup(endpoint) == ""


def test_a_sender_known_only_by_target_still_gets_its_notice(tmp_path, monkeypatch):
    r = router.Router([], sessions_dir=tmp_path, state_dir=tmp_path / "state", endpoint_dir=tmp_path)
    r.transport_origins["face"] = {
        "source": "a", "source_id": ["codex", "box", "thread-1"],
        "destination": "b", "destination_id": ["claude", "box", FAR_SID]}
    rows = [{"name": "a", "target": "thread-1", "messagingSocketPath": "a-ep"}]
    monkeypatch.setattr(r, "_session_rows", lambda **_: rows)
    monkeypatch.setattr(r, "resolve_sender", lambda name, *, rows: rows[0]["messagingSocketPath"])
    endpoint = r.endpoint_of("face")
    lookup = r._notice_lookup(json.dumps({"from": "uds:" + endpoint}).encode(), {"sessionId": FAR_SID})
    assert lookup(endpoint) == "a-ep"
    assert r._released_origin_endpoint("face") == ""
    rows[0]["target"] = "thread-2"
    assert lookup(endpoint) == ""


def test_a_session_endpoint_from_is_used_unchanged(tmp_path, monkeypatch):
    async def scenario(rig):
        rig.gate.set()
        (route,) = rig.r.mirror_routes.values()
        frame = router._contract().build_frame(rig.endpoint, "sender", "hi")
        await asyncio.to_thread(router.deliver, route.endpoint, router._wire_frame(frame) + b"\n", rig.r.sessions_dir)
        await until(lambda: rig.notices() or rig.lost_lines())
        assert rig.lost_lines() == []
        assert rig.notices()[0].startswith("Handed to")

    run(tmp_path, monkeypatch, scenario)


def test_a_reused_reverse_face_notifies_the_local_sender_not_the_far_session(tmp_path, monkeypatch):
    async def scenario(rig):
        face = await rig.r._transport_face(FAR, "sender")
        assert rig.r.transport_origins[face]["source"] == FAR
        reply = await rig.send()
        assert reply["sender"] == face
        await rig.face_gone(face)
        rig.gate.set()
        await until(lambda: rig.notices() or rig.lost_lines())
        assert rig.lost_lines() == []
        assert rig.notices()[0].startswith("Handed to")
        assert len(rig.ssh) == 1

    run(tmp_path, monkeypatch, scenario)
