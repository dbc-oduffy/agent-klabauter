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


