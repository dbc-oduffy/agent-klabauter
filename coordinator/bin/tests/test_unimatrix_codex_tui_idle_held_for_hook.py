"""A TUI Codex peer with nothing inflight gets its message held and spooled for the PostToolUse hook, not
enqueued natively (whose queue drains only at the TUI's turn end); unclaimed past the hold bound it is queued."""
import asyncio
import importlib.util
import json
import os
import sys
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

BIN = Path(__file__).resolve().parents[1]
THR = "01a1b6aa-0000-7000-8000-0000000000f1"
NAME = "codex-tui"
CLAUDE, CLAUDE_EP = "claude-sender", "/tmp/cc-test/claude-sender.sock"
if str(BIN) not in sys.path:
    sys.path.insert(0, str(BIN))


def _load(filename, name):
    spec = importlib.util.spec_from_file_location(name, BIN / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


pr = _load("unimatrix-peer-router.py", "unimatrix_peer_router_tui_idle_held")


def _router(adapter, tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    monkeypatch.setattr(pr, "codex_thread_metadata", lambda h, targets=None: {THR: {}})
    monkeypatch.setattr(pr, "codex_is_sendable_root", lambda row: True)
    monkeypatch.setattr(pr._transport(), "endpoint_exists", lambda ep: True)
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    (tmp_path / "state").mkdir()
    (sessions / "claude.json").write_text(json.dumps(
        {"pid": os.getpid(), "name": CLAUDE, "messagingSocketPath": CLAUDE_EP, "sessionId": "claude-sid",
         "startedAt": int(time.time() * 1000)}), encoding="utf-8")
    r = pr.Router([{"name": NAME, "vendor": "codex", "target": THR, "codexPid": 1, "tui": True}],
                  sessions_dir=sessions, state_dir=tmp_path / "state", endpoint_dir=tmp_path,
                  adapters={"codex": adapter})
    monkeypatch.setattr(r, "peer_stale", lambda name: False)

    async def deliver(peer, endpoint, frame):
        return None

    monkeypatch.setattr(r, "_deliver_as_peer", deliver)
    return r


def _logged(r, event, msg_id):
    path = Path(r.log_path)
    return path.exists() and any(f" {event} " in ln and f" {msg_id}" in ln
                                 for ln in path.read_text(encoding="utf-8").splitlines())


async def _until(predicate, limit_s=10.0):
    for _ in range(int(limit_s / 0.01)):
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not reached")


async def _stop(r):
    pending = list(r.tasks)
    for task in pending:
        task.cancel()
    await asyncio.gather(*pending, return_exceptions=True)


def _adapter(calls):
    async def adapter(peer, text):
        calls.append(text)
        if peer["on_queued"] is not None:
            peer["on_queued"]()
        peer["on_echoed"]()
        return "answer"
    return adapter


def test_an_idle_queue_tui_message_is_spooled_and_the_hook_claim_delivers_it(tmp_path, monkeypatch):
    async def go():
        calls = []
        r = _router(_adapter(calls), tmp_path, monkeypatch)
        monkeypatch.setattr(pr, "HOLD_BOUND_S", 30.0)
        send = asyncio.create_task(r._dispatch({"op": "send", "to": NAME, "text": "hello", "as": CLAUDE}))
        await _until(lambda: r.outbox.get(NAME) and r.outbox[NAME]["held"])
        msg_id = r.outbox[NAME]["held"][0]["id"]
        spool = r._held_spool_path(msg_id)
        assert spool.exists()
        os.replace(spool, spool.with_suffix(".hooked"))
        await _until(lambda: _logged(r, "INJECTED", msg_id))
        await asyncio.gather(send, return_exceptions=True)
        await _stop(r)
        return calls

    assert asyncio.run(go()) == []


def test_an_unclaimed_tui_message_is_queued_natively_after_the_hold_bound(tmp_path, monkeypatch):
    async def go():
        calls = []
        r = _router(_adapter(calls), tmp_path, monkeypatch)
        monkeypatch.setattr(pr, "HOLD_BOUND_S", 0.3)
        send = asyncio.create_task(r._dispatch({"op": "send", "to": NAME, "text": "hello", "as": CLAUDE}))
        await _until(lambda: len(calls) == 1)
        await asyncio.gather(send, return_exceptions=True)
        await _stop(r)
        return calls

    assert len(asyncio.run(go())) == 1


def test_a_non_tui_peer_whose_hook_has_claimed_before_is_held_for_the_hook(tmp_path, monkeypatch):
    async def go():
        calls = []
        r = _router(_adapter(calls), tmp_path, monkeypatch)
        r.peers[NAME] = {**r.peers[NAME], "tui": False}
        monkeypatch.setattr(r, "thread_held", lambda thread_id: False)
        r._hook_peers = {NAME}
        monkeypatch.setattr(pr, "HOLD_BOUND_S", 30.0)
        send = asyncio.create_task(r._dispatch({"op": "send", "to": NAME, "text": "hello", "as": CLAUDE}))
        await _until(lambda: r.outbox.get(NAME) and r.outbox[NAME]["held"])
        msg_id = r.outbox[NAME]["held"][0]["id"]
        spool = r._held_spool_path(msg_id)
        os.replace(spool, spool.with_suffix(".hooked"))
        await _until(lambda: _logged(r, "INJECTED", msg_id))
        await asyncio.gather(send, return_exceptions=True)
        await _stop(r)
        return calls

    assert asyncio.run(go()) == []


def test_a_peer_with_no_hook_claim_on_record_is_still_queued_natively_at_once(tmp_path, monkeypatch):
    async def go():
        calls = []
        r = _router(_adapter(calls), tmp_path, monkeypatch)
        r.peers[NAME] = {**r.peers[NAME], "tui": False}
        monkeypatch.setattr(r, "thread_held", lambda thread_id: False)
        r._hook_peers = set()
        monkeypatch.setattr(pr, "HOLD_BOUND_S", 30.0)
        send = asyncio.create_task(r._dispatch({"op": "send", "to": NAME, "text": "hello", "as": CLAUDE}))
        await _until(lambda: len(calls) == 1, limit_s=5.0)
        await asyncio.gather(send, return_exceptions=True)
        await _stop(r)
        return calls

    assert len(asyncio.run(go())) == 1
