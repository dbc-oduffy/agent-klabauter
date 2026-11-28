"""Each local send reads a fresh roster while destination authentication stays live."""
import asyncio
import importlib.util
import json
import os
import tempfile
from pathlib import Path
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / "unimatrix-peer-router.py"
spec = importlib.util.spec_from_file_location("send_lookup_router", SCRIPT)
router = importlib.util.module_from_spec(spec)
spec.loader.exec_module(router)


def test_warm_send_has_one_resolution_snapshot_and_observes_key_collision_removal(tmp_path, monkeypatch):
    for key in ("HOME", "USERPROFILE", "COORDINATOR_SETTINGS_HOME", "CODEX_HOME", "GROK_HOME", "AGY_BRAIN_DIR"):
        monkeypatch.setenv(key, str(tmp_path / key))
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    received = []

    async def receive(reader, writer):
        auth = json.loads(await reader.readline())
        frame = json.loads(await reader.readline())
        received.append((auth["token"], frame["message"]["content"]))
        writer.close()

    async def exercise(endpoints):
        r = router.Router([], sessions_dir=sessions, state_dir=tmp_path / "state", endpoint_dir=endpoints,
                          peers_file=tmp_path / "peers.json")
        await r.start()
        servers = []
        try:
            for name in ("sender", "receiver", "unrelated"):
                endpoint = router.endpoint_path(name, endpoints)
                servers.append(await router.start_private_server(receive, endpoint))
                reg = router.Registration(name, endpoint, sessions, owner_start=r.owner_start)
                reg.data["sessionId"] = f"session-{name}"
                reg.write()
                if name == "receiver":
                    receiver = reg

            async def send(text):
                return await r._dispatch({"op": "send", "as": "sender", "to": "receiver", "text": text})

            assert (await send("first"))["written"]
            receiver.rotate(0)
            with patch.object(r, "_session_rows", wraps=r._session_rows) as snapshots:
                assert (await send("second"))["written"]
                assert snapshots.call_count == 1
            assert received[-1][0] == receiver.token and "second" in received[-1][1]
            collision = {**reg.data, "name": "receiver"}
            Path(reg.entry).write_text(json.dumps(collision))
            assert "ambiguous" in (await send("collision"))["error"]
            reg.remove()
            receiver.remove()
            assert not (await send("gone"))["ok"]
            assert len(received) == 2
        finally:
            for server in servers:
                server.close()
            await r.stop()

    with tempfile.TemporaryDirectory(prefix="um-", dir=None if os.name == "nt" else "/tmp") as endpoints:
        asyncio.run(exercise(endpoints))
