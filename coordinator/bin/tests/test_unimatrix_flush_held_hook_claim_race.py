"""A hook claim that takes a held spool row (`.claimed`, then `.hooked` once its answer is written) inside _flush_held's window is delivered once, via the hook; an unclaimed held message is still flushed."""
import asyncio
import importlib.util
import json
import os
import sys
import time
from pathlib import Path

import pytest
from coordinator_core.agent_pipe import codex_held_spool as held_spool

pytestmark = pytest.mark.complete

BIN = Path(__file__).resolve().parents[1]
THR = "01a1b6aa-0000-7000-8000-0000000000f2"
NAME = "codex-tui"
CLAUDE, CLAUDE_EP = "claude-sender", "/tmp/cc-test/claude-sender.sock"
if str(BIN) not in sys.path:
    sys.path.insert(0, str(BIN))


def _load(filename, name):
    spec = importlib.util.spec_from_file_location(name, BIN / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


pr = _load("unimatrix-peer-router.py", "unimatrix_peer_router_flush_hook_race")


def _router(adapter, tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    monkeypatch.setattr(pr, "codex_thread_metadata", lambda h, targets=None: {THR: {}})
    monkeypatch.setattr(pr, "codex_is_sendable_root", lambda row: True)
    monkeypatch.setattr(pr._transport(), "endpoint_exists", lambda ep: True)
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    state = held_spool.spool_dir(home).parent
    state.mkdir(parents=True)
    (sessions / "claude.json").write_text(json.dumps(
        {"pid": os.getpid(), "name": CLAUDE, "messagingSocketPath": CLAUDE_EP, "sessionId": "claude-sid",
         "startedAt": int(time.time() * 1000)}), encoding="utf-8")
    r = pr.Router([{"name": NAME, "vendor": "codex", "target": THR, "codexPid": 1, "tui": True}],
                  sessions_dir=sessions, state_dir=state, endpoint_dir=tmp_path,
                  adapters={"codex": adapter})
    monkeypatch.setattr(r, "peer_stale", lambda name: False)
    r.codex_home = tmp_path / "codex"

    async def deliver(peer, endpoint, frame):
        return None

    async def refuse_steer(peer, text):
        return None

    r.adapters["codex_steer"] = refuse_steer
    monkeypatch.setattr(r, "_deliver_as_peer", deliver)
    return r


def _append_event(r, event):
    sessions = r.codex_home / "sessions"
    sessions.mkdir(parents=True, exist_ok=True)
    with (sessions / f"rollout-test-{THR}.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "event_msg", "payload": {"type": event}}) + "\n")


async def _stop(r):
    pending = [*r.tasks, *r.age_tasks]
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


async def _hold_behind_unechoed_boundary(r, monkeypatch, text):
    """Hold `text` behind an echoed inflight item, then mark that item unechoed at its turn boundary so a boundary flush supersedes it."""
    monkeypatch.setattr(pr, "HOLD_BOUND_S", 30.0)
    _append_event(r, "task_started")
    now = time.time()
    earlier = {"id": "earlier", "received": now, "sender": CLAUDE, "text": "earlier", "msgs": [], "echoed": True}
    r.outbox[NAME] = {"p": r.peers[NAME], "held": [], "inflight": earlier, "failed": []}
    await r._dispatch({"op": "send", "to": NAME, "text": text, "as": CLAUDE})
    box = r.outbox[NAME]
    assert len(box["held"]) == 1
    earlier["echoed"] = False
    earlier["boundary_at"] = time.time()
    return box, box["held"][0]["id"]


def test_hook_claim_inside_the_flush_rename_window_delivers_once_via_the_hook(tmp_path, monkeypatch):
    async def go():
        calls = []
        r = _router(_adapter(calls), tmp_path, monkeypatch)
        try:
            box, msg_id = await _hold_behind_unechoed_boundary(r, monkeypatch, "race")
            path = r._held_spool_path(msg_id)
            replace = os.replace

            def race(src, dst):
                if src == path and dst.suffix == ".flushed":
                    assert [row.msg_id for row in held_spool.claim(tmp_path / "home", thread_id=THR)] == [msg_id]
                return replace(src, dst)

            monkeypatch.setattr(pr.os, "replace", race)
            r._flush_held(NAME, at_boundary=True)
            await asyncio.sleep(0.05)
            assert [m["id"] for m in box["held"]] == [msg_id], "a claim whose answer is not yet written stays held"
            assert calls == [] and msg_id not in box.get("outcomes", {})
            assert held_spool.settle(tmp_path / "home", [msg_id]) == [msg_id]
            assert r._take_hooked(NAME, box)
            assert box.get("outcomes", {}).get(msg_id) == "delivered-hook"
            assert not box["held"] and box["inflight"] is None
            assert calls == []
        finally:
            await _stop(r)

    asyncio.run(go())


def test_unclaimed_held_message_is_still_flushed(tmp_path, monkeypatch):
    async def go():
        calls = []
        r = _router(_adapter(calls), tmp_path, monkeypatch)
        try:
            box, msg_id = await _hold_behind_unechoed_boundary(r, monkeypatch, "plain")
            r._flush_held(NAME, at_boundary=True)
            for _ in range(500):
                if calls:
                    break
                await asyncio.sleep(0.01)
            assert len(calls) == 1 and "plain" in calls[0]
            assert box.get("outcomes", {}).get(msg_id) != "delivered-hook"
            assert not r._held_spool_path(msg_id).with_suffix(".hooked").exists()
        finally:
            await _stop(r)

    asyncio.run(go())
