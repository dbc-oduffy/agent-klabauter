"""An idle, ready TUI Codex peer (nothing inflight, steer finds no running turn) has its held message flushed at once, so
it wakes the peer (616320ef99); a hook-capable non-TUI peer is held for the PostToolUse hook first and queued after the
hold bound."""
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


def test_an_idle_ready_tui_peer_message_is_flushed_at_once_and_not_left_for_the_hook(tmp_path, monkeypatch):
    async def go():
        calls = []
        r = _router(_adapter(calls), tmp_path, monkeypatch)
        monkeypatch.setattr(pr, "HOLD_BOUND_S", 30.0)
        send = asyncio.create_task(r._dispatch({"op": "send", "to": NAME, "text": "hello", "as": CLAUDE}))
        await _until(lambda: len(calls) == 1, limit_s=5.0)
        await asyncio.gather(send, return_exceptions=True)
        box = r.outbox[NAME]
        assert not box["held"]
        assert not list(r._held_spool_path("x").parent.glob("*.json"))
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


def test_a_running_turn_holds_the_message_past_the_bound_until_the_hook_claims_it_and_a_released_claim_is_still_delivered(tmp_path, monkeypatch):
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)

    async def go():
        calls = []
        r = _router(_adapter(calls), tmp_path, monkeypatch)
        running = {"now": True}

        async def codex_running(peer):
            return running["now"]

        r.adapters["codex_running"] = codex_running
        monkeypatch.setattr(pr, "HOLD_BOUND_S", 0.05)
        monkeypatch.setattr(pr, "HOOK_POLL_S", 0.02)
        monkeypatch.setattr(pr, "INFLIGHT_AGE_BOUND_S", 30)
        home = tmp_path / "home"
        resp = await r._dispatch({"op": "send", "to": NAME, "text": "hello", "as": CLAUDE})
        await asyncio.sleep(0.3)  # several times the hold bound: the running turn keeps it in the spool
        assert calls == [] and [m["id"] for m in r.outbox[NAME]["held"]] == [resp["msg_id"]]
        [claimed] = held_spool.claim(home, thread_id=THR)
        assert claimed.msg_id == resp["msg_id"]
        await asyncio.sleep(0.2)
        assert calls == [] and r.outbox[NAME]["held"], "a claimed row is never flushed or steered while the hook holds it"
        held_spool.release(home, [claimed.msg_id])  # the hook answer was not written
        running["now"] = False
        await _until(lambda: len(calls) == 1, limit_s=5.0)  # delivered after all, once the turn ended
        await _stop(r)
        return calls

    assert len(asyncio.run(go())) == 1


def test_a_running_turn_leaves_the_row_to_the_hook_which_settles_it_and_nothing_is_queued(tmp_path, monkeypatch):
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)

    async def go():
        calls = []
        r = _router(_adapter(calls), tmp_path, monkeypatch)

        async def codex_running(peer):
            return True

        r.adapters["codex_running"] = codex_running
        monkeypatch.setattr(pr, "HOLD_BOUND_S", 0.05)
        monkeypatch.setattr(pr, "HOOK_POLL_S", 0.02)
        monkeypatch.setattr(pr, "INFLIGHT_AGE_BOUND_S", 30)
        home = tmp_path / "home"
        resp = await r._dispatch({"op": "send", "to": NAME, "text": "hello", "as": CLAUDE})
        await asyncio.sleep(0.2)
        [claimed] = held_spool.claim(home, thread_id=THR)
        held_spool.settle(home, [claimed.msg_id])
        await _until(lambda: not r.outbox[NAME]["held"], limit_s=5.0)
        await _stop(r)
        return calls, resp["msg_id"]

    calls, _mid = asyncio.run(go())
    assert calls == []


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
