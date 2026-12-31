"""A router-queued Codex message's echo row carries the app-server clientUserMessageId, so `--status <router id>` reads a per-message witness."""
import asyncio
import contextvars
import importlib.util
import json
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.complete

BIN = Path(__file__).resolve().parents[1]
BOUND_S = 2.0
if str(BIN) not in sys.path:
    sys.path.insert(0, str(BIN))


def _load(filename, name):
    spec = importlib.util.spec_from_file_location(name, BIN / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


pr = _load("unimatrix-peer-router.py", "unimatrix_peer_router_client_id")
pc = _load("unimatrix-peer-codex.py", "unimatrix_peer_codex_client_id")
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


def _rows(home):
    path = message_status.codex_outcomes_path(home)
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def _by_event(home, event):
    return [row for row in _rows(home) if row["event"] == event]


async def _until(predicate):
    for _ in range(int(BOUND_S / 0.01)):
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not reached")


def test_an_echo_with_a_client_id_journals_it_on_the_injected_row_and_status_reads_it(tmp_path, monkeypatch):
    async def go():
        gate = asyncio.Event()

        async def adapter(peer, text):
            peer["on_client_id"]("client-X")
            peer["on_echoed"]()
            await gate.wait()
            return "answer"

        r, home = _router(adapter, tmp_path, monkeypatch)
        out = await asyncio.wait_for(_send(r, "probe"), BOUND_S)
        msg_id = out["msg_id"]
        (row,) = _by_event(home, "injected")
        assert row["msg_id"] == msg_id and row["client_message_id"] == "client-X"
        assert all("client_message_id" not in other for other in _rows(home) if other["event"] != "injected")
        found = message_status.lookup(msg_id, home)
        assert found["state"] == "queued" and "client message id client-X" in message_status.describe(found)
        gate.set()
        await asyncio.wait_for(asyncio.gather(*r.tasks), BOUND_S)

    asyncio.run(go())


def test_an_enqueue_with_no_client_id_leaves_the_plain_row_shape(tmp_path, monkeypatch):
    async def go():
        async def adapter(peer, text):
            peer["on_echoed"]()
            return "answer"

        r, home = _router(adapter, tmp_path, monkeypatch)
        await asyncio.wait_for(_send(r, "probe"), BOUND_S)
        await asyncio.wait_for(asyncio.gather(*r.tasks), BOUND_S)
        assert all("client_message_id" not in row for row in _rows(home))
        assert all(set(row) - {"outcome", "forwarded"} == {"at", "peer", "msg_id", "event"} for row in _rows(home))

    asyncio.run(go())


def test_each_echo_resolves_to_exactly_one_router_id_across_a_held_flush(tmp_path, monkeypatch):
    async def go():
        calls = []
        first_done, second_gate = asyncio.Event(), asyncio.Event()

        async def adapter(peer, text):
            calls.append(text)
            peer["on_client_id"](f"client-{len(calls)}")
            if peer["on_queued"] is not None:
                peer["on_queued"]()
            if len(calls) == 1:
                await first_done.wait()
            peer["on_echoed"]()
            await second_gate.wait()
            return "answer"

        r, home = _router(adapter, tmp_path, monkeypatch)
        first = asyncio.create_task(_send(r, "one"))
        await _until(lambda: len(calls) == 1)
        held = await asyncio.wait_for(_send(r, "two"), BOUND_S)
        assert held.get("held") is True
        first_done.set()
        await _until(lambda: len(_by_event(home, "injected")) == 2)
        mapping = {row["msg_id"]: row["client_message_id"] for row in _by_event(home, "injected")}
        assert len(mapping) == 2 and sorted(mapping.values()) == ["client-1", "client-2"]
        first_id, held_id = [row["msg_id"] for row in _by_event(home, "enqueued")]
        assert mapping == {first_id: "client-1", held_id: "client-2"}
        second_gate.set()
        for task in [first, *r.tasks]:
            task.cancel()
        await asyncio.gather(first, *r.tasks, return_exceptions=True)

    asyncio.run(go())


def test_a_late_echo_after_age_out_is_one_terminal_row_one_enqueue_and_the_witness_survives(tmp_path, monkeypatch):
    async def go():
        calls = []
        late, done = asyncio.Event(), asyncio.Event()

        async def adapter(peer, text):
            calls.append(text)
            if peer["on_queued"] is not None:
                peer["on_queued"]()
            if len(calls) == 1:
                peer["on_client_id"]("client-late")
                await late.wait()
            else:
                peer["on_client_id"]("client-next")
            peer["on_echoed"]()
            await done.wait()
            return "answer"

        r, home = _router(adapter, tmp_path, monkeypatch)
        monkeypatch.setattr(pr, "INFLIGHT_AGE_BOUND_S", 0.05)
        sending = asyncio.create_task(_send(r, "probe"))
        await _until(lambda: len(calls) == 1)
        msg_id = _rows(home)[0]["msg_id"]
        await asyncio.wait_for(_send(r, "next"), BOUND_S)
        await _until(lambda: any(row.get("outcome") == pr.AGED_OUTCOME for row in _rows(home)))
        late.set()
        await _until(lambda: [row for row in _by_event(home, "injected") if row["msg_id"] == msg_id])
        done.set()
        await asyncio.gather(sending, *r.tasks, return_exceptions=True)
        rows = [row for row in _rows(home) if row["msg_id"] == msg_id]
        assert len(calls) == 2  # one enqueue per message: the aged one is never re-enqueued
        assert not [row for row in rows if row["event"] == "failed"]
        terminal = [row for row in rows if row["event"] == "injected"]
        assert len(terminal) == 1 and terminal[0]["client_message_id"] == "client-late"
        assert r.codex_pending(NAME)["failed"] == []
        assert "client message id client-late" in message_status.describe(message_status.lookup(msg_id, home))

    asyncio.run(go())


def test_the_default_codex_adapter_hands_the_router_sink_to_the_peer_module_for_the_turn(monkeypatch):
    seen = {}

    async def codex_turn(sock, target, text, **kw):
        seen["sink"] = fake.CLIENT_ID_SINK.get()
        fake.CLIENT_ID_SINK.get()("client-wired")
        return "reply"

    fake = SimpleNamespace(CLIENT_ID_SINK=contextvars.ContextVar("sink", default=None),
                           TURN_BOUNDARY_SINK=contextvars.ContextVar("boundary", default=None),
                           codex_turn=codex_turn, socket_path=lambda: "sock")
    monkeypatch.setattr(pr, "_load", lambda filename, name: fake)
    got = []

    async def run():
        peer = {"target": THR, "on_client_id": got.append}
        reply = await pr.default_adapters()["codex"](peer, "text")
        return reply, fake.CLIENT_ID_SINK.get()

    reply, after = asyncio.run(run())
    assert reply == "reply" and seen["sink"] is not None and got == ["client-wired"] and after is None


def test_queue_turn_reports_the_confirmed_client_id_to_the_sink_and_survives_a_sink_failure(monkeypatch):
    async def enqueue_native(endpoint, thread_id, text):
        return "client-confirmed"

    class NoTail:
        def __init__(self, thread_id):
            raise OSError("no rollout")

    monkeypatch.setattr(pc, "enqueue_native", enqueue_native)
    monkeypatch.setattr(pc, "RolloutTail", NoTail)
    got = []

    async def run(sink):
        token = pc.CLIENT_ID_SINK.set(sink)
        try:
            return await pc.queue_turn(THR, "text", sock="sock")
        finally:
            pc.CLIENT_ID_SINK.reset(token)

    assert asyncio.run(run(got.append)) == pc.NO_REPLY and got == ["client-confirmed"]

    def broken(client_id):
        raise RuntimeError("witness failed")

    assert asyncio.run(run(broken)) == pc.NO_REPLY
