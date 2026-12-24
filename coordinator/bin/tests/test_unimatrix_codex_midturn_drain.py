"""A mid-turn Codex TUI session drains an unechoed inflight item plus its held mail at its next tool call, and a hold that outlives its deliver_by is reported to its sender."""
import asyncio
import importlib.util
import sys
import tempfile
import time
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]


def _load(filename, name):
    spec = importlib.util.spec_from_file_location(name, BIN / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


pr = _load("unimatrix-peer-router.py", "unimatrix_peer_router_midturn_drain")
THR = "01a1b6aa-0000-7000-8000-0000000000dd"
NAME = "codex-a"
SENDER = "grok-b"


async def _until(pred, timeout=10.0):
    end = time.time() + timeout
    while not pred():
        assert time.time() < end, "condition not reached"
        await asyncio.sleep(0.01)


async def _inflight(r):
    await _until(lambda: (r.outbox.get(NAME) or {}).get("inflight") is not None)


async def _cancel_tasks(r):
    for t in list(r.tasks):
        t.cancel()
    await asyncio.gather(*r.tasks, return_exceptions=True)


def _router(tmp_path, monkeypatch):
    """A Router with one TUI Codex peer whose adapter enqueues and never echoes (the turn is long-running)."""
    queued = []

    async def adapter(peer, text):
        started = asyncio.get_running_loop().create_future()
        queued.append((text, started))
        if peer["on_queued"] is not None:
            peer["on_queued"]()
        await started
        peer["on_echoed"]()
        return "reply"

    monkeypatch.setattr(pr, "codex_thread_metadata", lambda home, targets=None: {THR: {}})
    monkeypatch.setattr(pr, "codex_is_sendable_root", lambda row: True)
    r = pr.Router([{"name": NAME, "vendor": "codex", "target": THR, "codexPid": 1}],
                  sessions_dir=tmp_path, state_dir=tmp_path, endpoint_dir=tmp_path, adapters={"codex": adapter})
    monkeypatch.setattr(r, "peer_stale", lambda name: False)
    r.peers[NAME]["tui"] = True
    return r, queued


def _msg(text):
    return f"[{SENDER}] {text}"


async def _queued_natively(r, client_id="q-1"):
    """message-A in Codex's native queue, unechoed (the TUI held it for the hook, then it was flushed), and message-B held."""
    first = await r.turn(NAME, _msg("message-A"))
    assert first == pr.HELD_REPLY
    r._flush_held(NAME, at_boundary=True)
    await _inflight(r)
    item = r.outbox[NAME]["inflight"]
    if client_id:
        r._stamp_client_id(item, client_id)
    assert await r.turn(NAME, _msg("message-B")) == pr.HELD_REPLY
    assert not item["echoed"] and len(r.outbox[NAME]["held"]) == 1
    return item


def _drain_router(tmp_path, monkeypatch):
    r, queued = _router(tmp_path, monkeypatch)
    withdrawn = []

    async def withdraw(peer, ids, *, since, timeout):
        withdrawn.extend(ids)
        return {i: "withdrawn" for i in ids}

    r.adapters["codex_withdraw"] = withdraw
    return r, queued, withdrawn


def test_mid_turn_drain_hands_the_unechoed_inflight_item_and_the_held_one_once(tmp_path, monkeypatch):
    async def go():
        r, queued, withdrawn = _drain_router(tmp_path, monkeypatch)
        item = await _queued_natively(r)

        resp = await r._dispatch({"op": "drain", "session_id": THR})
        assert resp.get("ok") is True, resp
        assert resp["peer"] == NAME and withdrawn == ["q-1"]
        assert resp["text"].count("message-A") == 1 and resp["text"].count("message-B") == 1
        assert resp["text"].index("message-A") < resp["text"].index("message-B")
        assert len(resp["ids"]) == 2

        again = await r._dispatch({"op": "drain", "session_id": THR})
        assert again.get("ok") is True and again["ids"] == [], again
        send = await r._dispatch({"op": "send", "to": NAME, "text": "ping", "as": NAME, "as_target": THR})
        assert "message-A" not in send.get("held_for_you", ""), send
        r._on_echo(NAME, item)  # a withdrawn item's echo is not a second delivery
        assert len(queued) == 1
        await _cancel_tasks(r)

    asyncio.run(go())


def test_drain_leaves_an_item_it_cannot_withdraw_in_the_native_queue(tmp_path, monkeypatch):
    async def go():
        r, _queued, _withdrawn = _drain_router(tmp_path, monkeypatch)
        item = await _queued_natively(r, client_id=None)
        resp = await r._dispatch({"op": "drain", "session_id": THR})
        assert "message-A" not in resp["text"] and "message-B" in resp["text"], resp
        assert r.outbox[NAME]["inflight"] is item
        assert (await r._dispatch({"op": "drain", "session_id": "01a1-unknown"}))["ok"] is False
        await _cancel_tasks(r)

    asyncio.run(go())


def test_an_unwritten_drain_reply_releases_its_claims(tmp_path, monkeypatch):
    async def go():
        r, _queued, _withdrawn = _drain_router(tmp_path, monkeypatch)
        await _queued_natively(r)
        resp = await r._dispatch({"op": "drain", "session_id": THR})
        r._reply_unwritten(resp)
        again = await r._dispatch({"op": "drain", "session_id": THR})
        assert again["ids"] == resp["ids"], again
        await _cancel_tasks(r)

    asyncio.run(go())


@pytest.mark.skipif(sys.platform == "win32", reason="the stand-in router listens on a unix socket")
def test_the_hook_asks_the_router_for_a_natively_queued_message_and_settles_its_claim(tmp_path, monkeypatch):
    hook = _load("unimatrix-codex-held-drain.py", "unimatrix_codex_held_drain_midturn")
    spool = hook._spool_module()
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    home = tmp_path / "home"
    state = spool.spool_dir(home).parent
    state.mkdir(parents=True)

    async def go():
        r, _queued, _withdrawn = _drain_router(state, monkeypatch)
        await _queued_natively(r)
        with tempfile.TemporaryDirectory(dir="/tmp") as short:  # external-constraint: AF_UNIX path length
            r.ctl = f"{short}/ctl.sock"
            server = await asyncio.start_unix_server(r._on_ctl, r.ctl)
            for item in r._unread_items(r.outbox[NAME]):
                for m in item["msgs"]:
                    r._stamp_row(m["id"], ctl=r.ctl)
            text, ids = await asyncio.to_thread(hook.drain, {"session_id": THR}, home, spool)
            assert "message-A" in text and "message-B" in text and len(ids) == 2, text
            assert sorted(p.suffix for p in spool.spool_dir(home).iterdir()) == [".hooked", ".hooked"]
            r._take_hooked(NAME, r.outbox[NAME])
            assert r.outbox[NAME]["held"] == []
            assert await asyncio.to_thread(hook.drain, {"session_id": THR}, home, spool) == ("", [])
            server.close()
        await _cancel_tasks(r)

    asyncio.run(go())


def test_a_hold_with_no_steer_says_it_delivers_next_turn_and_promises_no_bound():
    send = _load("unimatrix-send.py", "unimatrix_send_midturn_held_line")
    line = send.held_line(NAME, {"pending": 1, "steer_skipped": "tui-held"})
    assert "delivers at next turn (tui-held)" in line, line
    assert "inflight bound" not in line, line


def test_a_hold_past_its_deliver_by_is_reported_to_its_sender_as_hold_overdue(tmp_path, monkeypatch):
    async def go():
        r, _queued = _router(tmp_path, monkeypatch)
        r.peers[NAME]["tui"] = False  # an idle TUI peer holds its first message; a non-TUI one has it inflight

        async def refuse_steer(peer, text):
            return None

        r.adapters["codex_steer"] = refuse_steer
        first = asyncio.create_task(r.turn(NAME, _msg("message-A")))
        await _inflight(r)
        box = r.outbox[NAME]
        held_reply = await r.turn(NAME, _msg("message-B"))
        assert held_reply == pr.HELD_REPLY
        [b] = box["held"]
        assert b["id"] not in r.undelivered  # inside the bound nothing is reported
        b["deliver_by"] = time.time() - 1.0
        await _cancel_tasks(r)  # the scheduled bound check would otherwise race this explicit one
        await r._bound_check(NAME, b)
        assert b in box["held"]

        resp = await r._dispatch({"op": "send", "to": NAME, "text": "ping", "as": SENDER})
        assert resp["undelivered"][b["id"]]["outcome"] == "hold-overdue", resp
        assert b in box["held"]
        refused = await r._dispatch({"op": "resend", "id": b["id"], "from": SENDER, "as": "cli"})
        assert refused["ok"] is False and "still pending" in refused["error"], refused
        footer = _load("unimatrix-send.py", "unimatrix_send_midturn_drain").footer_lines(resp)
        assert any(line.startswith(f"still held for {NAME} past deliver_by: {b['id']}") for line in footer), footer
        assert not any("--resend" in line for line in footer), footer

        await r._bound_check(NAME, b)
        again = await r._dispatch({"op": "send", "to": NAME, "text": "ping-2", "as": SENDER})
        assert b["id"] not in again.get("undelivered", {}), again
        await _cancel_tasks(r)
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)

    asyncio.run(go())
