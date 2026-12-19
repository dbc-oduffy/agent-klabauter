"""A message held for a Codex TUI peer survives a router restart: delivered at the new router's first turn boundary, never expired, and a stale `.hooked` row no live router owns is reaped at startup."""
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
THR = "01a1b6aa-0000-7000-8000-0000000000ef"
NAME = "codex-a"
CLAUDE, CLAUDE_EP = "claude-sender", "/tmp/cc-test/claude-sender.sock"
EXPIRED = "held-expired-router-restart"
TURN_S = 0.05
if str(BIN) not in sys.path:
    sys.path.insert(0, str(BIN))


def _load(filename, name):
    spec = importlib.util.spec_from_file_location(name, BIN / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


pr = _load("unimatrix-peer-router.py", "unimatrix_peer_router_held_restart")
message_status = pr._core_module("message_status")
journal = pr._core_module("journal")


def _spool_module():
    from coordinator_core.agent_pipe import codex_held_spool
    return codex_held_spool


def _state(tmp_path) -> Path:
    """The router state dir: `<home>/unimatrix/router`, so the hook-side claim and the router share one held-spool."""
    return tmp_path / "home" / "unimatrix" / "router"


def _build(tmp_path, monkeypatch, adapter, extra=None):
    """A Router over `tmp_path`; building a second one on the same `tmp_path` is a restart. Startup reconcile has run on return."""
    home = tmp_path / "home"
    state = _state(tmp_path)
    state.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    monkeypatch.setattr(pr, "codex_thread_metadata", lambda h, targets=None: {THR: {}})
    monkeypatch.setattr(pr, "codex_is_sendable_root", lambda row: True)
    monkeypatch.setattr(pr._transport(), "endpoint_exists", lambda ep: True)
    sessions = tmp_path / "sessions"
    sessions.mkdir(exist_ok=True)
    (sessions / "claude.json").write_text(json.dumps(
        {"pid": os.getpid(), "name": CLAUDE, "messagingSocketPath": CLAUDE_EP, "sessionId": "claude-sid",
         "startedAt": int(time.time() * 1000)}), encoding="utf-8")
    r = pr.Router([{"name": NAME, "vendor": "codex", "target": THR, "codexPid": 1}],
                  sessions_dir=sessions, state_dir=state, endpoint_dir=tmp_path, adapters={"codex": adapter, **(extra or {})})
    monkeypatch.setattr(r, "peer_stale", lambda name: False)

    async def deliver(peer, endpoint, frame):
        return None

    monkeypatch.setattr(r, "_deliver_as_peer", deliver)
    reconcile = getattr(r, "_reconcile_held_backlog", None)
    if reconcile is not None and not any((box.get("orphans") for box in r.outbox.values())):
        reconcile()
    return r


def _spool(tmp_path) -> Path:
    return _state(tmp_path) / "held-spool"


def _journal_rows():
    path = message_status.codex_outcomes_path()
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _rows_for(mid):
    return [r for r in _journal_rows() if r.get("msg_id") == mid]


def _stalling_adapter(calls, gate):
    """Fake Codex peer: the first item queues then waits on `gate`; every later item queues and never echoes, as if the router died mid-flush."""
    async def adapter(peer, text):
        calls.append(text)
        if peer["on_queued"] is not None:
            peer["on_queued"]()
        if len(calls) == 1:
            await gate.wait()
        else:
            if peer.get("on_client_id") is not None:
                peer["on_client_id"](f"cid-{len(calls)}")
            await asyncio.Event().wait()
        peer["on_echoed"]()
        return "answer"

    return adapter


def _turn_adapter(calls):
    """Fake Codex peer: each item completes a turn (the boundary hook fires) before it echoes."""
    async def adapter(peer, text):
        calls.append(text)
        if peer["on_queued"] is not None:
            peer["on_queued"]()
        hook = peer.get("on_turn_boundary")
        if hook is not None:
            hook()
        await asyncio.sleep(TURN_S)
        peer["on_echoed"]()
        return "answer"

    return adapter


async def _settle(r):
    await asyncio.sleep(TURN_S * 6)
    await r._journal_flush()


async def _stop(r):
    """Cancel the router's own timers and tasks so the test never waits out a bound."""
    pending = list(r.tasks)
    for task in pending:
        task.cancel()
    await asyncio.gather(*pending, return_exceptions=True)


async def _inflight_router(tmp_path, monkeypatch):
    """A router with one unechoed inflight item; returns (router, calls, first-turn task)."""
    calls = []
    gate = asyncio.Event()
    r = _build(tmp_path, monkeypatch, _stalling_adapter(calls, gate))
    first = asyncio.ensure_future(r.turn(NAME, f"[{CLAUDE}] first"))
    await asyncio.sleep(TURN_S * 2)
    assert r.outbox[NAME]["inflight"] is not None, "the first item must be inflight for the next send to be held"
    return r, calls, first


def _held_ids(r):
    return [m["id"] for m in r.outbox[NAME]["held"]]


def test_flush_then_restart_delivers_the_held_text_and_never_expires_it(tmp_path, monkeypatch):
    """A message held behind an inflight item, flushed, then orphaned by a router restart is withdrawn from the native queue by the new router and offered again, and never journalled held-expired-router-restart."""
    monkeypatch.setattr(pr, "HOOK_POLL_S", 0.02)
    withdrawn = []

    async def withdraw(peer, ids, since=None, timeout=1.0):
        withdrawn.extend(ids)
        return {i: "withdrawn" for i in ids}

    async def go():
        r, calls, first = await _inflight_router(tmp_path, monkeypatch)
        text = f"[{CLAUDE}] held across restart"
        reply = await r.turn(NAME, text)
        held = _held_ids(r)
        assert len(held) == 1, f"the second send must be HELD through the real send path, got reply {reply!r}"
        mid = held[0]
        r._flush_held(NAME, at_boundary=True)
        await asyncio.sleep(TURN_S * 2)
        assert r.outbox[NAME]["held"] == [] and any("held across restart" in c for c in calls)
        await r._journal_flush()
        await _stop(r)
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)
        second_calls = []
        r2 = _build(tmp_path, monkeypatch, _turn_adapter(second_calls), {"codex_withdraw": withdraw})
        await r2.turn(NAME, f"[{CLAUDE}] ping")
        await _settle(r2)
        await _settle(r2)
        out = (mid, list(second_calls), _rows_for(mid))
        await _stop(r2)
        return out

    mid, second_calls, rows = asyncio.run(go())
    assert not [r for r in rows if r.get("outcome") == EXPIRED], f"the held text was lost to a restart: {rows}"
    assert withdrawn == ["cid-2"], "the native copy is withdrawn before the text is offered again"
    assert any("held across restart" in c for c in second_calls), f"the restarted router never delivered the held text: {second_calls}"


def test_a_restart_keeps_an_aged_row_returns_a_handed_row_and_never_repeats_a_notice(tmp_path, monkeypatch):
    """An aged `.flushed` row waits for its native withdrawal, a `.handed` row is offered again, and a row already reported to its sender is not reported again."""
    async def go():
        monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))
        spool = _spool(tmp_path)
        spool.mkdir(parents=True, exist_ok=True)
        now = time.time()
        seeded = {"aaaa": (".flushed", {"client_message_id": "cid-a", "reported_at": now}), "bbbb": (".handed", {})}
        for mid, (suffix, extra) in seeded.items():
            (spool / f"{mid}{suffix}").write_text(json.dumps(
                {"peer": NAME, "thread_id": THR, "id": mid, "sender": CLAUDE, "received": now - 5000, "text": f"text-{mid}", **extra}),
                encoding="utf-8")
            journal.append(message_status.codex_outcomes_path(), {
                "at": now - 5000, "peer": NAME, "msg_id": mid, "event": "held", **({"outcome": pr.AGED_OUTCOME} if mid == "aaaa" else {})})
        asked = []

        async def withdraw(peer, ids, since=None, timeout=1.0):
            asked.extend(ids)
            return {i: "unknown" for i in ids}

        r = _build(tmp_path, monkeypatch, _turn_adapter([]), {"codex_withdraw": withdraw})
        notices = []

        async def dispatch(req):
            notices.append(req)
            return {"ok": True}

        r._dispatch = dispatch
        r._drain_orphans(NAME)
        box = r.outbox[NAME]
        assert [m["id"] for m in box["held"]] == ["bbbb"] and (spool / "bbbb.json").exists() and not (spool / "bbbb.handed").exists()
        [item] = box["aged"]
        assert item["client_message_id"] == "cid-a" and item["msgs"][0]["reported_at"] == now and (spool / "aaaa.flushed").exists()
        await r._notify_unread(NAME)
        assert [n["text"].split()[4] for n in notices] == ["bbbb"]  # aaaa was reported before the restart
        await r._reclaim_items(NAME, [item])
        assert asked == ["cid-a"] and box["aged"] == [item] and (spool / "aaaa.flushed").exists()  # unknown: the row stays, the native copy is the offer
        await _stop(r)

    asyncio.run(go())


def test_the_prune_never_drops_the_row_of_a_still_held_id(tmp_path, monkeypatch):
    """Holding more than UNDELIVERED_BOUND*8 messages keeps every still-held id's spool row on disk."""
    total = pr.UNDELIVERED_BOUND * 8 + 5

    async def go():
        r, _calls, first = await _inflight_router(tmp_path, monkeypatch)
        for i in range(total):
            await r.turn(NAME, f"[{CLAUDE}] bulk {i}")
        held = _held_ids(r)
        on_disk = {p.stem for p in _spool(tmp_path).glob("*.json")}
        await _stop(r)
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)
        return held, on_disk

    held, on_disk = asyncio.run(go())
    assert len(held) == total, f"every send must be held, got {len(held)}"
    missing = [i for i in held if i not in on_disk]
    assert not missing, f"{len(missing)} still-held ids lost their spool row to the prune"


def test_a_stale_hooked_row_no_live_box_holds_is_reaped_at_startup(tmp_path, monkeypatch):
    """A row the hook claimed under a router that then died, older than INFLIGHT_AGE_BOUND_S, is gone after the next router starts, and its held id is journalled delivered-hook."""
    spool = _spool_module()

    async def go():
        r, _calls, first = await _inflight_router(tmp_path, monkeypatch)
        await r.turn(NAME, f"[{CLAUDE}] claimed by the hook")
        mid = _held_ids(r)[0]
        claimed = spool.claim(tmp_path / "home", peer=NAME)
        assert [c.msg_id for c in claimed] == [mid]
        assert spool.settle(tmp_path / "home", [mid]) == [mid]
        hooked = _spool(tmp_path) / f"{mid}.hooked"
        assert hooked.exists()
        old = time.time() - pr.INFLIGHT_AGE_BOUND_S - 60
        os.utime(hooked, (old, old))
        monkeypatch.setattr(r, "_take_hooked", lambda peer, box: False)  # the first router is dead: it reaps nothing while its tasks unwind
        await _stop(r)
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)
        r2 = _build(tmp_path, monkeypatch, _turn_adapter([]))
        await _settle(r2)
        out = (mid, hooked.exists(), _rows_for(mid))
        await _stop(r2)
        return out

    mid, still_there, rows = asyncio.run(go())
    assert not still_there, "the stale .hooked row survived startup"
    assert rows[-1]["event"] == "delivered-hook", f"the hooked id must close as delivered-hook, got {rows}"


def test_the_hook_cannot_claim_a_flushed_message(tmp_path, monkeypatch):
    """After the flush and before any terminal event, the hook claim for the peer returns no record for the flushed id."""
    spool = _spool_module()

    async def go():
        r, _calls, first = await _inflight_router(tmp_path, monkeypatch)
        await r.turn(NAME, f"[{CLAUDE}] flushed to the native queue")
        mid = _held_ids(r)[0]
        r._flush_held(NAME, at_boundary=True)
        await asyncio.sleep(TURN_S * 2)
        claimed = spool.claim(tmp_path / "home", peer=NAME)
        await _stop(r)
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)
        return mid, claimed

    mid, claimed = asyncio.run(go())
    assert mid not in [c.msg_id for c in claimed], "the hook claimed a message the native queue already owns"
