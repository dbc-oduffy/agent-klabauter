"""A send naming no live row retries case-folded once, refuses several owners, and answers the live names sharing its stem."""
import asyncio
import importlib.util
import json
import os
import secrets
import shutil
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "unimatrix-peer-router.py"
spec = importlib.util.spec_from_file_location("router_addressing_router", SCRIPT)
router = importlib.util.module_from_spec(spec)
spec.loader.exec_module(router)

ENV_KEYS = ("HOME", "USERPROFILE", "COORDINATOR_SETTINGS_HOME", "CODEX_HOME", "GROK_HOME", "AGY_BRAIN_DIR")


class Harness:
    def __init__(self, tmp_path, monkeypatch):
        for key in ENV_KEYS:
            monkeypatch.setenv(key, str(tmp_path / key))
        self.tmp = tmp_path
        self.sessions = tmp_path / "sessions"
        self.sessions.mkdir()
        self.endpoints = Path(tempfile.mkdtemp(prefix="ra", dir=None if os.name == "nt" else "/tmp"))
        self.received = []
        self.servers = []
        self.router = None

    async def receive(self, reader, writer):
        for line in (await reader.read()).splitlines():
            frame = json.loads(line)
            if "message" in frame:
                self.received.append(frame["message"]["content"])
        writer.close()

    async def start(self):
        self.router = router.Router([], sessions_dir=self.sessions, state_dir=self.tmp / "state",
                                    endpoint_dir=self.endpoints, peers_file=self.tmp / "peers.json")
        await self.router.start()
        return self.router

    async def local(self, name, keep=False):
        endpoint = router.endpoint_path(f"ep-{len(self.servers)}", self.endpoints)
        self.servers.append(await router.start_private_server(self.receive, endpoint))
        reg = router.Registration(name, endpoint, self.sessions, owner_start=self.router.owner_start)
        reg.data["sessionId"] = f"session-{len(self.servers)}"
        reg.write()
        if keep:
            shutil.copy(reg.entry, self.sessions / f"kept-{len(self.servers)}.json")
        return reg

    async def far(self, name, far_name, box="machine-a"):
        endpoint = router.endpoint_path(f"far-{len(self.servers)}", self.endpoints)
        self.servers.append(await router.start_private_server(self.receive, endpoint))
        roster = router._roster()
        row = {"pid": os.getpid(), "name": name, "unimatrixFarName": far_name, "messagingSocketPath": endpoint,
               "macSocketPath": "/far/cc-msg-1.sock", "farPid": 1, "unimatrixRemote": box + "-lan", "box": box,
               "unimatrixBox": box, "vendor": "claude", "sessionId": f"far-{len(self.servers)}",
               **roster.supervisor_fields(), **roster.far_seen_fields()}
        (self.sessions / f"{len(self.servers)}.json").write_text(json.dumps(row))
        # trap: a Windows recipient_token raises on a missing key, so a mirror row needs its key file as refresh_mirror_key writes it.
        roster.write_peer_key(str(self.sessions / roster.key_name(row["pid"], endpoint)), {"peerToken": secrets.token_hex(16)})

    async def delivered(self):
        await asyncio.sleep(0.1)
        return [m for m in self.received if "hello" in m]

    async def send(self, to, text="hello"):
        return await self.router._dispatch({"op": "send", "as": "sender", "to": to, "text": text})


def run(tmp_path, monkeypatch, body):
    async def main():
        h = Harness(tmp_path, monkeypatch)
        await h.start()
        try:
            await h.local("sender")
            await body(h)
        finally:
            for server in h.servers:
                server.close()
            shutil.rmtree(h.endpoints, ignore_errors=True)
    asyncio.run(main())


def test_cased_local_name_delivers_once_and_reports_resolved_to(tmp_path, monkeypatch):
    async def body(h):
        await h.local("alpha")
        resp = await h.send("ALPHA")
        assert resp["ok"] and resp["resolved_to"] == "alpha"
        assert len(await h.delivered()) == 1
    run(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("same_session", [True, False])
def test_named_send_over_control_socket_resolves_bridge_faces(tmp_path, monkeypatch, same_session):
    async def body(h):
        reg = await h.local("Alpha")
        session_id = "12345678-1234-4234-8234-123456789abc"
        reg.data.update(vendor="claude", sessionId=session_id)
        reg.write()
        target = session_id if same_session else "23456789-1234-4234-8234-123456789abc"
        h.router.peers["alpha"] = {"name": "alpha", "vendor": "claude", "target": target}
        resp = await asyncio.to_thread(router.request_line, h.router.ctl, {
            "op": "send", "as": "sender", "to": "ALPHA", "text": "hello",
        })
        if same_session:
            assert resp["ok"] and resp["resolved_to"] == "Alpha", resp
            assert len(await h.delivered()) == 1
        else:
            assert not resp["ok"] and "ambiguous" in resp["error"]
            assert resp["matches"] == ["Alpha", "alpha"]
            assert not await h.delivered()
    run(tmp_path, monkeypatch, body)


def test_cased_far_mirror_name_delivers_once(tmp_path, monkeypatch):
    async def body(h):
        await h.far("beta.machine-a", "beta")
        resp = await h.send("BETA.Machine-a")
        assert resp["ok"] and resp["resolved_to"] == "beta.machine-a"
        assert len(await h.delivered()) == 1
    run(tmp_path, monkeypatch, body)


@pytest.mark.parametrize("casing", ["gamma.{box}", "GAMMA.{box_upper}", "Gamma.{box}"])
def test_local_name_dot_own_box_in_any_case_delivers(tmp_path, monkeypatch, casing):
    async def body(h):
        await h.local("gamma")
        box = router._contract().local_box()
        resp = await h.send(casing.format(box=box, box_upper=box.upper()))
        assert resp["ok"] and resp["resolved_to"] == "gamma"
        assert len(await h.delivered()) == 1
    run(tmp_path, monkeypatch, body)


def test_cased_router_peer_name_reaches_the_peer(tmp_path, monkeypatch):
    async def body(h):
        h.router.peers["Delta-Peer"] = {"name": "Delta-Peer", "vendor": "claude", "target": "t-delta"}
        with patch.object(h.router, "turn", AsyncMock(return_value="ok")) as turn:
            resp = await h.send("delta-peer")
        assert resp["resolved_to"] == "Delta-Peer"
        assert turn.await_count == 1 and turn.await_args.args[0] == "Delta-Peer"
    run(tmp_path, monkeypatch, body)


def test_two_names_differing_by_case_exact_wins_and_third_casing_refuses_naming_both(tmp_path, monkeypatch):
    async def body(h):
        await h.local("Eps")
        await h.local("eps")
        exact = await h.send("eps")
        assert exact["ok"] and "resolved_to" not in exact
        resp = await h.send("EPS")
        assert not resp["ok"] and "Eps" in resp["error"] and "eps" in resp["error"]
        assert resp["matches"] == ["Eps", "eps"]
        assert len(await h.delivered()) == 1
    run(tmp_path, monkeypatch, body)


def test_ambiguous_exact_name_is_never_folded_past(tmp_path, monkeypatch):
    async def body(h):
        await h.local("zeta", keep=True)
        await h.local("zeta")
        resp = await h.send("zeta")
        assert not resp["ok"] and "ambiguous" in resp["error"] and "miss" not in resp
        assert "resolved_to" not in resp and not await h.delivered()
    run(tmp_path, monkeypatch, body)


def test_miss_carries_nearest_live_names_and_keeps_peers(tmp_path, monkeypatch):
    async def body(h):
        await h.local("theta-one")
        await h.local("theta-three")
        await h.local("iota")
        resp = await h.send("theta-two")
        assert not resp["ok"] and resp["miss"] is True and "peers" in resp
        assert "no unique" not in resp["error"] and "theta-two" in resp["error"]
        assert resp["same_stem"] == ["theta-one", "theta-three"]
        assert not await h.delivered()
    run(tmp_path, monkeypatch, body)


def test_miss_with_no_stem_sharing_session_names_none(tmp_path, monkeypatch):
    async def body(h):
        await h.local("iota")
        resp = await h.send("nu-two")
        assert not resp["ok"] and resp["miss"] is True and resp["same_stem"] == []
    run(tmp_path, monkeypatch, body)


def test_exact_send_resolves_recipient_once_and_never_folds(tmp_path, monkeypatch):
    async def body(h):
        await h.local("kappa")
        with (
            patch.object(h.router, "_session_rows", wraps=h.router._session_rows) as rows,
            patch.object(h.router, "resolve_send_target", wraps=h.router.resolve_send_target) as resolve,
            patch.object(h.router, "_fold_inputs", wraps=h.router._fold_inputs) as fold_inputs,
        ):
            resp = await h.send("kappa")
        assert resp["ok"] and "resolved_to" not in resp
        fold_inputs.assert_not_called()
        resolve.assert_called_once()
        # One snapshot serves the plain sender's reply-address lookup and the send.
        assert rows.call_count == 1
    run(tmp_path, monkeypatch, body)


def test_resolve_send_target_flags_only_a_true_miss(tmp_path, monkeypatch):
    async def body(h):
        await h.local("lambda")
        assert h.router.resolve_send_target("nobody").get("miss") is True
        await h.local("lambda", keep=True)
        await h.local("lambda")
        refused = h.router.resolve_send_target("lambda")
        assert not refused["ok"] and "miss" not in refused
    run(tmp_path, monkeypatch, body)
