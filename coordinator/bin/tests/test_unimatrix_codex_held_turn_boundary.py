"""A message held behind an unechoed Codex item injects at the first peer turn boundary after it arrives, not at the inflight item's age-out bound."""
import asyncio
import importlib.util
import json
import os
import re
import sys
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

BIN = Path(__file__).resolve().parents[1]
AGE_BOUND_S = 2.0
TURN_S = 0.1
THR = "01a1b6aa-0000-7000-8000-0000000000ef"
NAME = "codex-a"
CLAUDE, CLAUDE_EP = "claude-sender", "/tmp/cc-test/claude-sender.sock"
if str(BIN) not in sys.path:
    sys.path.insert(0, str(BIN))


def _load(filename, name):
    spec = importlib.util.spec_from_file_location(name, BIN / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


pr = _load("unimatrix-peer-router.py", "unimatrix_peer_router_held_turn_boundary")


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
    r = pr.Router([{"name": NAME, "vendor": "codex", "target": THR, "codexPid": 1}],
                  sessions_dir=sessions, state_dir=tmp_path / "state", endpoint_dir=tmp_path,
                  adapters={"codex": adapter})
    monkeypatch.setattr(r, "peer_stale", lambda name: False)

    async def deliver(peer, endpoint, frame):
        return None

    monkeypatch.setattr(r, "_deliver_as_peer", deliver)
    return r


def _send(r, text):
    return r._dispatch({"op": "send", "to": NAME, "text": text, "as": CLAUDE})


async def _until(predicate, limit_s=10.0):
    for _ in range(int(limit_s / 0.01)):
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not reached")


async def _stop(r):
    """Cancel the router's own timers (age watch, bound checks) so the test never waits out a bound."""
    pending = list(r.tasks)
    for task in pending:
        task.cancel()
    await asyncio.gather(*pending, return_exceptions=True)


def _log_lines(r, event):
    path = Path(r.log_path)
    if not path.exists():
        return []
    return [line for line in path.read_text(encoding="utf-8").splitlines() if f" {event} " in line]


def _injected_latency(r, msg_id):
    """latency_s of the INJECTED log line naming `msg_id`; None when the line is absent."""
    for line in _log_lines(r, "INJECTED"):
        if f" {msg_id} " in line:
            return float(re.search(r"latency_s=([0-9.]+)", line).group(1))
    return None


def _held_ids(r):
    return [m["id"] for m in r.outbox[NAME]["held"]]


def _harness(release):
    """Fake Codex peer. Call 1 is the first queued item: it never echoes (its queue slot sits behind other turns)
    while the peer keeps completing a turn every TURN_S and fires `on_turn_boundary` when the router wired one.
    Every later call is a fresh enqueue that the peer consumes at its next turn boundary, echoing then."""
    calls, peers = [], []

    async def adapter(peer, text):
        calls.append(text)
        peers.append(peer)
        if peer["on_queued"] is not None:
            peer["on_queued"]()
        if len(calls) == 1:
            while not release.is_set():
                await asyncio.sleep(TURN_S)
                hook = peer.get("on_turn_boundary")
                if hook is not None:
                    hook()
            return "answer"
        await asyncio.sleep(TURN_S)
        peer["on_echoed"]()
        await release.wait()
        return "answer"

    return adapter, calls, peers


def test_held_message_injects_at_first_turn_boundary_not_at_age_out(tmp_path, monkeypatch):
    """First item never echoes while the peer completes turns; the held id's INJECTED latency_s stays within a few turns, far below the age-out bound, and nothing piles up held."""
    async def go():
        release = asyncio.Event()
        adapter, calls, peers = _harness(release)
        r = _router(adapter, tmp_path, monkeypatch)
        monkeypatch.setattr(pr, "INFLIGHT_AGE_BOUND_S", AGE_BOUND_S)
        monkeypatch.setattr(pr, "HOLD_BOUND_S", AGE_BOUND_S)
        first = asyncio.create_task(_send(r, "first"))
        await _until(lambda: len(calls) == 1)
        second = asyncio.create_task(_send(r, "second"))
        await _until(lambda: _log_lines(r, "HELD"))
        held_id = _held_ids(r)[0]
        window_s = 6 * TURN_S
        await asyncio.sleep(window_s)
        latency = _injected_latency(r, held_id)
        still_held = _held_ids(r)
        release.set()
        await asyncio.gather(first, second, return_exceptions=True)
        await _stop(r)
        return latency, still_held, held_id, window_s, len(calls)

    latency, still_held, held_id, window_s, n_calls = asyncio.run(go())
    assert latency is not None, (
        f"held id {held_id} had no INJECTED line within {window_s:.1f}s of arrival although the peer completed "
        f"turns every {TURN_S}s; it waits for the {AGE_BOUND_S}s age-out (still held: {still_held})")
    assert latency < window_s and held_id not in still_held and n_calls == 2


def test_boundary_from_superseded_item_does_not_supersede_newer_inflight_item(tmp_path, monkeypatch):
    """The old item keeps reporting turn boundaries after its successor is enqueued; the successor stays gating, so a later send is still HELD until the successor echoes."""
    async def go():
        release, echo_second = asyncio.Event(), asyncio.Event()
        calls, peers = [], []

        async def adapter(peer, text):
            calls.append(text)
            peers.append(peer)
            if peer["on_queued"] is not None:
                peer["on_queued"]()
            if len(calls) == 1:
                while not release.is_set():
                    await asyncio.sleep(TURN_S)
                    hook = peer.get("on_turn_boundary")
                    if hook is not None:
                        hook()
                return "answer"
            if len(calls) == 2:
                await echo_second.wait()
            else:
                await asyncio.sleep(TURN_S)
            peer["on_echoed"]()
            await release.wait()
            return "answer"

        r = _router(adapter, tmp_path, monkeypatch)
        monkeypatch.setattr(pr, "INFLIGHT_AGE_BOUND_S", 60.0)
        monkeypatch.setattr(pr, "HOLD_BOUND_S", 60.0)
        first = asyncio.create_task(_send(r, "first"))
        await _until(lambda: len(calls) == 1)
        second = asyncio.create_task(_send(r, "second"))
        await _until(lambda: len(calls) == 2)
        third = asyncio.create_task(_send(r, "third"))
        await _until(lambda: len(_log_lines(r, "HELD")) == 2)
        held_id = _held_ids(r)[0]
        await asyncio.sleep(6 * TURN_S)
        gating = (len(calls), _held_ids(r), r.outbox[NAME]["inflight"] is not None)
        echo_second.set()
        await _until(lambda: _injected_latency(r, held_id) is not None)
        release.set()
        await asyncio.gather(first, second, third, return_exceptions=True)
        await _stop(r)
        return gating, held_id, len(calls)

    (n_calls_gating, still_held, has_inflight), held_id, n_calls = asyncio.run(go())
    assert n_calls_gating == 2 and still_held == [held_id] and has_inflight
    assert n_calls == 3


def _chain_harness(release, echo_third):
    """Calls 1 and 2 never echo and keep completing turns (firing the boundary hook); call 3 echoes once `echo_third` is set."""
    calls, peers = [], []

    async def adapter(peer, text):
        calls.append(text)
        peers.append(peer)
        if peer["on_queued"] is not None:
            peer["on_queued"]()
        if len(calls) <= 2:
            while not release.is_set():
                await asyncio.sleep(TURN_S)
                hook = peer.get("on_turn_boundary")
                if hook is not None:
                    hook()
            return "answer"
        await echo_third.wait()
        peer["on_echoed"]()
        await release.wait()
        return "answer"

    return adapter, calls, peers


async def _build_chain(r, calls):
    """Send first/second/third so each boundary supersedes its predecessor; returns (first_id, second_id) once the third item is inflight."""
    asyncio.create_task(_send(r, "first"))
    await _until(lambda: len(calls) == 1)
    first_id = r.outbox[NAME]["inflight"]["msgs"][0]["id"]
    asyncio.create_task(_send(r, "second"))
    await _until(lambda: len(calls) == 2)
    second_id = r.outbox[NAME]["inflight"]["msgs"][0]["id"]
    asyncio.create_task(_send(r, "third"))
    await _until(lambda: len(calls) == 3)
    return first_id, second_id


def test_superseded_items_count_as_pending_until_echoed(tmp_path, monkeypatch):
    """Unechoed superseded items' messages stay in the pending count until each echoes."""
    async def go():
        release, echo_third = asyncio.Event(), asyncio.Event()
        adapter, calls, peers = _chain_harness(release, echo_third)
        r = _router(adapter, tmp_path, monkeypatch)
        monkeypatch.setattr(pr, "INFLIGHT_AGE_BOUND_S", 60.0)
        monkeypatch.setattr(pr, "HOLD_BOUND_S", 60.0)
        await _build_chain(r, calls)
        seen = [r.codex_pending(NAME)["pending"]]
        echo_third.set()
        await _until(lambda: r.outbox[NAME]["inflight"] is None)
        seen.append(r.codex_pending(NAME)["pending"])
        peers[1]["on_echoed"]()
        seen.append(r.codex_pending(NAME)["pending"])
        peers[0]["on_echoed"]()
        seen.append(r.codex_pending(NAME)["pending"])
        superseded = list(r.outbox[NAME]["superseded"])
        release.set()
        await _stop(r)
        return seen, superseded

    seen, superseded = asyncio.run(go())
    assert seen == [3, 2, 1, 0] and superseded == []


def test_superseded_item_ages_out_then_reconciles_on_late_echo(tmp_path, monkeypatch):
    """A superseded item that never echoes ages out at the bound (pending-aged, no longer parked), and its late echo flips the outcome to LATE."""
    async def go():
        release, echo_third = asyncio.Event(), asyncio.Event()
        adapter, calls, peers = _chain_harness(release, echo_third)
        r = _router(adapter, tmp_path, monkeypatch)
        monkeypatch.setattr(pr, "INFLIGHT_AGE_BOUND_S", 0.6)
        monkeypatch.setattr(pr, "HOLD_BOUND_S", 60.0)
        _first_id, second_id = await _build_chain(r, calls)
        parked_before = [it for it in r.outbox[NAME]["superseded"] if it["msgs"][0]["id"] == second_id]
        await _until(lambda: _log_lines(r, "INFLIGHT-AGED"))
        aged = dict(r.outbox[NAME]["outcomes"])
        parked_after = [it for it in r.outbox[NAME]["superseded"] if it["msgs"][0]["id"] == second_id]
        peers[1]["on_echoed"]()
        late = dict(r.outbox[NAME]["outcomes"])
        late_lines = _log_lines(r, "LATE-ECHO")
        release.set()
        echo_third.set()
        await _stop(r)
        return second_id, len(parked_before), aged, len(parked_after), late, late_lines

    second_id, n_before, aged, n_after, late, late_lines = asyncio.run(go())
    assert n_before == 1 and n_after == 0
    assert aged.get(second_id) == pr.AGED_OUTCOME
    assert late.get(second_id) == pr.LATE_OUTCOME and len(late_lines) == 1


def test_held_message_flushes_when_inflight_item_echoes(tmp_path, monkeypatch):
    """Control: a held id behind an inflight item that echoes at the next boundary injects through the existing echo flush."""
    async def go():
        release = asyncio.Event()
        calls = []

        async def adapter(peer, text):
            calls.append(text)
            if peer["on_queued"] is not None:
                peer["on_queued"]()
            if len(calls) == 1:
                await asyncio.sleep(0.5)
            else:
                await asyncio.sleep(TURN_S)
            peer["on_echoed"]()
            await release.wait()
            return "answer"

        r = _router(adapter, tmp_path, monkeypatch)
        monkeypatch.setattr(pr, "INFLIGHT_AGE_BOUND_S", 60.0)
        first = asyncio.create_task(_send(r, "first"))
        await _until(lambda: len(calls) == 1)
        second = asyncio.create_task(_send(r, "second"))
        await _until(lambda: _log_lines(r, "HELD"))
        held_id = _held_ids(r)[0]
        await _until(lambda: _injected_latency(r, held_id) is not None)
        latency = _injected_latency(r, held_id)
        release.set()
        await asyncio.gather(first, second, return_exceptions=True)
        await _stop(r)
        return latency

    assert asyncio.run(go()) < 5.0


def test_a_message_arriving_after_the_boundary_starts_a_turn_at_hold_time_and_one_before_it_still_waits(tmp_path, monkeypatch):
    """The peer reported one boundary for the unechoed first item and then stayed idle: a message arriving after it is started at once; with no boundary seen it stays held."""
    async def go(boundary):
        release = asyncio.Event()
        calls = []

        async def adapter(peer, text):
            calls.append(text)
            if peer["on_queued"] is not None:
                peer["on_queued"]()
            if len(calls) == 1:
                if boundary:
                    peer["on_turn_boundary"]()
                await release.wait()
                return "answer"
            peer["on_echoed"]()
            await release.wait()
            return "answer"

        (tmp_path / str(boundary)).mkdir()
        r = _router(adapter, tmp_path / str(boundary), monkeypatch)
        monkeypatch.setattr(pr, "INFLIGHT_AGE_BOUND_S", 60.0)
        monkeypatch.setattr(pr, "HOLD_BOUND_S", 60.0)
        first = asyncio.create_task(_send(r, "first"))
        await _until(lambda: len(calls) == 1)
        await asyncio.sleep(0.05)
        second = asyncio.create_task(_send(r, "second"))
        await _until(lambda: _log_lines(r, "HELD"))
        await asyncio.sleep(0.2)
        n_calls, held = len(calls), _held_ids(r)
        release.set()
        await asyncio.gather(first, second, return_exceptions=True)
        await _stop(r)
        return n_calls, held

    assert asyncio.run(go(True)) == (2, [])
    n_calls, held = asyncio.run(go(False))
    assert n_calls == 1 and len(held) == 1
