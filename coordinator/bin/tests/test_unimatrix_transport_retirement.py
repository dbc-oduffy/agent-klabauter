import asyncio
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

import psutil
import pytest


spec = importlib.util.spec_from_file_location("transport_retirement_router",
                                              Path(__file__).resolve().parents[1] / "unimatrix-peer-router.py")
router = importlib.util.module_from_spec(spec)
spec.loader.exec_module(router)


PEER_ENDPOINTS = set()


@pytest.fixture(autouse=True)
def peer_endpoints_listen(monkeypatch):
    """The fixture sessions have no listener, and Windows resolution skips a row whose pipe is absent."""
    transport = router._transport()
    real = transport.endpoint_exists
    monkeypatch.setattr(transport, "endpoint_exists",
                        lambda endpoint: endpoint in PEER_ENDPOINTS or real(endpoint))
    yield
    PEER_ENDPOINTS.clear()


def session(directory, name, sid, pid):
    endpoint = router.endpoint_path(sid, directory.parent / "eps")
    PEER_ENDPOINTS.add(endpoint)
    path = directory / (sid + ".json")
    path.write_text(json.dumps({"name": name, "sessionId": sid, "pid": pid,
                                "messagingSocketPath": endpoint}), encoding="utf-8")
    return path, endpoint


async def until(predicate):
    async with asyncio.timeout(4):
        while not predicate():
            await asyncio.sleep(0.01)


@pytest.mark.parametrize("exit_kind", ["graceful", "crash"])
def test_quiet_scan_retires_exact_gone_session_and_keeps_live_return(monkeypatch, exit_kind):
    monkeypatch.setattr(router, "LEG_SCAN_SECONDS", 0.03)

    async def no_prune(self):
        return None
    monkeypatch.setattr(router.Router, "_prune_gone_peers", no_prune)

    async def run(root):
        sessions = root / "sessions"
        sessions.mkdir()
        r = router.Router([], sessions_dir=sessions, state_dir=root / "state", endpoint_dir=root / "eps")
        counted, reconcile = asyncio.Event(), r._reconcile_transports

        async def after_the_count() -> None:
            await counted.wait()
            await reconcile()
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"],
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        gone, _ = session(sessions, "sender", "old", child.pid)
        session(sessions, "target", "dest", os.getpid())
        await r.start()
        monkeypatch.setattr(r, "_reconcile_transports", after_the_count)
        sink = None
        count = psutil.Process().num_fds if os.name != "nt" else None
        try:
            dead = await r._transport_face("sender", "target")
            _, oldreg = r.transport_servers[dead]
            receipt = root / "state" / "transport-origins" / (dead + ".json")
            if exit_kind == "graceful":
                gone.unlink()
            else:
                child.kill()
                child.wait()
            _, survivor_ep = session(sessions, "sender", "replacement", os.getpid())
            # Windows delivery refuses a registered recipient that has no key file.
            key = sessions / router._roster().key_name(os.getpid(), survivor_ep)
            key.write_text(json.dumps({"peerToken": "survivor-token"}), encoding="utf-8")
            received = asyncio.Queue()
            async def accept(reader, writer):
                frame = json.loads(await reader.readline())
                if frame.get("type") == "auth":  # the Windows pipe server consumes this line itself
                    frame = json.loads(await reader.readline())
                received.put_nowait(frame)
                writer.close()
            sink = await router.start_private_server(accept, survivor_ep)
            alive = await r._transport_face("sender", "target")
            assert alive != dead
            before = count() if count else None
            counted.set()
            await until(lambda: dead not in r.transport_servers)
            assert alive in r.transport_servers and dead not in r.transport_origins
            assert not receipt.exists() and not Path(oldreg.entry).exists() and not Path(oldreg.key).exists()
            assert not router._transport().endpoint_exists(oldreg.endpoint)
            if count:
                await until(lambda: count() < before)  # the running scan holds files open for a moment
            named = await r._dispatch({"op": "resolve", "name": alive})
            assert named["ok"] and named["endpoint"] == r.endpoint_of(alive)
            token = router._roster().recipient_token(named["endpoint"], sessions)
            auth = (json.dumps({"type": "auth", "token": token}) + "\n").encode()
            frame = router._contract().build_frame(r.resolve_sender("target"), "target", "verified return")
            ack = await asyncio.to_thread(router.request_line, named["endpoint"], frame, 2, auth)
            assert ack["ok"]
            delivered = await asyncio.wait_for(received.get(), 2)
            assert "verified return" in delivered["message"]["content"]
        finally:
            if sink:
                sink.close()
            if child.poll() is None:
                child.kill()
                child.wait()
            await r.stop()

    with tempfile.TemporaryDirectory(prefix="um-", dir=None if os.name == "nt" else "/tmp") as tmp:
        asyncio.run(run(Path(tmp)))


def test_retirement_waits_for_accepted_inbound_work(tmp_path, monkeypatch):
    async def run(endpoints):
        sessions = tmp_path / "sessions"
        sessions.mkdir()
        source, _ = session(sessions, "one", "original", os.getpid())
        session(sessions, "two", "target", os.getpid())
        r = router.Router([], sessions_dir=sessions, state_dir=tmp_path / "state", endpoint_dir=endpoints)
        gate = asyncio.Event()
        async def busy(peer, frame):
            await gate.wait()
        monkeypatch.setattr(r, "handle_transport_inbound", busy)
        await r.start()
        try:
            name = await r._transport_face("one", "two")
            assert await r._dispatch({"op": "inbound", "peer": name, "frame": {}}) == {"ok": True}
            source.unlink()
            await r._reconcile_transports()
            assert name in r.transport_servers
            gate.set()
            await until(lambda: name not in r.transport_sending)
            await r._reconcile_transports()
            assert name not in r.transport_servers
        finally:
            gate.set()
            await r.stop()

    with tempfile.TemporaryDirectory(prefix="um-", dir=None if os.name == "nt" else "/tmp") as endpoints:
        asyncio.run(run(endpoints))


def test_restart_discards_stale_receipt_before_any_physical_bind(monkeypatch):
    async def run(root):
        sessions = root / "sessions"
        sessions.mkdir()
        def new():
            return router.Router([], sessions_dir=sessions, state_dir=root / "state", endpoint_dir=root / "eps")
        old, _ = session(sessions, "one", "original", os.getpid())
        session(sessions, "two", "other", os.getpid())
        r = new()
        await r.start()
        try:
            face = await r._transport_face("one", "two")
        finally:
            await r.stop()
        old.unlink()
        session(sessions, "one", "replacement", os.getpid())
        r = new()
        async def unexpected(name):
            pytest.fail(f"restored stale route {name}")
        monkeypatch.setattr(r, "_bind_transport_face", unexpected)
        await r.start()
        try:
            assert face not in r.transport_origins and face not in r.transport_servers
            assert not (root / "state" / "transport-origins" / (face + ".json")).exists()
        finally:
            await r.stop()

    with tempfile.TemporaryDirectory(prefix="um-", dir=None if os.name == "nt" else "/tmp") as tmp:
        asyncio.run(run(Path(tmp)))


def test_missing_far_projection_releases_listener_and_only_same_session_restores_it(tmp_path):
    async def run(endpoints):
        sessions = tmp_path / "sessions"
        sessions.mkdir()
        session(sessions, "source", "local-id", os.getpid())
        far, _ = session(sessions, "far", "remote-id", os.getpid())
        row = {**json.loads(far.read_text()), "box": "other-box", "unimatrixBox": "other-box"}
        far.write_text(json.dumps(row))
        r = router.Router([], sessions_dir=sessions, state_dir=tmp_path / "state", endpoint_dir=endpoints)
        await r.start()
        try:
            name = await r._transport_face("source", "far")
            old = r.transport_servers[name][1].token
            far.unlink()
            await r._reconcile_transports()
            assert name not in r.transport_servers and name in r.transport_origins
            far.write_text(json.dumps({**row, "sessionId": "wrong"}))
            await r._reconcile_transports()
            assert name not in r.transport_servers
            far.write_text(json.dumps(row))
            await r._reconcile_transports()
            assert name in r.transport_servers and r.transport_servers[name][1].token != old
        finally:
            await r.stop()

    with tempfile.TemporaryDirectory(prefix="um-", dir=None if os.name == "nt" else "/tmp") as endpoints:
        asyncio.run(run(endpoints))


def test_incomplete_local_snapshot_cannot_revoke_a_verified_binding(tmp_path):
    async def run(endpoints):
        sessions = tmp_path / "sessions"
        sessions.mkdir()
        source, _ = session(sessions, "source", "alive", os.getpid())
        session(sessions, "target", "another", os.getpid())
        r = router.Router([], sessions_dir=sessions, state_dir=tmp_path / "state", endpoint_dir=endpoints)
        await r.start()
        try:
            name = await r._transport_face("source", "target")
            persistent = tmp_path / "state" / "transport-origins" / (name + ".json")
            original = source.read_text()
            source.write_text("{")
            await r._reconcile_transports()
            assert name in r.transport_servers and persistent.exists()
            source.write_text(original)
            await r._reconcile_transports()
            assert name in r.transport_servers and persistent.exists()
        finally:
            await r.stop()

    with tempfile.TemporaryDirectory(prefix="um-", dir=None if os.name == "nt" else "/tmp") as endpoints:
        asyncio.run(run(endpoints))


def test_far_return_receipt_expires_only_on_continued_complete_exports(tmp_path, monkeypatch):
    from types import SimpleNamespace

    async def run(endpoints):
        sessions = tmp_path / "sessions"
        sessions.mkdir()
        session(sessions, "source", "local-id", os.getpid())
        files = {}
        for sid in ("departed", "active"):
            path, _ = session(sessions, sid, sid, os.getpid())
            path.write_text(json.dumps({**json.loads(path.read_text()), "box": "far", "unimatrixBox": "far"}))
            files[sid] = path
        r = router.Router([], sessions_dir=sessions, state_dir=tmp_path / "state", endpoint_dir=endpoints)
        roster = router._roster()
        monkeypatch.setattr(roster, "FAR_SEEN_MAX_AGE_SECONDS", 0.025)
        cfg = SimpleNamespace(remote="far", key="fixture", tunnel_remote=None)
        owner = roster.supervisor_fields()
        await r.start()
        try:
            gone = await r._transport_face("source", "departed")
            live = await r._transport_face("source", "active")
            files["departed"].unlink()
            async def sync(inventory=None, **override):
                request = roster.mirror_request({}, cfg, owner, [], inventory=inventory)
                return await r._sync_mirrors({**request, **override})
            exported = [{"entry": {"name": "same-alias", "sessionId": sid}}
                        for sid in ("departed", "active")]
            assert (await sync(roster.far_inventory(exported)))["ok"]
            await r._reconcile_transports()
            assert gone in r.transport_origins and gone not in r.transport_servers
            assert (await sync(["active"]))["ok"]
            await asyncio.sleep(0.035)
            assert not (await sync(["active"], owner={}))["ok"]
            await r._reconcile_transports()
            assert gone in r.transport_origins
            assert (await sync())["ok"]
            await r._reconcile_transports()
            assert gone in r.transport_origins
            assert (await sync(["active"]))["ok"]
            await asyncio.sleep(0.035)
            assert (await sync(["active"]))["ok"]
            await r._reconcile_transports()
            assert gone not in r.transport_origins
            assert not (tmp_path / "state" / "transport-origins" / (gone + ".json")).exists()
            assert live in r.transport_servers and live in r.transport_origins
        finally:
            await r.stop()

    with tempfile.TemporaryDirectory(prefix="um-", dir=None if os.name == "nt" else "/tmp") as endpoints:
        asyncio.run(run(endpoints))
