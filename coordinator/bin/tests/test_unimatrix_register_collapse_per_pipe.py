"""Registering one endpoint again retires every older registration of it: newest pid wins, one REGISTER-SUPERSEDED each."""
import asyncio
import importlib.util
import json
import os
import tempfile
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]
PIPE = r"\\.\pipe\cc-msg-9c90e162aaaa"


def load():
    spec = importlib.util.spec_from_file_location("unimatrix_peer_router_collapse", BIN / "unimatrix-peer-router.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def seed(mod, sessions, pid, endpoint, router_stamp=True):
    """A registry entry plus key exactly as an older router generation's face wrote it."""
    entry = {"pid": pid, "name": "machine-a", "messagingSocketPath": endpoint, "sessionId": f"peer-machine-a-{pid}"}
    if router_stamp:
        entry["unimatrixRouterPid"] = pid
    path = Path(sessions) / f"{pid}.aaaa.json"
    path.write_text(json.dumps(entry))
    key = Path(sessions) / mod._roster().key_name(pid, endpoint)
    key.write_text("k")
    return path, key


def new_reg(mod, sessions, endpoint):
    peer = {"name": "machine-a", "vendor": "claude"}
    reg = mod.Registration("machine-a", endpoint, str(sessions), vendor="claude", peer=peer, owner_start="gen")
    reg.data["unimatrixRouterPid"] = reg.pid
    return reg


@pytest.mark.parametrize("endpoint", [PIPE, "/tmp/cc-socks/machine-a.sock"])
def test_four_rapid_registrations_leave_one(tmp_path, endpoint):
    mod = load()
    old = [seed(mod, tmp_path, pid, endpoint) for pid in (3340, 18328, 101496)]
    other_path, other_key = seed(mod, tmp_path, 777, "/tmp/cc-socks/someone-else.sock")
    unstamped, _ = seed(mod, tmp_path, 888, endpoint, router_stamp=False)
    reg = new_reg(mod, tmp_path, endpoint)
    reg.write()
    retired = reg.supersede_others()
    assert sorted(retired) == [3340, 18328, 101496]
    assert all(not p.exists() and not k.exists() for p, k in old)
    assert Path(reg.entry).exists() and Path(reg.key).exists()
    assert other_path.exists() and other_key.exists()
    assert unstamped.exists()


def test_pipe_names_compare_case_insensitively(tmp_path):
    mod = load()
    stale, _ = seed(mod, tmp_path, 3340, PIPE.upper())
    reg = new_reg(mod, tmp_path, PIPE)
    reg.write()
    assert reg.supersede_others() == [3340]
    assert not stale.exists()


def test_spawn_face_logs_one_superseded_line_per_old_registration(tmp_path):
    mod = load()
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    short = tempfile.mkdtemp(prefix="um-", dir=None if os.name == "nt" else "/tmp")
    router = mod.Router([], sessions_dir=str(sessions), state_dir=str(tmp_path), endpoint_dir=short)
    name = "machine-a"
    router.peers[name] = {"name": name, "vendor": "agy", "target": "t"}
    router.lease = object()
    router.owner_start = "gen"
    ep = router.endpoint_of(name)
    olds = [seed(mod, sessions, pid, ep) for pid in (3340, 18328, 101496)]

    async def go():
        await router._spawn_face(name)
        try:
            live = [p for p in sessions.glob("*.json") if json.loads(p.read_text())["name"] == name]
            return Path(router.log_path).read_text(), live
        finally:
            await router._stop_face(name)

    log, live = asyncio.run(go())
    assert log.count("REGISTER-SUPERSEDED") == 3
    assert all(not p.exists() and not k.exists() for p, k in olds)
    assert len(live) == 1
