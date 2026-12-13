"""A hub router restart leaves the far rows listed and sendable after one roster poll.

Generation A (a child process) serves a far mirror route and dies without cleanup; generation B is a fresh
router over the same registry. One real `sync_shared` poll (the roster supervisor's own code, its control call
pointed at B) must publish the far row live, and `resolve_send_target` must hand back an endpoint rather than
"no session is registered under the name". A failure names the half that failed and the gate held recovery.
"""
import asyncio
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

pytestmark = pytest.mark.spawns_process

BIN = Path(__file__).resolve().parents[1]
REMOTE, FAR_SOCK = "example-operator@far-lan", "/far/cc-socks/cc-msg-7f44.sock"
FAR_NAME, SID = "agent-klabauter-7f44", "7f44aaaa-0000-4000-8000-000000000001"
NAME = f"{FAR_NAME}.far-lan"  # the hub lists a far row under its box-qualified name


def _load(filename, modname):
    spec = importlib.util.spec_from_file_location(modname, BIN / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


router = _load("unimatrix-peer-router.py", "router_restart_far_router")
roster = router._roster()

GENERATION_A = r"""
import asyncio, importlib.util, json, os, sys
from pathlib import Path
bin_dir, sessions, state, endpoints, request = sys.argv[1:6]
spec = importlib.util.spec_from_file_location("gen_a_router", Path(bin_dir) / "unimatrix-peer-router.py")
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
mod._roster().sessions_dir = lambda: sessions

async def main():
    hub = mod.Router([], sessions_dir=sessions, state_dir=state, endpoint_dir=endpoints)
    await hub.start()
    answer = await hub._sync_mirrors(json.loads(request))
    sys.stdout.write(json.dumps(answer) + "\n")
    sys.stdout.flush()
    os._exit(0)

asyncio.run(main())
"""


def _far_rows():
    entry = {"pid": 7044, "name": FAR_NAME, "messagingSocketPath": FAR_SOCK, "sessionId": SID, "vendor": "claude"}
    return {FAR_SOCK: {"entry": entry, "key": "K"}}


@pytest.fixture
def world(tmp_path, monkeypatch):
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    monkeypatch.setattr(roster, "sessions_dir", lambda: str(sessions))
    monkeypatch.setattr(roster, "live_sessions", lambda: [])
    monkeypatch.setattr(roster, "remote_ip", lambda remote: "")
    monkeypatch.setattr(roster, "learn_address_box", lambda remote, entries: None)
    cfg = roster.parse_args([str(tmp_path / "bridge.log"), "--remote", REMOTE, "--key", "k"])
    with tempfile.TemporaryDirectory(dir="/tmp" if os.name != "nt" else None) as endpoints:
        yield sessions, tmp_path / "state", Path(endpoints), cfg


def _generation_a_serves_then_dies(world):
    sessions, state, endpoints, cfg = world
    owner = roster.supervisor_fields()
    request = roster.mirror_request(_far_rows(), cfg, owner, [])
    done = subprocess.run([sys.executable, "-c", GENERATION_A, str(BIN), str(sessions), str(state), str(endpoints),
                           json.dumps(request)], capture_output=True, text=True, timeout=60,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert done.returncode == 0, done.stderr
    first = json.loads(done.stdout.strip().splitlines()[-1])
    assert first["ok"] and first["routes"] == [FAR_SOCK], f"generation A never served the far row: {first}"
    return owner, first


def _verdict(hub):
    names, _rows = hub.roster_rows(snapshot=hub._host_session_snapshot())
    live = NAME in names
    sent = hub.resolve_send_target(NAME)
    return live, sent


def _restart_and_poll(world, monkeypatch):
    sessions, state, endpoints, cfg = world
    owner, first = _generation_a_serves_then_dies(world)
    gen_a = {"pid": first["pid"], "procStart": first["procStart"]}

    async def run():
        hub = router.Router([], sessions_dir=sessions, state_dir=state, endpoint_dir=endpoints)
        try:
            await hub.start()
            monkeypatch.setattr(roster, "_mirror_control", lambda req: router.request_line(hub.ctl, req, 3))
            cfg.mirror_generation, cfg.mirror_misses = gen_a, {}
            current = {FAR_SOCK: _far_rows()[FAR_SOCK]}
            lines = []
            polled = await asyncio.to_thread(roster.sync_shared, {}, current, _far_rows(), cfg, owner, lines.append)
            live, sent = _verdict(hub)
            return polled, live, sent, sorted(hub.mirror_routes), lines
        finally:
            await hub.stop()

    return asyncio.run(run())


def test_far_rows_are_live_and_sendable_one_roster_poll_after_a_hub_router_restart(world, monkeypatch):
    polled, live, sent, routes, lines = _restart_and_poll(world, monkeypatch)
    assert polled, (f"liveness half failed: the roster poll's sync-mirrors was not accepted by the restarted router "
                    f"(gate: mirror resync / generation handshake); routes bound {routes}, log {lines}")
    assert live, (f"liveness half failed: far row {NAME} is not in the restarted router's listing one poll after "
                  f"restart (gate: FAR_SEEN stamp / liveness TTL / orphan reap); routes bound {routes}")
    assert sent["ok"], (f"transport half failed: send to the listed far row {NAME} was refused: {sent} "
                        f"(gate: face re-creation / transport_origins empty after restart)")
    assert sent["endpoint"] and "no session is registered" not in json.dumps(sent)


def test_a_far_row_the_roster_no_longer_lists_is_not_resurrected_by_the_restart(world, monkeypatch):
    sessions, state, endpoints, cfg = world
    owner, first = _generation_a_serves_then_dies(world)

    async def run():
        hub = router.Router([], sessions_dir=sessions, state_dir=state, endpoint_dir=endpoints)
        try:
            await hub.start()
            request = roster.mirror_request({}, cfg, owner, [])
            answer = await hub._sync_mirrors(request)
            names, _rows = hub.roster_rows(snapshot=hub._host_session_snapshot())
            return answer, NAME in names, hub.resolve_send_target(NAME)
        finally:
            await hub.stop()

    answer, listed, sent = asyncio.run(run())
    assert answer["ok"] and answer["routes"] == []
    assert not listed and not sent["ok"]
