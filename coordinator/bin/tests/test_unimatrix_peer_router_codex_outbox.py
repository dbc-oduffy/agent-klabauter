"""A Codex peer's outbox keeps one unechoed item in the Codex queue and coalesces what is held behind it."""
import asyncio
import importlib.util
import json
from types import SimpleNamespace

import pytest
from pathlib import Path

BIN = Path(__file__).resolve().parents[1]


def _load(filename, name):
    spec = importlib.util.spec_from_file_location(name, BIN / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


pr = _load("unimatrix-peer-router.py", "unimatrix_peer_router_outbox")
pc = _load("unimatrix-peer-codex.py", "unimatrix_peer_codex_outbox")
THR = "01a1b6aa-0000-7000-8000-0000000000bb"
NAME = "codex-a"


class FakeCodex:
    """A `codex queue` that starts one queued item per simulated turn; the peer's adapter waits for its item's turn."""

    def __init__(self):
        self.queue = []  # (text, started future)
        self.turns = []  # text of each Codex user turn, in order
        self.enqueues = 0

    async def adapter(self, peer, text):
        self.enqueues += 1
        started = asyncio.get_running_loop().create_future()
        self.queue.append((text, started))
        if peer.get("on_queued"):
            peer["on_queued"]()
        await started
        peer["on_echoed"]()
        return f"reply to turn {len(self.turns)}"

    async def run_turn(self):
        text, started = self.queue.pop(0)
        self.turns.append(text)
        started.set_result(None)
        for _ in range(20):
            await asyncio.sleep(0)


def _router(adapter, tmp_path, monkeypatch):
    monkeypatch.setattr(pr, "codex_thread_metadata", lambda home, targets=None: {THR: {}})
    monkeypatch.setattr(pr, "codex_is_sendable_root", lambda row: True)
    r = pr.Router([{"name": NAME, "vendor": "codex", "target": THR, "codexPid": 1}],
                  sessions_dir=tmp_path, state_dir=tmp_path, endpoint_dir=tmp_path,
                  adapters={"codex": adapter, "agy": adapter})
    monkeypatch.setattr(r, "peer_stale", lambda name: False)
    return r


def _send(r, text, sender="g-em"):
    return r._dispatch({"op": "send", "to": NAME, "text": text, "as": sender})


def test_a_burst_of_ten_sends_surfaces_in_two_turns_in_order_none_lost(tmp_path, monkeypatch):
    async def go():
        fake = FakeCodex()
        r = _router(fake.adapter, tmp_path, monkeypatch)
        sends = [asyncio.create_task(_send(r, f"order-{i}", sender=f"s{i % 3}")) for i in range(10)]
        for _ in range(50):
            await asyncio.sleep(0)
        held = [await t for t in sends[1:]]
        assert all(h["ok"] and h["held"] and "reply" not in h for h in held)
        assert held[-1]["pending"] == 10 and held[-1]["oldest_age_s"] >= 0
        assert len(fake.queue) == 1  # the Codex queue never holds more than one of ours
        listing = await r._dispatch({"op": "list"})
        assert listing["codex_pending"][NAME]["pending"] == 10
        await fake.run_turn()
        for _ in range(50):
            await asyncio.sleep(0)
        assert len(fake.queue) == 1  # the coalesced item
        await fake.run_turn()
        assert len(fake.turns) == 2
        assert (await sends[0])["ok"]
        body = fake.turns[1]
        positions = [body.index(f"order-{i}") for i in range(1, 10)]
        assert positions == sorted(positions) and "order-0" in fake.turns[0] and "order-0" not in body
        assert "from s1" in body and "9 messages" in body
        assert fake.enqueues == 2
        assert (await r._dispatch({"op": "list"}))["codex_pending"][NAME]["pending"] == 0

    asyncio.run(go())


def test_log_carries_one_inbound_and_one_injected_line_per_message(tmp_path, monkeypatch):
    async def go():
        fake = FakeCodex()
        r = _router(fake.adapter, tmp_path, monkeypatch)
        sends = [asyncio.create_task(_send(r, f"m{i}")) for i in range(3)]
        held = await asyncio.wait_for(asyncio.gather(*sends[1:]), timeout=2)
        assert all(reply["held"] for reply in held)
        await fake.run_turn()
        for _ in range(30):
            await asyncio.sleep(0)
        await fake.run_turn()
        await asyncio.gather(*sends)
        lines = (tmp_path / "unimatrix-peer-router.log").read_text(encoding="utf-8").splitlines()
        inbound = [l for l in lines if " INBOUND " in l]
        injected = [l for l in lines if " INJECTED " in l]
        assert len(inbound) == 3 and len(injected) == 3
        assert all("from=g-em" in l and "received=" in l for l in inbound)
        assert all("echo=" in l and "latency_s=" in l for l in injected)

    asyncio.run(go())


def test_a_codex_delivery_carries_the_compact_envelope_not_the_role_prose(tmp_path, monkeypatch):
    async def go():
        fake = FakeCodex()
        r = _router(fake.adapter, tmp_path, monkeypatch)
        send = asyncio.create_task(_send(r, "compact-envelope check"))
        for _ in range(200):
            if fake.queue:
                break
            await asyncio.sleep(0.01)
        await fake.run_turn()
        assert (await send)["ok"]
        assert fake.turns[0] == ("[g-em] compact-envelope check\n\n"
                                 "Reply with: unimatrix-send.py --to g-em '<your reply>'")

    asyncio.run(go())


def test_an_adapter_that_never_observes_the_echo_clears_inflight_and_flushes_held(tmp_path, monkeypatch):
    async def go():
        calls, gate = [], asyncio.Event()

        async def socket_turn(peer, text):  # the queue fallback: no echo observation
            calls.append(text)
            if peer.get("on_queued"):
                peer["on_queued"]()
            if len(calls) == 1:
                await gate.wait()
            return "ok"

        r = _router(socket_turn, tmp_path, monkeypatch)
        first = asyncio.create_task(_send(r, "one"))
        for _ in range(20):
            await asyncio.sleep(0)
        assert (await _send(r, "two"))["held"]
        gate.set()
        assert (await first)["ok"]
        for _ in range(500):
            if len(calls) == 2 and r.codex_pending(NAME)["pending"] == 0:
                break
            await asyncio.sleep(0.01)
        assert len(calls) == 2 and "two" in calls[1]
        assert (await r._dispatch({"op": "list"}))["codex_pending"][NAME]["pending"] == 0

    asyncio.run(go())


def test_a_detached_turn_keeps_its_addressed_entry_until_the_reply_is_routed(tmp_path, monkeypatch):
    async def go():
        gate, routed = asyncio.Event(), []

        async def adapter(peer, text):
            peer["on_echoed"]()
            await gate.wait()
            return "answer"

        async def on_reply(reply):
            routed.append(reply)

        r = _router(adapter, tmp_path, monkeypatch)
        addressed = set()
        ack = await asyncio.wait_for(r.turn(NAME, "[g-em] hi", addressed, on_reply=on_reply), 2)
        assert ack["injected"] is True and ack["detached"] is True
        assert r.addressed[NAME] == [addressed] and routed == []
        gate.set()
        await asyncio.gather(*r.tasks)
        assert routed == ["answer"] and NAME not in r.addressed

    asyncio.run(go())


def test_a_detached_turn_that_fails_after_the_echo_routes_the_failure_text(tmp_path, monkeypatch):
    async def go():
        gate, routed = asyncio.Event(), []

        async def adapter(peer, text):
            peer["on_echoed"]()
            await gate.wait()
            raise RuntimeError("boom")

        async def on_reply(reply):
            routed.append(reply)

        r = _router(adapter, tmp_path, monkeypatch)
        ack = await asyncio.wait_for(r.turn(NAME, "[g-em] hi", on_reply=on_reply), 2)
        assert ack["injected"] is True
        gate.set()
        await asyncio.gather(*r.tasks)
        assert routed == ["not handed off: boom"]
        assert "TURN-FAILED" in (tmp_path / "unimatrix-peer-router.log").read_text(encoding="utf-8")

    asyncio.run(go())


# ------------------------------------------------------------------ native send_message_to_thread slot

RECV = "01a1b6aa-2222-7000-8000-0000000000cc"
SENDER = "01a1b6aa-3333-7000-8000-0000000000dd"
ENVELOPE = ("[Unimatrix sender role: group-em, verified]\n[codex-b] native-slot check\n\n"
            "Reply with: unimatrix-send.py --to codex-b '<your reply>'")
REGISTRATION = {"name": "codex_tui", "runtimeStatus": "connected",
                "httpOrigin": "http://127.0.0.1:7777", "environmentId": "env-1"}


class _Writer:
    def close(self):
        pass


class FakeSocketWs:
    """A connected app-server answering the native-slot calls and the socket turn from scripted state.

    The native attempt speaks ws.call(); the socket turn speaks raw send/recv — both are answered
    from the same scripted table, and every request is recorded in `calls`.
    """

    def __init__(self, registration=None, tool_result=None, tool_error=None):
        self.registration = registration
        self.tool_result = tool_result
        self.tool_error = tool_error
        self.calls = []
        self.inbox = []
        self.connects = 0
        self.writer = _Writer()

    async def connect(self, sock, host="localhost", path="/"):
        self.connects += 1
        return self

    def _answer(self, method, params):
        if method in ("initialize", "thread/resume"):
            return {}
        if method == "mcpServerStatus/list":
            return {"data": [self.registration] if self.registration else []}
        if method == "mcpServer/tool/call":
            if isinstance(self.tool_error, Exception):
                raise self.tool_error
            if self.tool_error is not None:
                raise pc.RpcError(method, self.tool_error)
            return self.tool_result
        raise AssertionError(f"unexpected call {method}")

    async def call(self, method, params, timeout=None):
        self.calls.append((method, params))
        return self._answer(method, params)

    async def send(self, text):
        msg = json.loads(text)
        if "id" not in msg:  # a notification, not a request
            return
        self.calls.append((msg["method"], msg["params"]))
        self.inbox.append({"id": msg["id"], "result": self._answer(msg["method"], msg["params"])})

    async def recv(self):
        return json.dumps(self.inbox.pop(0))

    async def close(self):
        pass


async def _reply(text):
    return text


def _socket_route(monkeypatch, **ws_kwargs):
    """One fake app-server for every connection codex_turn opens; the socket turn's reply is scripted."""
    monkeypatch.setattr(pc, "sys", SimpleNamespace(platform="linux"))
    ws = FakeSocketWs(**ws_kwargs)
    monkeypatch.setattr(pc, "WsClient", ws)
    monkeypatch.setattr(pc, "_native_sender_thread", lambda text, peers_file=None: SENDER)
    monkeypatch.setattr(pc, "turn_reply", lambda ws_, thread_id, text, timeout: _reply("socket-route-reply"))
    return ws


def _methods(ws):
    return [method for method, _ in ws.calls]


def test_a_codex_sender_with_a_connected_tui_takes_the_native_slot(monkeypatch):
    ws = _socket_route(monkeypatch, registration=REGISTRATION,
                       tool_result={"isError": False, "threadId": RECV, "content": "delegated"})
    reply = asyncio.run(pc.codex_turn("/sock", RECV, ENVELOPE))
    assert reply.startswith("native send_message_to_thread receipt: sender thread " + SENDER)
    status, tool = [p for m, p in ws.calls if m == "mcpServerStatus/list"], \
                   [p for m, p in ws.calls if m == "mcpServer/tool/call"]
    assert status == [{"threadId": SENDER, "serverName": "codex_tui"}]
    assert tool == [{"threadId": SENDER, "server": "codex_tui", "tool": "send_message_to_thread",
                     "environmentId": "env-1", "arguments": {"threadId": RECV, "prompt": ENVELOPE}}]
    assert "thread/resume" not in _methods(ws)  # the socket turn never ran


def test_a_sender_without_a_connected_tui_registration_keeps_the_socket_route(monkeypatch):
    ws = _socket_route(monkeypatch, registration=None)
    reply = asyncio.run(pc.codex_turn("/sock", RECV, ENVELOPE))
    assert reply == "socket-route-reply"
    assert "mcpServer/tool/call" not in _methods(ws)
    assert "thread/resume" in _methods(ws)


def test_a_refused_native_slot_call_keeps_the_socket_route(monkeypatch):
    ws = _socket_route(monkeypatch, registration=REGISTRATION,
                       tool_error={"code": -32603, "message": "unknown MCP server 'codex_tui'"})
    reply = asyncio.run(pc.codex_turn("/sock", RECV, ENVELOPE))
    assert reply == "socket-route-reply"
    assert "thread/resume" in _methods(ws)


def test_an_erroring_tool_receipt_is_never_reported_delivered(monkeypatch):
    ws = _socket_route(monkeypatch, registration=REGISTRATION,
                       tool_result={"isError": True, "threadId": RECV})
    with pytest.raises(RuntimeError, match="delivery is uncertain"):
        asyncio.run(pc.codex_turn("/sock", RECV, ENVELOPE))
    assert "thread/resume" not in _methods(ws)


@pytest.mark.parametrize("lost_receipt", [TimeoutError("timeout"), EOFError("socket closed")])
def test_native_request_with_lost_receipt_never_starts_the_fallback_turn(monkeypatch, lost_receipt):
    ws = _socket_route(monkeypatch, registration=REGISTRATION, tool_error=lost_receipt)
    with pytest.raises(RuntimeError, match="delivery is uncertain"):
        asyncio.run(pc.codex_turn("/sock", RECV, ENVELOPE))
    assert _methods(ws).count("mcpServer/tool/call") == 1
    assert "thread/resume" not in _methods(ws) and ws.connects == 1


@pytest.mark.parametrize("registration", [
    {"name": "codex_tui", "runtimeStatus": "connected", "httpOrigin": "http://10.0.0.5:7777", "environmentId": "env-1"},
    {"name": "codex_tui", "runtimeStatus": "disconnected", "httpOrigin": "http://127.0.0.1:7777", "environmentId": "env-1"},
    {"name": "other_tui", "runtimeStatus": "connected", "httpOrigin": "http://127.0.0.1:7777", "environmentId": "env-1"},
])
def test_a_registration_that_is_not_a_connected_loopback_codex_tui_keeps_the_socket_route(monkeypatch, registration):
    ws = _socket_route(monkeypatch, registration=registration,
                       tool_result={"isError": False, "threadId": RECV})
    reply = asyncio.run(pc.codex_turn("/sock", RECV, ENVELOPE))
    assert reply == "socket-route-reply"
    assert "mcpServer/tool/call" not in _methods(ws)
    assert "thread/resume" in _methods(ws)


def test_an_accepted_native_delivery_with_an_unrecognized_receipt_is_never_delivered_twice(monkeypatch):
    ws = _socket_route(monkeypatch, registration=REGISTRATION,
                       tool_result={"isError": False, "content": "delegated"})
    reply = asyncio.run(pc.codex_turn("/sock", RECV, ENVELOPE))
    assert reply.startswith("native send_message_to_thread receipt, shape unrecognized, not re-delivered: "
                            "sender thread " + SENDER)
    assert "thread/resume" not in _methods(ws)  # the socket route never re-delivers an accepted envelope


def test_an_envelope_without_a_codex_sender_never_attempts_the_native_slot(monkeypatch):
    ws = _socket_route(monkeypatch, registration=REGISTRATION,
                       tool_result={"isError": False, "threadId": RECV})
    monkeypatch.setattr(pc, "_native_sender_thread", lambda text, peers_file=None: None)
    reply = asyncio.run(pc.codex_turn("/sock", RECV, ENVELOPE))
    assert reply == "socket-route-reply"
    assert "mcpServerStatus/list" not in _methods(ws)


def test_an_oversized_envelope_keeps_the_socket_route(monkeypatch):
    ws = _socket_route(monkeypatch, registration=REGISTRATION,
                       tool_result={"isError": False, "threadId": RECV})
    reply = asyncio.run(pc.codex_turn("/sock", RECV, "[" + "x" * (pc.NATIVE_SLOT_PROMPT_LIMIT + 64) + "]"))
    assert reply == "socket-route-reply"
    assert "mcpServerStatus/list" not in _methods(ws)


@pytest.mark.parametrize("error", [TimeoutError(), EOFError(), pc.RpcError("turn/steer", {"code": -32602})])
def test_active_turn_receipt_failure_only_queues_on_a_proven_refusal(monkeypatch, error):
    ws = _socket_route(monkeypatch)
    monkeypatch.setattr(pc, "_private_session_socket", lambda thread_id: "/private")

    def answer(method, params):
        if method == "thread/turns/list":
            return {"data": [{"id": "active", "status": "inProgress"}]}
        if method == "turn/steer":
            raise error
        assert method == "initialize"
        return {}

    monkeypatch.setattr(ws, "_answer", answer)
    monkeypatch.setattr(pc, "queue_turn", lambda *args, **kwargs: _reply("queued"))
    if isinstance(error, pc.RpcError):
        assert asyncio.run(pc.codex_turn("/sock", RECV, ENVELOPE, tui_held=True)) == "queued"
    else:
        with pytest.raises(RuntimeError, match="delivery is uncertain"):
            asyncio.run(pc.codex_turn("/sock", RECV, ENVELOPE, tui_held=True))
    assert _methods(ws).count("turn/steer") == 1


def test_a_tui_held_thread_is_queued_and_never_offered_the_native_slot(monkeypatch):
    async def explode(sock, thread_id, text):
        raise AssertionError("a TUI-held thread must keep the queued-text route")

    monkeypatch.setattr(pc, "attempt_native_slot", explode)
    monkeypatch.setattr(pc, "_native_sender_thread", lambda text, peers_file=None: SENDER)

    async def queued(thread_id, text, timeout=None, on_queued=None, on_echoed=None, sock=None):
        return "queued-reply"

    monkeypatch.setattr(pc, "queue_turn", queued)
    assert asyncio.run(pc.codex_turn("/sock", RECV, ENVELOPE, tui_held=True)) == "queued-reply"


def test_the_native_sender_resolution_reads_only_codex_rows_from_the_registry(tmp_path):
    peers = tmp_path / "peers.json"
    peers.write_text(json.dumps([
        {"name": "codex-b", "vendor": "codex", "target": SENDER},
        {"name": "claude-a", "vendor": "claude", "target": "01a1b6aa-4444-7000-8000-0000000000ee"},
        {"name": "codex-c", "vendor": "codex", "target": "not-a-thread-id"},
    ]), encoding="utf-8")
    assert pc._native_sender_thread("[codex-b] hi", peers_file=peers) == SENDER
    assert pc._native_sender_thread("[Unimatrix sender role: group-em, verified]\n[codex-b] hi",
                                    peers_file=peers) == SENDER
    assert pc._native_sender_thread("[claude-a] hi", peers_file=peers) is None
    assert pc._native_sender_thread("[codex-c] hi", peers_file=peers) is None
    assert pc._native_sender_thread("plain text with no label", peers_file=peers) is None
    assert pc._native_sender_thread("[codex-b] hi", peers_file=tmp_path / "absent.json") is None
