"""A local Codex route that `--list` shows ready must be reachable by a send in both directions.

Falsifier for the listed-ready/no-session split: one tmp_path Router carries a router-owned Codex peer with a
live holder and an engine binding under a tmp settings home, beside a live local Claude session. Hops pinned:
Router._list_roster, _dispatch(send) -> _peer_send_to_session / _transport_send_to_session, and the
transport-face reply branch ("has no registered session to reply to").
"""
import asyncio
import importlib.util
import json
import os
import socket
import time
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]
CODEX = "agent-klabauter-codex-machine-a-2738"
THREAD = "01234567-89ab-4def-8123-456789abcdef"
CLAUDE, CLAUDE_EP = "claude-peer", "/tmp/cc-test/claude-peer.sock"
NO_SESSION = ("no registered session", "no session is registered under the name")


def _load(filename, modname):
    spec = importlib.util.spec_from_file_location(modname, BIN / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


router = _load("unimatrix-peer-router.py", "codex_listed_ready_router")


def _binding(**over):
    row = {"name": CODEX, "vendor": "codex", "provider": "codex", "target": THREAD, "session_id": THREAD,
           "schema_version": 1, "address_version": 1, "box": socket.gethostname()}
    return {**row, **over}


class Fixture:
    def __init__(self, tmp_path, monkeypatch, binding_over=None, peer_over=None, write_binding=True):
        home = tmp_path / "settings"
        folder = home / "host-sessions" / "codex"
        folder.mkdir(parents=True)
        if write_binding:
            (folder / f"{THREAD}.json").write_text(
                json.dumps({**_binding(), "role": "em", **(binding_over or {})}), encoding="utf-8")
        monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
        monkeypatch.setattr(router, "codex_thread_metadata", lambda _, ids: {i: {"source": "cli"} for i in ids})
        liveness = router._liveness()
        monkeypatch.setattr(liveness, "codex_holders_live", lambda peers: dict.fromkeys(peers, True))
        monkeypatch.setattr(liveness, "codex_holder_live", lambda row, *a, **k: True)
        monkeypatch.setattr(router._transport(), "endpoint_exists", lambda ep: True)
        sessions = tmp_path / "sessions"
        sessions.mkdir()
        (sessions / "claude.json").write_text(json.dumps(
            {"pid": os.getpid(), "name": CLAUDE, "messagingSocketPath": CLAUDE_EP, "sessionId": "claude-sid",
             "startedAt": int(time.time() * 1000)}), encoding="utf-8")
        peer = {**_binding(), "codexPid": os.getpid(), **(peer_over or {})}
        self.router = router.Router([peer], sessions_dir=sessions, state_dir=tmp_path / "state",
                                    endpoint_dir=tmp_path / "eps")
        self.delivered, self.turns = [], []

        async def deliver(face, endpoint, frame):
            self.delivered.append((face, endpoint))

        async def spawn(name):
            return None

        async def turn(peer_name, text, **kwargs):
            self.turns.append(peer_name)
            return {"ok": True, "queued": True, "msg_id": "queued-1"}

        monkeypatch.setattr(self.router, "_deliver_as_peer", deliver)
        monkeypatch.setattr(self.router, "_spawn_face", spawn)
        monkeypatch.setattr(self.router, "turn", turn)

    def listed_ready(self, daemon_ready=()):
        _, ready, reachable, _ = self.router._list_roster("cli", daemon_ready)
        return bool(ready.get(CODEX)) and CODEX in reachable

    def send(self, sender, to, **extra):
        return asyncio.run(self.router._dispatch({"op": "send", "as": sender, "to": to, "text": "ping", **extra}))


def _assert_delivered(reply):
    text = json.dumps(reply)
    assert not any(marker in text for marker in NO_SESSION), reply
    assert reply.get("ok") is True and (reply.get("msg_id") or reply.get("queued")), reply


def test_listed_ready_codex_route_is_reachable_as_a_target(tmp_path, monkeypatch):
    fx = Fixture(tmp_path, monkeypatch)
    assert fx.listed_ready()
    _assert_delivered(fx.send(CLAUDE, CODEX))
    assert fx.turns == [CODEX]


def test_listed_ready_codex_route_sends_to_a_claude_session(tmp_path, monkeypatch):
    fx = Fixture(tmp_path, monkeypatch)
    assert fx.listed_ready()
    reply = fx.send(CODEX, CLAUDE, as_target=THREAD)
    _assert_delivered(reply)
    assert fx.delivered and fx.delivered[-1][1] == CLAUDE_EP


@pytest.mark.parametrize("bound", [True, False], ids=["as_target", "raw_as"])
def test_daemon_ready_codex_route_reply_reaches_the_codex_session(tmp_path, monkeypatch, bound):
    fx = Fixture(tmp_path, monkeypatch)
    fx.router.dead_holders.add(CODEX)
    assert fx.listed_ready(daemon_ready={CODEX})
    out = fx.send(CODEX, CLAUDE, **({"as_target": THREAD} if bound else {}))
    _assert_delivered(out)
    face = out["sender"]
    reply = fx.send(CLAUDE, face)
    _assert_delivered(reply)


@pytest.mark.parametrize("variant,binding_over", [
    ("role-worker", {"role": "worker"}),
    ("agent-id", {"agent_id": "a1"}),
    ("parent-session", {"parent_session_id": "p1"}),
    ("other-hostname", {"box": "some-other-box"}),
], ids=lambda v: v if isinstance(v, str) else "")
def test_a_listed_ready_codex_route_delivers_whatever_its_binding_carries(tmp_path, monkeypatch, variant, binding_over):
    fx = Fixture(tmp_path, monkeypatch, binding_over=binding_over)
    fx.router.dead_holders.add(CODEX)
    assert fx.listed_ready(daemon_ready={CODEX}), variant
    out = fx.send(CODEX, CLAUDE, as_target=THREAD)
    _assert_delivered(out)
    _assert_delivered(fx.send(CLAUDE, out["sender"]))
