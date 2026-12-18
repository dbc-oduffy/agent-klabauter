"""The router journals Codex outcome rows (enqueued, held, injected, harvested, failed) that message_status.lookup reads."""
import asyncio
import importlib.util
import json
import os
import sys
import time
from pathlib import Path

BIN = Path(__file__).resolve().parents[1]
BOUND_S = 2.0
if str(BIN) not in sys.path:
    sys.path.insert(0, str(BIN))


def _load(filename, name):
    spec = importlib.util.spec_from_file_location(name, BIN / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


pr = _load("unimatrix-peer-router.py", "unimatrix_peer_router_outcomes")
from _unimatrix import message_status  # noqa: E402

THR = "01a1b6aa-0000-7000-8000-0000000000dd"
NAME = "codex-a"
CLAUDE, CLAUDE_EP = "claude-sender", "/tmp/cc-test/claude-sender.sock"


def _router(adapter, tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    monkeypatch.setattr(pr, "codex_thread_metadata", lambda h, targets=None: {THR: {}})
    monkeypatch.setattr(pr, "codex_is_sendable_root", lambda row: True)
    monkeypatch.setattr(pr._transport(), "endpoint_exists", lambda ep: True)
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    (sessions / "claude.json").write_text(json.dumps(
        {"pid": os.getpid(), "name": CLAUDE, "messagingSocketPath": CLAUDE_EP, "sessionId": "claude-sid",
         "startedAt": int(time.time() * 1000)}), encoding="utf-8")
    r = pr.Router([{"name": NAME, "vendor": "codex", "target": THR, "codexPid": 1}],
                  sessions_dir=sessions, state_dir=tmp_path / "state", endpoint_dir=tmp_path,
                  adapters={"codex": adapter})
    monkeypatch.setattr(r, "peer_stale", lambda name: False)

    async def deliver(peer, endpoint, frame):
        return None

    monkeypatch.setattr(r, "_deliver_as_peer", deliver)
    return r, home


def _send(r, text):
    return r._dispatch({"op": "send", "to": NAME, "text": text, "as": CLAUDE})


def _events(home, msg_id):
    path = message_status.codex_outcomes_path(home)
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []
    return [row["event"] for row in rows if row["msg_id"] == msg_id], rows


async def _spin(seconds=0.2):
    await asyncio.sleep(seconds)


async def _until(predicate):
    for _ in range(int(BOUND_S / 0.01)):
        if predicate():
            return
        await asyncio.sleep(0.01)


def test_an_echoed_and_answered_send_leaves_enqueued_injected_harvested_and_lookup_reads_queued(tmp_path, monkeypatch):
    async def go():
        gate = asyncio.Event()

        async def adapter(peer, text):
            peer["on_echoed"]()
            await gate.wait()
            return "the answer"

        r, home = _router(adapter, tmp_path, monkeypatch)
        out = await asyncio.wait_for(_send(r, "probe"), BOUND_S)
        msg_id = out["msg_id"]
        events, _ = _events(home, msg_id)
        assert events == ["enqueued", "injected"]
        assert message_status.lookup(msg_id, home)["state"] == "queued"
        gate.set()
        await asyncio.wait_for(asyncio.gather(*r.tasks), BOUND_S)
        events, rows = _events(home, msg_id)
        assert events == ["enqueued", "injected", "harvested"]
        assert all(set(row) == {"at", "peer", "msg_id", "event"} | ({"forwarded"} if row["event"] == "harvested" else set()) for row in rows)
        found = message_status.lookup(msg_id, home)
        assert found["state"] == "queued" and found["route"] == "codex"  # invariant: the Router never forwards a Codex final answer, so a harvest is queued, not replied
        assert "codex-outcomes.jsonl" in found["evidence"]

    asyncio.run(go())


def test_a_held_send_journals_held_then_injected_and_harvested_when_flushed(tmp_path, monkeypatch):
    async def go():
        gate = asyncio.Event()

        async def adapter(peer, text):
            if peer.get("on_queued"):
                peer["on_queued"]()
            await gate.wait()
            peer["on_echoed"]()
            return "ok"

        r, home = _router(adapter, tmp_path, monkeypatch)
        first = asyncio.create_task(_send(r, "one"))
        await _spin()
        held = await asyncio.wait_for(_send(r, "two"), BOUND_S)
        assert held["held"] is True
        held_id = next(row["msg_id"] for row in _events(home, "x")[1] if row["event"] == "held")
        assert _events(home, held_id)[0] == ["enqueued", "held"]
        assert message_status.lookup(held_id, home)["state"] == "queued"
        gate.set()
        await asyncio.wait_for(first, BOUND_S)
        await asyncio.wait_for(asyncio.gather(*r.tasks), BOUND_S)
        await _until(lambda: _events(home, held_id)[0][-1:] == ["harvested"])
        events, _ = _events(home, held_id)
        assert events[:2] == ["enqueued", "held"] and "injected" in events and events[-1] == "harvested"

    asyncio.run(go())


def test_a_turn_that_fails_before_the_echo_journals_failed_never_harvested(tmp_path, monkeypatch):
    async def go():
        async def adapter(peer, text):
            raise RuntimeError("socket gone")

        r, home = _router(adapter, tmp_path, monkeypatch)
        await asyncio.wait_for(_send(r, "probe"), BOUND_S)
        await asyncio.wait_for(asyncio.gather(*r.tasks), BOUND_S)
        rows = _events(home, "x")[1]
        ids = {row["msg_id"] for row in rows}
        assert len(ids) == 1
        events, _ = _events(home, ids.pop())
        assert events == ["enqueued", "failed"]
        assert "harvested" not in [row["event"] for row in rows]

    asyncio.run(go())


def test_enqueue_and_injection_alone_never_read_seen_or_replied(tmp_path, monkeypatch):
    async def go():
        gate = asyncio.Event()

        async def adapter(peer, text):
            await gate.wait()
            return "ok"

        r, home = _router(adapter, tmp_path, monkeypatch)
        sending = asyncio.create_task(_send(r, "probe"))
        await _spin()
        msg_id = _events(home, "x")[1][0]["msg_id"]
        assert _events(home, msg_id)[0] == ["enqueued"]
        assert message_status.lookup(msg_id, home)["state"] == "queued"
        path = message_status.codex_outcomes_path(home)
        pr._core_module("journal").append(path, {"at": 1.0, "peer": NAME, "msg_id": msg_id, "event": "injected"})
        assert message_status.lookup(msg_id, home)["state"] == "queued"
        sending.cancel()
        gate.set()
        await asyncio.wait_for(asyncio.gather(*r.tasks, return_exceptions=True), BOUND_S)

    asyncio.run(go())


def test_an_unknown_id_or_one_the_router_never_journaled_reads_unknown_never_not_handed(tmp_path, monkeypatch):
    async def go():
        async def adapter(peer, text):
            peer["on_echoed"]()
            return "ok"

        r, home = _router(adapter, tmp_path, monkeypatch)
        assert message_status.lookup("000000000000", home)["state"] == "unknown"
        await asyncio.wait_for(_send(r, "probe"), BOUND_S)
        await asyncio.wait_for(asyncio.gather(*r.tasks), BOUND_S)
        msg_id = _events(home, "x")[1][0]["msg_id"]
        for key in ("000000000000", msg_id[:6], "deadbeefdeadbeef"):
            found = message_status.lookup(key, home)
            assert found["state"] == "unknown" and found["evidence"] is None
        assert message_status.lookup(msg_id, home)["state"] == "queued"

    asyncio.run(go())


def test_an_unwritable_journal_never_fails_the_delivery(tmp_path, monkeypatch):
    async def go():
        gate = asyncio.Event()

        async def adapter(peer, text):
            peer["on_echoed"]()
            await gate.wait()
            return "ok"

        r, home = _router(adapter, tmp_path, monkeypatch)

        def refuse(path, row, keep=500):
            raise PermissionError("read-only journal")

        monkeypatch.setattr(pr._core_module("journal"), "append", refuse)
        out = await asyncio.wait_for(_send(r, "probe"), BOUND_S)
        assert out["ok"] is True and out["injected"] is True
        gate.set()
        await asyncio.wait_for(asyncio.gather(*r.tasks), BOUND_S)

    asyncio.run(go())
