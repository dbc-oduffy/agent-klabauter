"""A Codex peer's messages already handed to it (echoed, harvested, flushed) are never counted pending or reported not yet read."""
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


pr = _load("unimatrix-peer-router.py", "unimatrix_peer_router_receipts")
send = _load("unimatrix-send.py", "unimatrix_send_receipts")
THR = "01a1b6aa-0000-7000-8000-0000000000dd"
NAME = "codex-receipt-a"


class SilentEchoFake:
    """A Codex adapter whose turn returns a reply without ever firing the echo callback."""

    def __init__(self):
        self.queue = []

    async def adapter(self, peer, text):
        gate = asyncio.get_running_loop().create_future()
        self.queue.append(gate)
        if peer["on_queued"] is not None:
            peer["on_queued"]()
        await gate
        return "substantive reply"

    async def finish_turn(self):
        self.queue.pop(0).set_result(None)
        await _spin()


async def _spin(n=60):
    for _ in range(n):
        await asyncio.sleep(0)


async def _until(pred, timeout=10.0):
    end = time.time() + timeout
    while not pred():
        assert time.time() < end, "condition not reached"
        await asyncio.sleep(0.01)


def _router(fake, tmp_path, monkeypatch):
    monkeypatch.setattr(pr, "codex_thread_metadata", lambda home, targets=None: {THR: {}})
    monkeypatch.setattr(pr, "codex_is_sendable_root", lambda row: True)
    r = pr.Router([{"name": NAME, "vendor": "codex", "target": THR, "codexPid": 1}],
                  sessions_dir=tmp_path, state_dir=tmp_path, endpoint_dir=tmp_path, adapters={"codex": fake.adapter})
    monkeypatch.setattr(r, "peer_stale", lambda name: False)
    return r


def _send(r, text, sender="g-em"):
    return r._dispatch({"op": "send", "to": NAME, "text": text, "as": sender})


def test_a_harvested_item_whose_echo_never_fired_stops_counting_as_pending(tmp_path, monkeypatch):
    async def go():
        fake = SilentEchoFake()
        r = _router(fake, tmp_path, monkeypatch)
        first = asyncio.create_task(_send(r, "one"))
        await _spin()
        held = await _send(r, "two")
        assert held["held"] is True and held["pending"] == 2
        await fake.finish_turn()
        await first
        await _until(lambda: r.codex_pending(NAME)["pending"] == 1)  # only the flushed held message is still unhanded
        await _until(lambda: len(fake.queue) == 1)
        await fake.finish_turn()
        await _until(lambda: r.codex_pending(NAME)["pending"] == 0)
        assert "not yet read" not in send.held_line(NAME, r.codex_pending(NAME))

    asyncio.run(go())


def test_a_never_injected_head_does_not_hold_the_messages_behind_it_once_the_peer_sends(tmp_path, monkeypatch):
    async def go():
        fake = SilentEchoFake()
        r = _router(fake, tmp_path, monkeypatch)
        head = asyncio.create_task(_send(r, "one"))
        await _spin()
        held = await _send(r, "two")
        assert held["held"] is True and held["pending"] == 2 and "not yet read" in send.held_line(NAME, held)
        mine = await r._dispatch({"op": "send", "to": "g-em", "text": "ping", "as": NAME})
        assert "two" in mine["held_for_you"] and len(mine["held_for_you_ids"]) == 1
        again = await _send(r, "three")  # the head is still unechoed, so a later send holds behind it again
        assert again["held"] is True and again["pending"] == 2
        r.outbox[NAME]["held"] = []
        pend = r.codex_pending(NAME)
        assert pend["pending"] == 1 and "deliver_by" not in pend  # only the never-injected head remains unhanded
        assert "not yet read" not in send.held_line(NAME, pend)
        head.cancel()
        for t in list(r.tasks):
            t.cancel()
        await asyncio.gather(*r.tasks, head, return_exceptions=True)

    asyncio.run(go())


def test_codex_pending_excludes_an_echoed_inflight_item_and_a_flushed_held_message():
    r = pr.Router([{"name": NAME, "vendor": "codex", "target": THR, "codexPid": 1}], adapters={})
    now = time.time()
    flushed = asyncio.Event()
    flushed.set()
    handed = {"id": "h1", "sender": "s", "received": now - 5, "text": "t", "deliver_by": now + 60, "flushed": flushed}
    waiting = {"id": "h2", "sender": "s", "received": now - 1, "text": "t", "deliver_by": now + 60, "flushed": asyncio.Event()}
    echoed = {"msgs": [{"id": "i1", "sender": "s", "received": now - 9, "text": "t"}], "echoed": True}
    r.outbox[NAME] = {"inflight": echoed, "held": [handed, waiting], "failed": [], "p": {}}
    pend = r.codex_pending(NAME)
    assert pend["pending"] == 1 and pend["oldest_age_s"] < 5
    r.outbox[NAME]["held"] = [handed]
    r.outbox[NAME]["inflight"] = None
    assert r.codex_pending(NAME)["pending"] == 0
    assert "not yet read" not in send.held_line(NAME, {**r.codex_pending(NAME)})
    r.outbox[NAME]["inflight"] = {**echoed, "echoed": False}
    assert r.codex_pending(NAME)["pending"] == 1
