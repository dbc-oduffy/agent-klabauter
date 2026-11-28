import asyncio
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "unimatrix-peer-router.py"
spec = importlib.util.spec_from_file_location("mirror_retirement_router", SCRIPT)
router = importlib.util.module_from_spec(spec)
spec.loader.exec_module(router)
pytestmark = [pytest.mark.complete, pytest.mark.spawns_process, pytest.mark.cadence]


@pytest.mark.skipif(os.name == "nt", reason="SIGKILL and leftover Unix socket inodes")
def test_restart_reaps_crashed_shared_mirrors_without_far_poll(tmp_path, monkeypatch):
    for var in ("HOME", "USERPROFILE", "COORDINATOR_SETTINGS_HOME", "CODEX_HOME", "GROK_HOME"):
        monkeypatch.setenv(var, str(tmp_path / var))
    sessions, state = tmp_path / "sessions", tmp_path / "state"
    sessions.mkdir()
    roster = router._roster()
    cfg = SimpleNamespace(remote="127.0.0.2", key="fixture", tunnel_remote=None)

    async def run(endpoints):
        hub = subprocess.Popen([sys.executable, str(SCRIPT), "--sessions-dir", str(sessions),
                                "--state-dir", str(state), "--endpoint-dir", endpoints,
                                "--peers", str(tmp_path / "peers.json")])
        supervisor = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        new = router.Router([], sessions_dir=sessions, state_dir=state, endpoint_dir=endpoints)
        replacement = None
        try:
            async with asyncio.timeout(5):
                while not router._transport().endpoint_exists(new.ctl):
                    assert hub.poll() is None
                    await asyncio.sleep(0.01)
            owner = {"unimatrixRosterPid": supervisor.pid, "unimatrixRosterProcStart": roster.proc_start(supervisor.pid)}
            names = ["dead", "legacy", "replaced", "regular", "tampered", "reused"]
            rows = {name: {"entry": {"name": name, "sessionId": name, "pid": 5, "messagingSocketPath": name}}
                    for name in names}
            request = roster.mirror_request(rows, cfg, owner, [])
            assert (await asyncio.to_thread(router.request_line, new.ctl, request))["ok"]
            hub.kill()
            hub.wait(timeout=5)
            supervisor.terminate()
            supervisor.wait(timeout=5)
            by_name = {}
            foreign = tmp_path / "keep"
            foreign.write_text("unrelated")
            for path in sessions.glob("*.json"):
                row = json.loads(path.read_text())
                name = row["sessionId"]
                endpoint = Path(row["messagingSocketPath"])
                key = sessions / roster.key_name(hub.pid, str(endpoint))
                by_name[name] = path, key, endpoint
                assert key.is_file() and endpoint.is_socket()
                if name == "legacy":
                    del row["unimatrixLocalSocketId"]
                    path.write_text(json.dumps(row))
                elif name == "replaced":
                    async def serve(reader, writer):
                        writer.write(b"alive\n")
                        await writer.drain()
                        writer.close()
                    replacement = await router.start_private_server(serve, str(endpoint))
                elif name == "regular":
                    endpoint.unlink()
                    endpoint.write_text("unrelated socket replacement")
                elif name == "tampered":
                    row["messagingSocketPath"] = str(foreign)
                    path.write_text(json.dumps(row))
                elif name == "reused":
                    row["pid"] = os.getppid()
                    row["procStart"] = "older-birth"
                    cred = {**json.loads(key.read_text()), "procStart": row["procStart"]}
                    new_key = sessions / roster.key_name(row["pid"], str(endpoint))
                    key.rename(new_key)
                    new_key.write_text(json.dumps(cred))
                    new_path = path.with_name(str(row["pid"]) + "." + path.name.partition(".")[2])
                    path.rename(new_path)
                    path = new_path
                    path.write_text(json.dumps(row))
                    by_name[name] = path, new_key, endpoint
            await new.start()
            for name in ("dead", "legacy"):
                assert not any(p.exists() for p in by_name[name])
            for name in ("regular", "replaced"):
                path, key, ep = by_name[name]
                assert not path.exists() and not key.exists() and ep.exists()
            assert by_name["regular"][2].read_text() == "unrelated socket replacement"
            reader, writer = await asyncio.open_unix_connection(str(by_name["replaced"][2]))
            assert await reader.readline() == b"alive\n"
            writer.close()
            await writer.wait_closed()
            assert foreign.read_text() == "unrelated"
            assert all(p.exists() for name in ("tampered", "reused") for p in by_name[name])
        finally:
            if replacement:
                replacement.close()
            await new.stop()
            for child in (supervisor, hub):
                if child.poll() is None:
                    child.kill()
                    child.wait(timeout=5)

    with tempfile.TemporaryDirectory(prefix="um-", dir="/tmp") as endpoints:
        asyncio.run(run(endpoints))
