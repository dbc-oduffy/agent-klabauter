"""Falsifier for the Codex delivery backlog: an idle peer is pushed its held message, a landed id leaves the stale receipts, and receipt words keep waiting, lost and not-forwarded apart.

Contract for the router and receipt rows: stage keys `waiting`, `lost`, `harvested-not-forwarded`; a harvested journal row whose reply was not forwarded carries `forwarded: false`.
"""
import asyncio
import importlib.util
import json
import sys
import time
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]
if str(BIN) not in sys.path:
    sys.path.insert(0, str(BIN))

from _unimatrix import message_status as ms  # noqa: E402


def _load(filename, name):
    spec = importlib.util.spec_from_file_location(name, BIN / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


pr = _load("unimatrix-peer-router.py", "unimatrix_peer_router_idle_push_backlog")
THR_A = "01a1b6aa-0000-7000-8000-0000000000aa"
A, A2 = "codex-a", "codex-a-renamed"
SOCKET, QUEUE = "private-socket", "queue"


class Fake:
    """A Codex adapter. `branch` SOCKET starts a turn for a call that arrives when the thread is idle (echo at once); QUEUE leaves every call queued until `run_turn`.

    `boundary_after_first` fires the peer's turn-boundary callback right after the first call is queued: its turn ended without ever echoing that item."""

    def __init__(self, branch=QUEUE, boundary_after_first=False):
        self.branch, self.boundary_after_first = branch, boundary_after_first
        self.calls, self.queue, self.turns = [], [], []

    async def adapter(self, peer, text):
        first = not self.calls
        self.calls.append(text)
        if not first and self.branch == SOCKET:
            if peer["on_queued"] is not None:
                peer["on_queued"]()
            peer["on_echoed"]()
            return "idle-reply"
        started = asyncio.get_running_loop().create_future()
        self.queue.append((text, started))
        if peer.get("on_client_id") is not None:
            peer["on_client_id"](f"cid-{len(self.calls)}")
        if peer["on_queued"] is not None:
            peer["on_queued"]()
        if first and self.boundary_after_first:
            peer["on_turn_boundary"]()
        await started
        peer["on_echoed"]()
        return "reply"

    async def steer(self, peer, text):
        return None

    async def run_turn(self):
        text, started = self.queue.pop(0)
        self.turns.append(text)
        started.set_result(None)
        await _spin()


async def _spin(n=40):
    for _ in range(n):
        await asyncio.sleep(0)


async def _until(pred, timeout=10.0):
    end = time.time() + timeout
    while not pred():
        assert time.time() < end, "condition not reached"
        await asyncio.sleep(0.01)


async def _inflight(r):
    await _until(lambda: r.outbox.get(A) and r.outbox[A]["inflight"] is not None)


async def _drain(r):
    for t in list(r.tasks):
        t.cancel()
    await asyncio.gather(*r.tasks, return_exceptions=True)


def _router(fake, tmp_path, monkeypatch, *, tui=False, extra=()):
    monkeypatch.setattr(pr, "codex_thread_metadata", lambda home, targets=None: {THR_A: {}})
    monkeypatch.setattr(pr, "codex_is_sendable_root", lambda row: True)
    row = {"name": A, "vendor": "codex", "target": THR_A, "codexPid": 1, **({"tui": True} if tui else {})}
    r = pr.Router([row, *extra], sessions_dir=tmp_path, state_dir=tmp_path, endpoint_dir=tmp_path,
                  adapters={"codex": fake.adapter, "codex_steer": fake.steer})
    monkeypatch.setattr(r, "peer_stale", lambda name: False)
    return r


def _send(r, text, sender="g-em", to=A):
    return r._dispatch({"op": "send", "to": to, "text": text, "as": sender})


def _bogus(r, sender, **extra):
    return r._dispatch({"op": "send", "to": "nobody", "text": "x", "as": sender, **extra})


def _log(tmp_path):
    return (tmp_path / "unimatrix-peer-router.log").read_text(encoding="utf-8")


@pytest.mark.parametrize("branch", [SOCKET, QUEUE])
def test_a_held_message_for_an_idle_tui_peer_reaches_the_adapter_with_no_send_from_the_peer(tmp_path, monkeypatch, branch):
    async def go():
        monkeypatch.setattr(pr, "HOLD_BOUND_S", 300)
        monkeypatch.setattr(pr, "INFLIGHT_AGE_BOUND_S", 300)
        fake = Fake(branch=branch, boundary_after_first=True)
        r = _router(fake, tmp_path, monkeypatch, tui=True)
        first = asyncio.create_task(_send(r, "one"))
        await _inflight(r)
        await _until(lambda: fake.calls)
        await asyncio.sleep(0.05)  # the peer's turn boundary for the unechoed "one" has been seen
        second = await _send(r, "two")
        assert second["ok"] is True
        await _until(lambda: len(fake.calls) == 2, timeout=2.0)
        assert "two" in fake.calls[1]
        assert "HANDED-ON-SEND" not in _log(tmp_path)
        first.cancel()
        await _drain(r)

    asyncio.run(go())


def test_a_send_under_another_name_bound_to_the_box_hands_its_held_messages(tmp_path, monkeypatch):
    async def go():
        fake = Fake()
        renamed = {"name": A2, "vendor": "codex", "target": THR_A, "codexPid": 1}
        r = _router(fake, tmp_path, monkeypatch, extra=[renamed])
        r.superseded[A] = A2  # the same thread's face now answers as A2; the held box is still A's
        first = asyncio.create_task(_send(r, "one"))
        await _inflight(r)
        held = await _send(r, "two")
        assert held["ok"] and held["held"] is True
        [msg] = r.outbox[A]["held"]
        resp = await _bogus(r, "session-name", as_target=THR_A)
        assert resp["held_for_you_ids"] == [msg["id"]] and "two" in resp["held_for_you"]
        assert f"HANDED-ON-SEND {A} {msg['id']}" in _log(tmp_path)
        await fake.run_turn()
        await first
        await _drain(r)

    asyncio.run(go())


async def _aged(r, fake, tmp_path):
    first = asyncio.create_task(_send(r, "one"))
    await _inflight(r)
    await _send(r, "two")
    await _until(lambda: "INFLIGHT-AGED" in _log(tmp_path) and len(fake.queue) == 2)
    return first


def test_an_aged_id_that_is_later_injected_leaves_the_undelivered_and_late_records(tmp_path, monkeypatch):
    async def go():
        monkeypatch.setattr(pr, "INFLIGHT_AGE_BOUND_S", 0.05)
        fake = Fake()
        r = _router(fake, tmp_path, monkeypatch)
        first = await _aged(r, fake, tmp_path)
        [aged_id] = r.outbox[A]["outcomes"]
        await fake.run_turn()  # the aged item's native enqueue lands: LATE-ECHO, then INJECTED
        await first
        assert "LATE-ECHO" in _log(tmp_path)
        assert aged_id not in (await _bogus(r, "g-em")).get("undelivered", {})
        pending = r.codex_pending(A)
        assert aged_id not in pending.get("outcomes", {}) and aged_id not in pending.get("late_latency_s", {})
        await _drain(r)

    asyncio.run(go())


def test_an_aged_id_that_is_later_handed_on_send_leaves_the_undelivered_and_aged_records(tmp_path, monkeypatch):
    async def go():
        monkeypatch.setattr(pr, "INFLIGHT_AGE_BOUND_S", 0.05)
        fake = Fake()
        r = _router(fake, tmp_path, monkeypatch)
        first = await _aged(r, fake, tmp_path)
        [aged_id] = r.outbox[A]["outcomes"]
        refused = await r._dispatch({"op": "resend", "id": aged_id, "from": "g-em"})
        assert refused["ok"] is False and "still pending" in refused["error"]  # its text is kept: a resend would duplicate it

        async def withdraw(peer, ids, since=None, timeout=1.0):
            return {i: "withdrawn" for i in ids if i == "cid-1"}

        r.adapters["codex_withdraw"] = withdraw  # the aged item's native copy comes off the queue, so the send can hand its text on
        resp = await _bogus(r, A)
        assert aged_id in resp["held_for_you_ids"]
        assert f"HANDED-ON-SEND {A} {aged_id}" in _log(tmp_path)
        assert aged_id not in (await _bogus(r, "g-em")).get("undelivered", {})
        assert r.undelivered[aged_id]["landed"] is True
        assert aged_id not in r.codex_pending(A).get("outcomes", {})
        first.cancel()
        await _drain(r)

    asyncio.run(go())


@pytest.fixture
def home(tmp_path, monkeypatch):
    settings = tmp_path / "settings"
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings))
    return settings


def _journal(home, rows):
    path = ms.codex_outcomes_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps({"at": 1, "peer": A, "msg_id": "m1", **row}) + "\n" for row in rows))


def test_a_harvested_row_that_was_not_forwarded_is_never_described_as_replied(home):
    _journal(home, [{"event": "injected"}, {"event": "harvested", "forwarded": False}])
    got = ms.lookup("m1", home)
    assert got["state"] != "replied"
    words = ms.describe(got)
    assert "replied" not in words and "not forwarded" in words
    assert ms.codex_stage(got["detail"]) == "harvested-not-forwarded"
    assert "harvested-not-forwarded" in ms.CODEX_STAGE_WORDS


def test_a_forwarded_or_unmarked_harvested_row_still_reads_replied(home):
    for row in ({"event": "harvested", "forwarded": True}, {"event": "harvested"}):
        _journal(home, [row])
        assert ms.lookup("m1", home)["state"] == "replied"


@pytest.mark.parametrize("row", [{"event": "enqueued"}, {"event": "held"}, {"event": "held", "outcome": "inflight-aged"}])
def test_a_held_enqueued_or_aged_id_is_worded_as_waiting_for_the_peers_turn_never_lost(home, row):
    _journal(home, [row])
    words = ms.describe(ms.lookup("m1", home))
    assert f"waiting for {A}'s next turn" in words
    assert "lost" not in words


@pytest.mark.parametrize("row", [{"event": "failed"}, {"event": "failed", "outcome": ms.HELD_EXPIRED_RESTART}])
def test_a_failed_or_expired_id_is_the_only_one_worded_as_lost(home, row):
    _journal(home, [row])
    words = ms.describe(ms.lookup("m1", home))
    assert "lost" in words and "waiting for" not in words


class _Codex:
    """Stands in for the Codex module: `reconcile_native` reports `remaining` (or raises `error`)."""

    QUEUE_FULL_TTL_S = 60

    def __init__(self, remaining=0, error=None):
        self.remaining, self.error, self.reconciles = remaining, error, 0

    async def reconcile_native(self, endpoint, target):
        self.reconciles += 1
        if self.error:
            raise self.error
        return {"remaining": self.remaining}


def _reconciling(tmp_path, monkeypatch, codex):
    r = _router(Fake(), tmp_path, monkeypatch)
    monkeypatch.setattr(r, "_note_queue_full", lambda peer, reply: None)
    real = pr._sibling
    monkeypatch.setattr(pr, "_sibling", lambda f, n: codex if f == "unimatrix-peer-codex.py" else real(f, n))
    sends = []

    async def resend():
        sends.append(1)
        return "sent"

    return r, resend, sends


FULL = "not handed off: queue-full (3)"


def _reconcile(r, resend, reply=FULL):
    return asyncio.run(r._reconcile_queue_full(A, reply, resend, lambda codex: "endpoint"))


def test_a_reconcile_that_frees_room_resends_once_and_returns_the_resend(tmp_path, monkeypatch):
    codex = _Codex(remaining=1)
    r, resend, sends = _reconciling(tmp_path, monkeypatch, codex)
    assert _reconcile(r, resend) == "sent"
    assert codex.reconciles == 1 and sends == [1]


def test_a_reconcile_that_frees_nothing_keeps_the_refusal_and_does_not_resend(tmp_path, monkeypatch):
    codex = _Codex(remaining=3)
    r, resend, sends = _reconciling(tmp_path, monkeypatch, codex)
    assert _reconcile(r, resend) == FULL
    assert sends == []


def test_a_reconcile_error_keeps_the_refusal_and_does_not_resend(tmp_path, monkeypatch):
    codex = _Codex(error=RuntimeError("boom"))
    r, resend, sends = _reconciling(tmp_path, monkeypatch, codex)
    assert _reconcile(r, resend) == FULL
    assert sends == []


def test_a_second_refusal_within_the_ttl_is_not_reconciled_again(tmp_path, monkeypatch):
    codex = _Codex(remaining=3)
    r, resend, sends = _reconciling(tmp_path, monkeypatch, codex)
    _reconcile(r, resend)
    assert _reconcile(r, resend) == FULL
    assert codex.reconciles == 1 and sends == []


def test_a_reply_that_is_not_queue_full_is_returned_untouched(tmp_path, monkeypatch):
    codex = _Codex(remaining=0)
    r, resend, sends = _reconciling(tmp_path, monkeypatch, codex)
    assert _reconcile(r, resend, "ok") == "ok"
    assert codex.reconciles == 0 and sends == []
