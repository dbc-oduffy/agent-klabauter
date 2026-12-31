"""Exercise the SSH receive boundary, private router IPC, native queue and independent return send."""
import asyncio
import importlib.util
import json
import os
import socket
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest


BIN = Path(__file__).resolve().parents[1]
ROOT = "01234567-89ab-4def-8123-456789abcdef"
CHILD = "01234567-89ab-4def-8123-456789abcdee"
NAME = "fixture-codex-main-1"
ORIGIN = "origin.machine-a"


def load(script):
    path = BIN / f"unimatrix-{script}.py"
    spec = importlib.util.spec_from_file_location("integration_" + script.replace("-", "_"), path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.skipif(os.name == "nt", reason="private POSIX control and reply sockets")
def test_relay_inventory_admits_only_attended_root_and_reply_is_separate(tmp_path, monkeypatch, capsys):
    router, relay = load("peer-router"), load("relay")
    codex = router._sibling("unimatrix-peer-codex.py", "unimatrix_peer_codex")
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setattr(relay, "SESS", str(sessions))
    monkeypatch.setattr(relay, "engine_fields", lambda: {})
    monkeypatch.setattr(router.Router, "mirror_stale_dir", str(tmp_path / "mirror-stale"))
    load_sibling = relay._load_sibling
    monkeypatch.setattr(relay, "_load_sibling", lambda file, mod:
                        router if file == "unimatrix-peer-router.py" else load_sibling(file, mod))
    binding_dir = tmp_path / "host-sessions" / "codex"
    binding_dir.mkdir(parents=True)
    peers = []
    for sid, name in ((ROOT, NAME), (CHILD, "fixture-codex-main-2")):
        peer = dict(name=name, target=sid, session_id=sid, schema_version=1, address_version=1,
                    box=socket.gethostname(), vendor="codex", provider="codex", codexPid=10)
        (binding_dir / f"{sid}.json").write_text(json.dumps(dict(peer, role="em", pid=10)))
        peers.append(peer)
    monkeypatch.setattr(router, "codex_thread_metadata", lambda *_: {
        ROOT: {"source": "cli"}, CHILD: {"source": "cli", "agent_path": "/root/child"}})
    proc = router._liveness()
    monkeypatch.setattr(proc, "codex_holder_live", lambda _: False)
    monkeypatch.setattr(proc, "codex_writer_daemon", lambda *_: 10)
    monkeypatch.setattr(codex, "_unix_peer_pid", lambda _: 10)
    tabs = {p["name"]: "/dev/fixture" for p in peers}
    monkeypatch.setattr(proc, "codex_terminal_snapshot", lambda:
                        tuple((tty, name + " · model") for name, tty in tabs.items()))
    monkeypatch.setattr(proc, "codex_terminal_owns_listener", lambda name, port, *_:
                        name in tabs and port == 50717)
    queue = []

    class Native:
        writer = SimpleNamespace(close=lambda: None)

        async def call(self, method, params):
            if method == "mcpServerStatus/list":
                return {"data": [{"name": "codex_tui", "runtimeStatus": "connected",
                                  "httpOrigin": "http://127.0.0.1:50717"}]}
            if method == "thread/queue/add":
                queue.append(params)
                return {"queuedSubmission": {"id": "native", "clientUserMessageId": params["clientUserMessageId"]}}
            assert method == "initialize"
            return {}

        async def send(self, _):
            pass

    async def connect(*args, **kwargs):
        return Native()

    monkeypatch.setattr(codex.WsClient, "connect", connect)

    async def scenario(endpoints):
        orig_endpoint = router.endpoint_path
        monkeypatch.setattr(router, "endpoint_path", lambda seed, directory=None:
                            orig_endpoint(seed, directory or endpoints))
        service = router.Router(peers, sessions_dir=sessions, state_dir=tmp_path / "router",
                                endpoint_dir=endpoints, adapters={"codex": router.default_adapters()["codex"]})
        await service.start()
        reply_socket = str(endpoints / "origin.sock")
        frames = asyncio.Queue()

        async def record(reader, writer):
            try:
                frames.put_nowait(json.loads(await reader.readline()))
            finally:
                writer.close()

        origin = await asyncio.start_unix_server(record, path=reply_socket)
        try:
            (sessions / "origin.json").write_text(json.dumps({
                "name": ORIGIN, "messagingSocketPath": reply_socket, "sessionId": "origin-native",
                "pid": os.getpid(), "startedAt": 1, "unimatrixBox": "machine-a"}))

            async def inventory():
                await asyncio.to_thread(relay.roster)
                return [json.loads(line)["entry"] for line in capsys.readouterr().out.splitlines()]

            assert await inventory() == []
            monkeypatch.setitem(relay._PEER, "box", "machine-a")
            entries = await inventory()
            assert [(e["name"], e["sessionId"]) for e in entries] == [(NAME, ROOT)]
            entry, = entries
            address = [entry["pid"], relay.socket_digest(entry["messagingSocketPath"]),
                       relay.name_digest(NAME), ROOT]
            frame = router._contract().build_frame(reply_socket, "origin", "challenge-61be", from_box="machine-a")
            wire = json.dumps(router.routable_from(frame, ORIGIN)).encode() + b"\n"

            async def send(target_address=address):
                emitted = []
                try:
                    await asyncio.to_thread(relay.send_batch, *target_address, lines=[wire], emit=emitted.append)
                except SystemExit as exc:
                    return {"ok": False, "error": str(exc)}
                return json.loads(emitted.pop())

            monkeypatch.delitem(relay._PEER, "box")
            assert not (await send())["ok"]
            assert queue == []
            monkeypatch.setitem(relay._PEER, "box", "machine-a")
            child_address = [entry["pid"], relay.socket_digest("unimatrix-codex://" + CHILD),
                             relay.name_digest(peers[1]["name"]), CHILD]
            assert not (await send(child_address))["ok"]
            assert queue == []
            receipt = await send()
            assert receipt["ok"] and receipt["queued"] and "reply" not in receipt
            submitted, = queue
            assert submitted["threadId"] == ROOT and receipt["msg_id"] == submitted["clientUserMessageId"]
            queued_text = submitted["input"][0]["text"]
            assert "challenge-61be" in queued_text and f"--to {ORIGIN}" in queued_text
            assert frames.empty()
            response = await asyncio.to_thread(router.request_line, service.ctl, {
                "op": "send", "as_target": ROOT, "to": ORIGIN, "text": "independent response-910a"})
            assert response["ok"] and response["msg_id"] != receipt["msg_id"]
            reply = await asyncio.wait_for(frames.get(), 1)
            assert "independent response-910a" in reply["message"]["content"]
            assert NAME in reply["message"]["content"]
            tabs.pop(NAME)
            [gone] = [row for row in await inventory() if row["sessionId"] in (ROOT, CHILD)]
            assert (gone["sessionId"], gone["canReceive"], gone["receiveReason"]) == (ROOT, False, "session_gone")
            held = await send()
            assert held["ok"] and held["held"] and held["hold_expires_at"] and held["msg_id"] != receipt["msg_id"]
            assert not (await send(child_address))["ok"]
            assert queue == [submitted]
        finally:
            origin.close()
            await origin.wait_closed()
            await service.stop()

    with tempfile.TemporaryDirectory(prefix="um-relay-", dir="/tmp") as short:
        asyncio.run(scenario(Path(short)))


@pytest.mark.parametrize("dormant", [True, False])
def test_a_dormant_daemon_peer_is_listed_not_ready_and_its_hold_reaches_the_far_sender(tmp_path, monkeypatch,
                                                                                      dormant) -> None:
    router, relay = load("peer-router"), load("relay")
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    monkeypatch.setitem(relay._PEER, "box", "machine-a")
    monkeypatch.setattr(relay, "entries", lambda: iter([]))
    monkeypatch.setattr(relay, "record_delivery", lambda *a, **k: None)
    peer = {"vendor": "codex", "name": NAME, "target": ROOT, "box": relay.local_box(),
            **({"dormant": True} if dormant else {})}
    ack = {"ok": True, "queued": True, "msg_id": "m", **({"held": True, "hold_expires_at": 1.8e9} if dormant else {})}
    monkeypatch.setattr(relay, "_router_request", lambda request, timeout:
                        {"ok": True, "pid": 9, "peers": [peer]} if request["op"] == "daemon-roster" else ack)

    [row] = relay._daemon_entries([])
    expected = ("unknown", False, "session_gone") if dormant else ("live", True, None)
    assert (row["codexHolder"], row["canReceive"], row.get("receiveReason")) == expected
    assert "startedAt" not in row
    assert relay._core_module("proc").far_codex_row_unbacked(row) is False
    assert load("roster").receive_state(row) == expected[1:]

    frame = router._contract().build_frame(str(tmp_path / "origin.sock"), "origin", "hello", from_box="machine-a")
    wire = json.dumps(router.routable_from(frame, ORIGIN)).encode() + b"\n"
    emitted = []
    relay.send_batch(row["pid"], relay.socket_digest(row["messagingSocketPath"]), relay.name_digest(NAME), ROOT,
                     lines=[wire], emit=emitted.append)
    reply = json.loads(emitted.pop())
    assert reply["ok"] and reply["queued"], reply
    assert (reply.get("held"), reply.get("hold_expires_at")) == ((True, 1.8e9) if dormant else (None, None))
