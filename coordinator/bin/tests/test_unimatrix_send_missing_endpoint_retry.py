"""A send whose target endpoint goes missing between resolve and open is re-resolved and retried once.

Real local endpoints and the router control endpoint; `deliver` is wrapped to move or remove the target just
before it is opened.
"""
import asyncio
import concurrent.futures
import importlib.util
import json
import os
import tempfile
import time
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("missing_endpoint_retry_router", BIN / "unimatrix-peer-router.py")
router = importlib.util.module_from_spec(spec)
spec.loader.exec_module(router)

TARGET_SID = "5a1f0c2e-1111-4222-8333-444455556666"
OTHER_SID = "9c3d2e4a-1111-4222-8333-444455556666"
SENDER_SID = "7b2e1d3f-1111-4222-8333-444455556666"


class Rig:
    """A router with a live session `sender` and a live session `target` whose endpoint a test can move."""

    def __init__(self, router_, sessions, endpoints, roster):
        self.r, self.sessions, self.endpoints, self.roster = router_, sessions, endpoints, roster
        self.servers, self.inboxes, self.opens = {}, {}, []
        self.on_open = []
        self.loop = asyncio.get_running_loop()

    def endpoint(self, label):
        return router.endpoint_path(label, self.endpoints)

    async def serve(self, label):
        endpoint = self.endpoint(label)
        inbox = self.inboxes[endpoint] = []

        async def receive(reader, writer):
            while line := await reader.readline():
                row = json.loads(line)
                if row.get("type") != "auth":
                    inbox.append(row)
            writer.close()

        self.servers[endpoint] = await router.start_private_server(receive, endpoint)
        return endpoint

    def register(self, name, sid, endpoint):
        (self.sessions / (name + ".json")).write_text(json.dumps(
            {"name": name, "sessionId": sid, "pid": os.getpid(), "messagingSocketPath": endpoint}), encoding="utf-8")
        (self.sessions / self.roster.key_name(os.getpid(), endpoint)).write_text(name + "-token", encoding="utf-8")

    def drop(self, endpoint):
        """Close the server at `endpoint`, from the delivering worker thread."""
        closed = concurrent.futures.Future()

        def close():
            self.servers.pop(endpoint).close()
            self.loop.call_later(0.05, closed.set_result, None)

        self.loop.call_soon_threadsafe(close)
        closed.result(10)

    async def send(self, sender="sender"):
        return await asyncio.to_thread(router.request_line, self.r.ctl, {
            "op": "send", "to": "target", "text": "hi", "as": sender,
            **({"as_session": "sender", "as_target": SENDER_SID} if sender == "sender" else {})}, 30)

    async def received(self, endpoint):
        deadline = time.monotonic() + 10
        while not self.inboxes[endpoint] and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.1)
        return self.inboxes[endpoint]


def run(tmp_path, monkeypatch, scenario):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    roster = router._roster()
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    monkeypatch.setattr(roster, "sessions_dir", lambda: str(sessions))
    real_deliver = router.deliver

    async def main(endpoints):
        r = router.Router([], sessions_dir=sessions, state_dir=tmp_path / "state", endpoint_dir=endpoints)
        rig = Rig(r, sessions, endpoints, roster)

        def deliver(endpoint, data, sessions_dir=None):
            rig.opens.append(endpoint)
            if rig.on_open:
                rig.on_open.pop(0)(endpoint)
            return real_deliver(endpoint, data, sessions_dir)

        monkeypatch.setattr(router, "deliver", deliver)
        try:
            rig.register("sender", SENDER_SID, await rig.serve("sender"))
            rig.register("target", TARGET_SID, await rig.serve("old"))
            await r.start()
            await scenario(rig)
        finally:
            for server in rig.servers.values():
                server.close()
            await r.stop()

    with tempfile.TemporaryDirectory(prefix="um-", dir=None if os.name == "nt" else "/tmp") as endpoints:
        asyncio.run(main(endpoints))


def moves_to(rig, endpoint, sid=TARGET_SID):
    def hook(old):
        rig.register("target", sid, endpoint)
        rig.drop(old)

    return hook


def test_a_target_that_moved_is_delivered_exactly_once(tmp_path, monkeypatch):
    async def scenario(rig):
        old, new = rig.endpoint("old"), await rig.serve("new")
        rig.on_open = [moves_to(rig, new)]
        reply = await rig.send()
        assert reply["ok"], reply
        (frame,) = await rig.received(new)
        assert frame["msg_id"] == reply["msg_id"]
        assert rig.inboxes[old] == []
        assert rig.opens == [old, new]

    run(tmp_path, monkeypatch, scenario)


def test_a_target_that_moved_and_is_missing_again_fails_after_two_opens(tmp_path, monkeypatch):
    async def scenario(rig):
        old, new = rig.endpoint("old"), await rig.serve("new")
        rig.on_open = [moves_to(rig, new), rig.drop]
        reply = await rig.send()
        assert not reply["ok"]
        assert "target" in reply["error"] and new in reply["error"]
        assert rig.opens == [old, new]

    run(tmp_path, monkeypatch, scenario)


def test_an_unmoved_missing_target_fails_after_one_open(tmp_path, monkeypatch):
    async def scenario(rig):
        old = rig.endpoint("old")
        rig.on_open = [rig.drop]
        reply = await rig.send()
        assert not reply["ok"]
        assert reply["error"].startswith("transport delivery to target failed") and old in reply["error"]
        assert rig.opens == [old]

    run(tmp_path, monkeypatch, scenario)


def test_a_different_session_under_the_same_name_is_not_written_to(tmp_path, monkeypatch):
    async def scenario(rig):
        old, new = rig.endpoint("old"), await rig.serve("new")
        rig.on_open = [moves_to(rig, new, OTHER_SID)]
        reply = await rig.send()
        assert not reply["ok"]
        assert rig.opens == [old]
        assert rig.inboxes[new] == []

    run(tmp_path, monkeypatch, scenario)


def test_a_non_missing_error_is_not_retried(tmp_path, monkeypatch):
    async def scenario(rig):
        old, new = rig.endpoint("old"), await rig.serve("new")

        def refuse(_endpoint):
            rig.register("target", TARGET_SID, new)
            raise RuntimeError("refused: no")

        rig.on_open = [refuse]
        reply = await rig.send()
        assert not reply["ok"] and "refused: no" in reply["error"]
        assert rig.opens == [old]

    run(tmp_path, monkeypatch, scenario)


def test_the_senders_own_missing_face_is_not_retried(tmp_path, monkeypatch):
    async def scenario(rig):
        async def unbound(_source, _destination):
            return "gone-face"

        handed = []
        real = rig.r._deliver_as_peer

        async def counted(peer, endpoint, frame):
            handed.append(endpoint)
            await real(peer, endpoint, frame)

        monkeypatch.setattr(rig.r, "_transport_face", unbound)
        monkeypatch.setattr(rig.r, "_deliver_as_peer", counted)
        reply = await rig.send()
        assert not reply["ok"] and "sender face" in reply["error"]
        assert handed == [rig.endpoint("old")]

    run(tmp_path, monkeypatch, scenario)


def test_a_refusing_target_that_moved_is_retried(tmp_path, monkeypatch):
    async def scenario(rig):
        old, new = rig.endpoint("old"), await rig.serve("new")

        def refuse(_endpoint):
            rig.register("target", TARGET_SID, new)
            raise ConnectionRefusedError("nobody is listening")

        rig.on_open = [refuse]
        reply = await rig.send()
        assert reply["ok"], reply
        assert len(await rig.received(new)) == 1
        assert rig.opens == [old, new]

    run(tmp_path, monkeypatch, scenario)


def test_a_face_answering_endpoint_missing_reads_as_a_missing_target(tmp_path, monkeypatch):
    r = router.Router([], sessions_dir=tmp_path, state_dir=tmp_path / "state", endpoint_dir=tmp_path)
    monkeypatch.setattr(router._roster(), "authenticated_data", lambda *_: b"")
    monkeypatch.setattr(router, "request_line", lambda *_: {"ok": False, "endpoint_missing": True})
    with pytest.raises(FileNotFoundError) as caught:
        asyncio.run(r._deliver_as_peer("pal", "target-endpoint", {}))
    assert not hasattr(caught.value, "own_face")


@pytest.mark.parametrize("moved", [True, False])
def test_the_peer_face_path_behaves_the_same(tmp_path, monkeypatch, moved):
    async def scenario(rig):
        old, new = rig.endpoint("old"), await rig.serve("new")
        rig.on_open = [moves_to(rig, new) if moved else rig.drop]
        rig.r.peers["pal"] = {"name": "pal", "vendor": "codex", "target": OTHER_SID}
        rig.r.transport_servers["pal"] = None
        try:
            reply = await rig.send("pal")
        finally:
            rig.r.peers.pop("pal", None)
            rig.r.transport_servers.pop("pal", None)
        if moved:
            assert reply["ok"], reply
            assert len(await rig.received(new)) == 1
            assert rig.opens == [old, new]
        else:
            assert not reply["ok"] and old in reply["error"]
            assert rig.opens == [old]

    run(tmp_path, monkeypatch, scenario)
