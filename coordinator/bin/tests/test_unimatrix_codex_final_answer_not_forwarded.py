"""A Codex turn started by a Unimatrix message never has its final answer forwarded to the sender."""
import asyncio
import importlib.util
import json
import os
import time
from pathlib import Path

BIN = Path(__file__).resolve().parents[1]
BOUND_S = 2.0
THR = "01a1b6aa-0000-7000-8000-0000000000dd"
NAME = "codex-a"
CLAUDE, CLAUDE_EP = "claude-sender", "/tmp/cc-test/claude-sender.sock"


def _load(filename, name):
    spec = importlib.util.spec_from_file_location(name, BIN / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


pr = _load("unimatrix-peer-router.py", "unimatrix_peer_router_final_answer")


def _router(adapter, tmp_path, monkeypatch, vendor="codex"):
    monkeypatch.setattr(pr, "codex_thread_metadata", lambda home, targets=None: {THR: {}})
    monkeypatch.setattr(pr, "codex_is_sendable_root", lambda row: True)
    monkeypatch.setattr(pr._transport(), "endpoint_exists", lambda ep: True)
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    (sessions / "claude.json").write_text(json.dumps(
        {"pid": os.getpid(), "name": CLAUDE, "messagingSocketPath": CLAUDE_EP, "sessionId": "claude-sid",
         "startedAt": int(time.time() * 1000)}), encoding="utf-8")
    target = THR if vendor == "codex" else "conv-1"
    row = {"name": NAME, "vendor": vendor, "target": target}
    if vendor == "codex":
        row["codexPid"] = 1
    r = pr.Router([row], sessions_dir=sessions, state_dir=tmp_path, endpoint_dir=tmp_path,
                  adapters={"codex": adapter, "agy": adapter})
    monkeypatch.setattr(r, "peer_stale", lambda name: False)
    r.delivered = []

    async def deliver(peer, endpoint, frame):
        r.delivered.append((peer, endpoint, json.dumps(frame, default=str)))

    monkeypatch.setattr(r, "_deliver_as_peer", deliver)
    return r


def _log(tmp_path):
    return (tmp_path / "unimatrix-peer-router.log").read_text(encoding="utf-8")


def _inbound():
    return pr._contract().build_frame(CLAUDE_EP, CLAUDE, "probe")


def test_a_detached_inbound_codex_turn_final_answer_is_not_forwarded(tmp_path, monkeypatch):
    async def go():
        gate = asyncio.Event()

        async def adapter(peer, text):
            peer["on_echoed"]()
            await gate.wait()
            return "sealed answer"

        r = _router(adapter, tmp_path, monkeypatch)
        await asyncio.wait_for(r.handle_inbound(NAME, _inbound()), BOUND_S)
        gate.set()
        await asyncio.wait_for(asyncio.gather(*r.tasks), BOUND_S)
        assert r.delivered == []
        assert "FINAL-ANSWER-NOT-FORWARDED" in _log(tmp_path)
        assert NAME not in r.addressed

    asyncio.run(go())


def test_a_synchronous_inbound_codex_turn_final_answer_is_not_forwarded(tmp_path, monkeypatch):
    async def go():
        async def adapter(peer, text):
            return "sealed answer"

        r = _router(adapter, tmp_path, monkeypatch)
        await asyncio.wait_for(r.handle_inbound(NAME, _inbound()), BOUND_S)
        if r.tasks:
            await asyncio.wait_for(asyncio.gather(*r.tasks), BOUND_S)
        assert r.delivered == []
        assert "FINAL-ANSWER-NOT-FORWARDED" in _log(tmp_path)

    asyncio.run(go())


def test_a_send_op_to_a_codex_peer_does_not_forward_the_final_answer(tmp_path, monkeypatch):
    async def go():
        gate = asyncio.Event()

        async def adapter(peer, text):
            peer["on_echoed"]()
            await gate.wait()
            return "sealed answer"

        r = _router(adapter, tmp_path, monkeypatch)
        out = await asyncio.wait_for(
            r._dispatch({"op": "send", "to": NAME, "text": "probe", "as": CLAUDE}), BOUND_S)
        assert out["injected"] is True
        gate.set()
        await asyncio.wait_for(asyncio.gather(*r.tasks), BOUND_S)
        assert r.delivered == []
        assert "FINAL-ANSWER-NOT-FORWARDED" in _log(tmp_path)

    asyncio.run(go())


def test_a_send_op_whose_turn_ends_before_any_echo_returns_no_final_answer_to_the_sender(tmp_path, monkeypatch):
    async def go():
        async def adapter(peer, text):
            return "sealed answer"

        r = _router(adapter, tmp_path, monkeypatch)
        out = await asyncio.wait_for(
            r._dispatch({"op": "send", "to": NAME, "text": "probe", "as": CLAUDE}), BOUND_S)
        assert out.get("ok") is True
        assert "reply" not in out
        assert "sealed answer" not in json.dumps(out)
        assert "FINAL-ANSWER-NOT-FORWARDED" in _log(tmp_path)

    asyncio.run(go())


def test_a_harvested_codex_row_is_journaled_with_forwarded_false(tmp_path, monkeypatch):
    async def go():
        from _unimatrix import message_status
        monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))

        async def adapter(peer, text):
            peer["on_echoed"]()
            return "sealed answer"

        r = _router(adapter, tmp_path, monkeypatch)
        await asyncio.wait_for(r.handle_inbound(NAME, _inbound()), BOUND_S)
        if r.tasks:
            await asyncio.wait_for(asyncio.gather(*r.tasks), BOUND_S)
        await r._journal_flush()
        rows = [json.loads(x) for x in message_status.codex_outcomes_path().read_text(encoding="utf-8").splitlines()]
        harvested = [row for row in rows if row["event"] == "harvested"]
        assert len(harvested) == 1 and harvested[0]["forwarded"] is False
        assert "FINAL-ANSWER-NOT-FORWARDED" in _log(tmp_path)

    import sys
    if str(BIN) not in sys.path:
        sys.path.insert(0, str(BIN))
    asyncio.run(go())


def test_a_non_codex_peer_still_forwards_its_reply(tmp_path, monkeypatch):
    async def go():
        async def adapter(peer, text):
            return "agy answer"

        r = _router(adapter, tmp_path, monkeypatch, vendor="agy")
        await asyncio.wait_for(r.handle_inbound(NAME, _inbound()), BOUND_S)
        assert len(r.delivered) == 1
        assert f"[reply] {NAME}: agy answer" in r.delivered[0][2]
        assert "FINAL-ANSWER-NOT-FORWARDED" not in _log(tmp_path)

    asyncio.run(go())
