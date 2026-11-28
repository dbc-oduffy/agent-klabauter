"""Exercise the router owner and its logical endpoints across process generations."""
import asyncio
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace

import psutil
import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "unimatrix-peer-router.py"
spec = importlib.util.spec_from_file_location("lifecycle_router", SCRIPT)
router = importlib.util.module_from_spec(spec)
spec.loader.exec_module(router)
pytestmark = [pytest.mark.complete, pytest.mark.spawns_process, pytest.mark.cadence]


def _real_children(proc):
    # trap: Windows gives every console process a conhost.exe child, CREATE_NO_WINDOW included.
    return [c for c in proc.children(recursive=True) if c.name().lower() != "conhost.exe"]


def stop_child(proc):
    if proc.poll() is None:
        proc.kill()
    proc.wait(timeout=5)


async def wait_for_owner(processes, state, ctl):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        running = [proc for proc in processes if proc.poll() is None]
        assert running, "all router processes exited before serving control"
        if len(running) == 1:
            try:
                owner = json.loads((state / "router.pid.json").read_text())
                listed = await asyncio.to_thread(router.request_line, ctl, {"op": "list", "as": "cli"}, 1)
            except (OSError, ValueError):
                pass
            else:
                if owner["pid"] == running[0].pid and listed["ok"]:
                    return running[0]
        await asyncio.sleep(0.02)
    pytest.fail("router lock and control endpoint did not converge on one live process")


def test_hub_routes_and_named_replies_survive_owner_restart(tmp_path, monkeypatch):
    sessions = tmp_path / "sessions"
    state = tmp_path / "state"
    sessions.mkdir()
    for key in ("HOME", "USERPROFILE", "COORDINATOR_SETTINGS_HOME", "CODEX_HOME", "GROK_HOME"):
        monkeypatch.setenv(key, str(tmp_path / key))
    monkeypatch.setenv("AGY_BRAIN_DIR", str(tmp_path / "agy" / "brain"))
    roster = router._roster()
    owner = roster.supervisor_fields()
    cfg = SimpleNamespace(remote="127.0.0.2", key=str(tmp_path / "unused-key"), tunnel_remote=None)
    rows = {f"remote-{i}": {"entry": {"pid": i + 1, "name": f"em-{i}", "vendor": "claude",
                                      "sessionId": f"sid-{i}", "messagingSocketPath": f"remote-{i}"}}
            for i in range(50)}

    async def exercise(endpoints, cleanup):
        ctl = router.endpoint_path(router.ROUTER_ENDPOINT_SEED, endpoints)
        argv = [sys.executable, str(SCRIPT), "--sessions-dir", str(sessions),
                "--state-dir", str(state), "--endpoint-dir", endpoints,
                "--peers", str(tmp_path / "peers.json")]
        queues = {}
        addresses = {}
        for name in ("origin", "receiver"):
            endpoint = router.endpoint_path(name, endpoints)
            inbox = asyncio.Queue()

            async def receive(reader, writer, queue=inbox):
                frame = json.loads(await reader.readline())
                if frame.get("type") == "auth":
                    frame = json.loads(await reader.readline())
                queue.put_nowait(frame)
                writer.close()

            server = await router.start_private_server(receive, endpoint)
            reg = router.Registration(name, endpoint, sessions, owner_start=roster.proc_start(os.getpid()))
            reg.write()
            cleanup.callback(reg.remove)
            cleanup.callback(router._unlink, endpoint)
            cleanup.callback(server.close)
            queues[name], addresses[name] = inbox, endpoint

        for generation in range(2):
            processes = []
            for _ in range(2 if generation == 0 else 1):
                proc = subprocess.Popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                cleanup.callback(stop_child, proc)
                processes.append(proc)
            proc = await wait_for_owner(processes, state, ctl)
            assert all(child.returncode != 0 for child in processes if child is not proc)
            hub = psutil.Process(proc.pid)
            assert not _real_children(hub)
            for count in (1, 50, 0):
                selected = dict(list(rows.items())[:count])
                req = roster.mirror_request(selected, cfg, owner, [])
                result = await asyncio.to_thread(router.request_line, ctl, req)
                assert result["ok"], result
                records = [json.loads(p.read_text()) for p in sessions.glob("*.json")]
                routes = [row for row in records if row.get("unimatrixSharedMirror")]
                assert {row["sessionId"] for row in routes} == {f"sid-{i}" for i in range(count)}
                assert all(row["pid"] == proc.pid for row in routes)
                assert not _real_children(hub)

            challenge = f"hub-generation-{generation}"
            reply = await asyncio.to_thread(router.request_line, ctl, {
                "op": "send", "as": "origin", "to": "receiver", "text": challenge})
            assert reply["ok"] and reply["written"], reply
            frame = await asyncio.wait_for(queues["receiver"].get(), 3)
            assert challenge in frame["message"]["content"]
            returned = router._contract().build_frame(addresses["receiver"], "receiver", f"echo {challenge}")
            await asyncio.to_thread(router.deliver, frame["from"].removeprefix("uds:"),
                                    (json.dumps(returned) + "\n").encode(), sessions)
            echo = await asyncio.wait_for(queues["origin"].get(), 3)
            assert f"echo {challenge}" in echo["message"]["content"]
            assert not _real_children(hub)
            assert (await asyncio.to_thread(router.request_line, ctl, {"op": "shutdown"}))["ok"]
            assert await asyncio.to_thread(proc.wait, 10) == 0
            assert not (state / "router.pid.json").exists()
            records = [json.loads(p.read_text()) for p in sessions.glob("*.json")]
            assert all(row["pid"] == os.getpid() for row in records)
            assert not router._transport().endpoint_exists(ctl)
            if os.name != "nt":
                assert {str(p) for p in Path(endpoints).glob("*.sock")} == set(addresses.values())

    async def run(endpoints):
        with ExitStack() as cleanup:
            await exercise(endpoints, cleanup)

    with tempfile.TemporaryDirectory(prefix="um-", dir=None if os.name == "nt" else "/tmp") as endpoints:
        asyncio.run(run(endpoints))
