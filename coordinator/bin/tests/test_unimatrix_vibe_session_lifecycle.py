"""A Vibe SessionStart payload yields a host-sessions/mistral registration the send --list join resolves."""
import functools
import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

BIN = Path(__file__).resolve().parents[1]
if str(BIN) not in sys.path:
    sys.path.insert(0, str(BIN))


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, BIN / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


hook = _load("vibe_lifecycle_hook", "unimatrix-vibe-hook-sessionstart.py")
send = _load("vibe_lifecycle_send", "unimatrix-send.py")

SID = "2c1f0e6d-8a41-4c66-9b2e-00000000a003"


class _VibeHost:
    """An observed Vibe CLI process: only the attributes register_current reads."""
    pid = os.getpid()

    def create_time(self):
        return 1_700_000_000.0

    def cmdline(self):
        return ["vibe", "--headless"]

    def name(self):
        return "vibe"


@pytest.fixture
def registered(tmp_path, monkeypatch):
    """A stamped engine whose real register_current runs with an observed Vibe host and a tmp registry."""
    from coordinator_core.session import core, external_registry
    home = tmp_path / "settings"
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    monkeypatch.delenv("COORDINATOR_AGENT_WORKER", raising=False)
    registry = home / "host-sessions" / "mistral"
    root = tmp_path / "engine"
    (root / "coordinator_core").mkdir(parents=True)
    (root / "coordinator_core" / "_engine_stamp").write_text("stamped", encoding="utf-8")
    real = external_registry.register_current
    monkeypatch.setattr(external_registry, "register_current",
                        functools.partial(real, directory=registry, host_process=_VibeHost()))
    monkeypatch.setattr(core, "ensure_session", lambda *a, **k: None)
    payload = {"session_id": SID, "cwd": str(tmp_path), "source": "startup", "model": "mistral-medium-3-5"}
    return root, registry, payload


def test_sessionstart_registers_a_mistral_row_the_send_join_resolves(tmp_path, registered):
    root, registry, payload = registered
    peers = tmp_path / "peers.json"
    out = hook.run(payload, peers, registry, engine_root=str(root))
    assert "unbound" not in out["system_message"]
    row = json.loads((registry / f"{SID}.json").read_text())
    assert row["provider"] == "mistral" and row["session_id"] == SID and row["pid"] == os.getpid()
    router = json.loads(peers.read_text())
    router_row = (router["peers"] if isinstance(router, dict) else router)[0]
    assert router_row["target"] == row["session_id"] and router_row["name"] == row["name"]
    sid, ended = send._host_session_id("mistral", "vibe", row["name"])
    assert (sid, ended) == (SID, False)


def test_an_unstamped_engine_registers_nothing_and_the_join_finds_no_session(tmp_path, registered):
    root, registry, payload = registered
    (root / "coordinator_core" / "_engine_stamp").write_text("", encoding="utf-8")
    out = hook.run(payload, tmp_path / "peers.json", registry, engine_root=str(root))
    assert "unbound" in out["system_message"]
    assert not (registry / f"{SID}.json").exists()
    assert send._host_session_id("mistral", "vibe", f"vibe-{SID}")[0] == SID  # a bare uuid tail resolves without a row
    assert send._host_session_id("mistral", "vibe", "vibe-loc-nothing") == ("", False)


def test_a_concurrent_second_session_start_sees_the_claim_and_spawns_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.delenv(hook.BAR_OWNED_ENV, raising=False)
    follow = tmp_path / "follow"
    spawned = []
    second = []

    class _Proc:
        pid = os.getpid()

    def popen(argv, **kwargs):
        spawned.append(argv)
        second.append(hook.start_companion({"session_id": SID}, owner_pid=1, directory=follow, popen=popen))
        return _Proc()

    assert hook.start_companion({"session_id": SID}, owner_pid=1, directory=follow, popen=popen) == "started"
    assert second == ["running"] and len(spawned) == 1


def test_a_failed_spawn_releases_the_claim_so_the_next_start_can_spawn(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.delenv(hook.BAR_OWNED_ENV, raising=False)
    monkeypatch.setattr(hook, "log_error", lambda exc: None)

    def boom(argv, **kwargs):
        raise OSError("no exec")

    assert hook.start_companion({"session_id": SID}, owner_pid=1, directory=tmp_path / "f", popen=boom) is None
    assert not (tmp_path / "f" / f"{SID}.tty-follower.pid").exists()


def _live_vibe_router(tmp_path, monkeypatch):
    router = _load("vibe_lifecycle_router", "unimatrix-peer-router.py")
    vibe = router._core_module("adapters.vibe")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setenv("VIBE_HOME", str(tmp_path / "vibe"))
    monkeypatch.setattr(router._contract(), "local_box", lambda: "mac-mini")
    monkeypatch.setattr(router._transport(), "endpoint_exists", lambda ep: True)
    monkeypatch.setattr(vibe._proc, "pid_alive", lambda pid: True)
    monkeypatch.setattr(vibe._proc, "agy_presence_held", lambda sid, presence_dir=None: True)
    lock = vibe._active_dir() / f"{SID}.lock.json"
    lock.parent.mkdir(parents=True)
    lock.write_text(json.dumps({"session_id": SID, "process_id": os.getpid()}), encoding="utf-8")
    (tmp_path / "sessions").mkdir()
    r = router.Router([], sessions_dir=tmp_path / "sessions", state_dir=tmp_path / "state",
                      endpoint_dir=tmp_path / "eps", codex_locks_dir=tmp_path / "codex" / "locks")
    r.owner_start = "x"

    class _Face:
        def __init__(self, reg):
            self.reg = reg

        def close(self):
            pass

    async def spawn(name):
        reg = router.Registration(name, str(tmp_path / f"{name}.sock"), str(tmp_path / "sessions"),
                                  vendor="mistral", peer=r.peers[name], owner_start="x")
        reg.write()
        r.faces[name] = _Face(reg)

    monkeypatch.setattr(r, "_spawn_face", spawn)
    return router, r


def test_a_host_session_row_with_ended_at_retires_a_live_locked_vibe_face(tmp_path, monkeypatch):
    import asyncio
    router, r = _live_vibe_router(tmp_path, monkeypatch)
    asyncio.run(r.refresh_discovered())
    (name,) = r.peers
    assert list((tmp_path / "sessions").glob("*.json"))
    row = tmp_path / "settings" / "host-sessions" / "mistral" / f"{SID}.json"
    row.parent.mkdir(parents=True)
    row.write_text(json.dumps({"provider": "mistral", "session_id": SID, "ended_at": 1}), encoding="utf-8")
    asyncio.run(r.refresh_discovered())
    assert name not in r.peers and name not in r.faces
    assert not list((tmp_path / "sessions").glob("*.json"))


def test_a_host_session_row_without_ended_at_keeps_the_vibe_face(tmp_path, monkeypatch):
    import asyncio
    router, r = _live_vibe_router(tmp_path, monkeypatch)
    row = tmp_path / "settings" / "host-sessions" / "mistral" / f"{SID}.json"
    row.parent.mkdir(parents=True)
    row.write_text(json.dumps({"provider": "mistral", "session_id": SID, "name": "vibe-live"}), encoding="utf-8")
    asyncio.run(r.refresh_discovered())
    asyncio.run(r.refresh_discovered())
    assert len(r.peers) == 1 and list((tmp_path / "sessions").glob("*.json"))
