"""A send to an idle Codex peer returns at the adapter's echo; the turn's final answer is never forwarded to the sender."""
import asyncio
import importlib.util
import json
import os
import re
import time
from pathlib import Path

BIN = Path(__file__).resolve().parents[1]
BOUND_S = 2.0


def _load(filename, name):
    spec = importlib.util.spec_from_file_location(name, BIN / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


pr = _load("unimatrix-peer-router.py", "unimatrix_peer_router_injected")
pc = _load("unimatrix-peer-codex.py", "unimatrix_peer_codex_injected")
THR = "01a1b6aa-0000-7000-8000-0000000000cc"
NAME = "codex-a"
CLAUDE, CLAUDE_EP = "claude-sender", "/tmp/cc-test/claude-sender.sock"


def _router(adapter, tmp_path, monkeypatch):
    monkeypatch.setattr(pr, "codex_thread_metadata", lambda home, targets=None: {THR: {}})
    monkeypatch.setattr(pr, "codex_is_sendable_root", lambda row: True)
    monkeypatch.setattr(pr._transport(), "endpoint_exists", lambda ep: True)
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    (sessions / "claude.json").write_text(json.dumps(
        {"pid": os.getpid(), "name": CLAUDE, "messagingSocketPath": CLAUDE_EP, "sessionId": "claude-sid",
         "startedAt": int(time.time() * 1000)}), encoding="utf-8")
    r = pr.Router([{"name": NAME, "vendor": "codex", "target": THR, "codexPid": 1}],
                  sessions_dir=sessions, state_dir=tmp_path, endpoint_dir=tmp_path,
                  adapters={"codex": adapter, "agy": adapter})
    monkeypatch.setattr(r, "peer_stale", lambda name: False)
    r.delivered = []

    async def deliver(peer, endpoint, frame):
        r.delivered.append((peer, endpoint, json.dumps(frame, default=str)))

    monkeypatch.setattr(r, "_deliver_as_peer", deliver)
    return r


def _send(r, text, sender=CLAUDE):
    return r._dispatch({"op": "send", "to": NAME, "text": text, "as": sender})


async def _spin(n=40):
    for _ in range(n):
        await asyncio.sleep(0)


async def _finish_unechoed(r):
    """Await the router's tasks once the adapter has returned; an unechoed item's age watch outlives it by design, so cancel only that."""
    for t in list(r.tasks):
        if t.get_coro().__qualname__.endswith("_age_watch"):
            t.cancel()
    await asyncio.wait_for(asyncio.gather(*r.tasks, return_exceptions=True), BOUND_S)


def _log(tmp_path):
    return (tmp_path / "unimatrix-peer-router.log").read_text(encoding="utf-8")


def test_the_sender_endpoint_resolves_so_a_detached_reply_has_somewhere_to_go(tmp_path, monkeypatch):
    async def adapter(peer, text):
        return "unused"

    r = _router(adapter, tmp_path, monkeypatch)
    assert r.resolve_sender(CLAUDE) == CLAUDE_EP


def test_an_idle_send_returns_injected_at_the_echo_while_the_adapter_reply_is_pending(tmp_path, monkeypatch):
    async def go():
        gate = asyncio.Event()

        async def adapter(peer, text):
            peer["on_echoed"]()
            await gate.wait()
            return "the answer"

        r = _router(adapter, tmp_path, monkeypatch)
        out = await asyncio.wait_for(_send(r, "probe"), BOUND_S)
        assert not gate.is_set()
        assert out["ok"] is True and out["injected"] is True
        assert re.fullmatch(r"[0-9a-f]{12}", out["msg_id"])
        assert "reply" not in out and "held" not in out
        gate.set()
        await asyncio.wait_for(asyncio.gather(*r.tasks), BOUND_S)

    asyncio.run(go())


def test_the_detached_final_answer_is_not_delivered_to_the_sender(tmp_path, monkeypatch):
    async def go():
        gate = asyncio.Event()

        async def adapter(peer, text):
            peer["on_echoed"]()
            await gate.wait()
            return "the answer"

        r = _router(adapter, tmp_path, monkeypatch)
        out = await asyncio.wait_for(_send(r, "probe"), BOUND_S)
        assert out["injected"] is True
        await _spin()
        assert r.delivered == []
        gate.set()
        await asyncio.wait_for(asyncio.gather(*r.tasks), BOUND_S)
        assert r.delivered == []
        assert "FINAL-ANSWER-NOT-FORWARDED" in _log(tmp_path)

    asyncio.run(go())


def test_a_send_while_the_first_item_is_unechoed_is_still_held_with_the_pending_count(tmp_path, monkeypatch):
    async def go():
        gate = asyncio.Event()

        async def adapter(peer, text):
            if peer.get("on_queued"):
                peer["on_queued"]()
            await gate.wait()
            return "ok"

        r = _router(adapter, tmp_path, monkeypatch)
        first = asyncio.create_task(_send(r, "one"))
        await _spin()
        held = await asyncio.wait_for(_send(r, "two"), BOUND_S)
        assert held["ok"] is True and held["held"] is True and held["pending"] == 2
        gate.set()
        assert (await asyncio.wait_for(first, BOUND_S))["ok"] is True
        await _finish_unechoed(r)

    asyncio.run(go())


def test_a_second_send_after_the_first_echo_returns_within_the_bound_not_held_on_the_first_turn(tmp_path, monkeypatch):
    async def go():
        gates, calls = [asyncio.Event(), asyncio.Event()], []

        async def adapter(peer, text):
            n = len(calls)
            calls.append(text)
            peer["on_echoed"]()
            await gates[n].wait()
            return f"answer {n}"

        r = _router(adapter, tmp_path, monkeypatch)
        first = await asyncio.wait_for(_send(r, "one"), BOUND_S)
        assert first["injected"] is True
        second = await asyncio.wait_for(_send(r, "two"), BOUND_S)
        assert second["ok"] is True and (second.get("injected") or second.get("queued")), second
        assert "held" not in second and len(calls) == 2
        assert not any(g.is_set() for g in gates)
        for g in gates:
            g.set()
        await asyncio.wait_for(asyncio.gather(*r.tasks), BOUND_S)
        assert r.delivered == []

    asyncio.run(go())


def test_an_adapter_that_only_queues_and_never_echoes_returns_queued_at_once(tmp_path, monkeypatch):
    async def go():
        gate = asyncio.Event()

        async def adapter(peer, text):
            if peer.get("on_queued"):
                peer["on_queued"]()
            await gate.wait()
            return "late"

        r = _router(adapter, tmp_path, monkeypatch)
        out = await asyncio.wait_for(_send(r, "probe"), BOUND_S)
        assert not gate.is_set()
        assert out["ok"] is True and out["queued"] is True
        assert re.fullmatch(r"[0-9a-f]{12}", out["msg_id"])
        assert "injected" not in out and "reply" not in out
        gate.set()
        await _finish_unechoed(r)

    asyncio.run(go())


def test_a_no_reply_marker_after_the_echo_is_logged_and_never_routed_to_the_sender(tmp_path, monkeypatch):
    async def go():
        gate = asyncio.Event()

        async def adapter(peer, text):
            peer["on_echoed"]()
            await gate.wait()
            return pc.NO_REPLY

        r = _router(adapter, tmp_path, monkeypatch)
        out = await asyncio.wait_for(_send(r, "probe"), BOUND_S)
        assert out["injected"] is True
        assert "no reply before timeout" not in json.dumps(out)
        gate.set()
        await asyncio.wait_for(asyncio.gather(*r.tasks), BOUND_S)
        assert r.delivered == []
        assert "FINAL-ANSWER-NOT-FORWARDED" in _log(tmp_path)

    asyncio.run(go())


def test_an_inbound_frame_to_an_idle_codex_peer_routes_no_reply_after_the_gate(tmp_path, monkeypatch):
    async def go():
        gate = asyncio.Event()

        async def adapter(peer, text):
            peer["on_echoed"]()
            await gate.wait()
            return "the answer"

        r = _router(adapter, tmp_path, monkeypatch)
        frame = pr._contract().build_frame(CLAUDE_EP, CLAUDE, "probe")
        await asyncio.wait_for(r.handle_inbound(NAME, frame), BOUND_S)
        await _spin()
        assert r.delivered == []
        gate.set()
        await asyncio.wait_for(asyncio.gather(*r.tasks), BOUND_S)
        assert r.delivered == []

    asyncio.run(go())


def test_a_late_reply_with_no_resolvable_sender_endpoint_is_logged_as_not_forwarded(tmp_path, monkeypatch):
    async def go():
        gate = asyncio.Event()

        async def adapter(peer, text):
            peer["on_echoed"]()
            await gate.wait()
            return "the answer"

        r = _router(adapter, tmp_path, monkeypatch)
        out = await asyncio.wait_for(_send(r, "probe", sender="cli"), BOUND_S)
        assert out["injected"] is True
        gate.set()
        await asyncio.wait_for(asyncio.gather(*r.tasks), BOUND_S)
        assert r.delivered == []
        assert "FINAL-ANSWER-NOT-FORWARDED" in _log(tmp_path)

    asyncio.run(go())


def test_an_on_reply_that_raises_is_logged_and_closes_the_addressed_entry(tmp_path, monkeypatch):
    async def go():
        gate = asyncio.Event()

        async def adapter(peer, text):
            peer["on_echoed"]()
            await gate.wait()
            return "the answer"

        r = _router(adapter, tmp_path, monkeypatch)

        async def boom(late):
            raise RuntimeError("route exploded")

        addressed = set()
        out = await asyncio.wait_for(
            r.turn(NAME, "hi", addressed, source_name=CLAUDE, on_reply=boom), BOUND_S)
        assert isinstance(out, dict) and out["injected"] is True
        gate.set()
        await asyncio.wait_for(asyncio.gather(*r.tasks), BOUND_S)
        assert "TURN-FAILED" in _log(tmp_path) and "route exploded" in _log(tmp_path)
        assert NAME not in r.addressed

    asyncio.run(go())


def test_the_cli_prints_injected_for_the_peer_and_msg_id(monkeypatch, capsys):
    us = _load("unimatrix-send.py", "unimatrix_send_injected")

    class Fake:
        ROUTER_ENDPOINT_SEED = "x"

        def endpoint_path(self, seed, d=None):
            return "ctl"

        def request_line(self, ctl, req):
            return {"ok": True, "injected": True, "msg_id": "abc123abc123"}

    monkeypatch.setattr(us, "_router", lambda: Fake())
    assert us.main(["--to", "cx", "hi"]) == 0
    assert capsys.readouterr().out.strip() == "queued for cx: abc123abc123"
