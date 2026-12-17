"""A mid-turn Codex TUI session drains an unechoed inflight item plus its held mail at its next tool call, and a hold that outlives its deliver_by is reported to its sender."""
import asyncio
import importlib.util
import time
from pathlib import Path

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


def test_mid_turn_drain_hands_the_unechoed_inflight_item_and_the_held_one_once(tmp_path, monkeypatch):
    async def go():
        r, queued = _router(tmp_path, monkeypatch)
        events = []
        real = r._journal_codex

        def spy(peer, ids, event, detail=None):
            events.append((event, list(ids), detail))
            return real(peer, ids, event, detail)

        r._journal_codex = spy
        first = asyncio.create_task(r.turn(NAME, _msg("message-A")))
        await _inflight(r)
        box = r.outbox[NAME]
        item = box["inflight"]
        assert item is not None and not item["echoed"]
        held_reply = await r.turn(NAME, _msg("message-B"))
        assert held_reply == pr.HELD_REPLY and len(box["held"]) == 1

        resp = await r._dispatch({"op": "drain", "session_id": THR})
        assert resp.get("ok") is True, resp
        assert resp["peer"] == NAME
        assert "message-A" in resp["text"] and "message-B" in resp["text"]
        assert resp["text"].count("message-A") == 1 and resp["text"].count("message-B") == 1
        assert len(resp["ids"]) == 2

        again = await r._dispatch({"op": "drain", "session_id": THR})
        assert again.get("ok") is True and again["ids"] == [], again

        r._on_echo(NAME, item)
        assert any("late-duplicate" in repr(e) for e in events), events
        assert queued and len(queued) == 1
        await _cancel_tasks(r)
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)

    asyncio.run(go())


def test_a_hold_past_its_deliver_by_is_reported_to_its_sender_as_hold_overdue(tmp_path, monkeypatch):
    async def go():
        r, _queued = _router(tmp_path, monkeypatch)
        first = asyncio.create_task(r.turn(NAME, _msg("message-A")))
        await _inflight(r)
        box = r.outbox[NAME]
        held_reply = await r.turn(NAME, _msg("message-B"))
        assert held_reply == pr.HELD_REPLY
        [b] = box["held"]
        b["deliver_by"] = time.time() - 1.0
        await _cancel_tasks(r)  # the scheduled bound check would otherwise race this explicit one
        await r._bound_check(NAME, b)
        assert b in box["held"]

        resp = await r._dispatch({"op": "send", "to": NAME, "text": "ping", "as": SENDER})
        assert resp["undelivered"][b["id"]]["outcome"] == "hold-overdue", resp
        assert b in box["held"]
        await _cancel_tasks(r)
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)

    asyncio.run(go())
