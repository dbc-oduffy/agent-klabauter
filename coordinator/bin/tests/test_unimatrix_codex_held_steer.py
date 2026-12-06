"""A send to a busy Codex peer is steered into the running turn, else held with a bound and a stated delivery time."""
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


pr = _load("unimatrix-peer-router.py", "unimatrix_peer_router_steer")
THR = "01a1b6aa-0000-7000-8000-0000000000cc"
NAME = "codex-a"


class Fake:
    def __init__(self, steer_result="turn-1"):
        self.queue, self.turns, self.steers = [], [], []
        self.steer_result = steer_result  # str, None, or a callable returning one (awaited if a coroutine)

    async def adapter(self, peer, text):
        started = asyncio.get_running_loop().create_future()
        self.queue.append((text, started))
        if peer["on_queued"] is not None:
            peer["on_queued"]()
        await started
        peer["on_echoed"]()
        return "reply"

    async def steer(self, peer, text):
        self.steers.append(text)
        r = self.steer_result
        if callable(r):
            r = r()
            if asyncio.iscoroutine(r):
                r = await r
        return r

    async def run_turn(self):
        text, started = self.queue.pop(0)
        self.turns.append(text)
        started.set_result(None)
        await _spin()


async def _drain(r):
    for t in list(r.tasks):
        t.cancel()
    await asyncio.gather(*r.tasks, return_exceptions=True)


async def _spin(n=40):
    for _ in range(n):
        await asyncio.sleep(0)


def _router(fake, tmp_path, monkeypatch, steer=True):
    monkeypatch.setattr(pr, "codex_thread_metadata", lambda home, targets=None: {THR: {}})
    monkeypatch.setattr(pr, "codex_is_sendable_root", lambda row: True)
    adapters = {"codex": fake.adapter, "agy": fake.adapter}
    if steer:
        adapters["codex_steer"] = fake.steer
    r = pr.Router([{"name": NAME, "vendor": "codex", "target": THR, "codexPid": 1}],
                  sessions_dir=tmp_path, state_dir=tmp_path, endpoint_dir=tmp_path, adapters=adapters)
    monkeypatch.setattr(r, "peer_stale", lambda name: False)
    return r


def _send(r, text, sender="g-em"):
    return r._dispatch({"op": "send", "to": NAME, "text": text, "as": sender})


def _log(tmp_path):
    return (tmp_path / "unimatrix-peer-router.log").read_text(encoding="utf-8")


def test_a_send_while_inflight_is_steered_and_nothing_is_held(tmp_path, monkeypatch):
    async def go():
        fake = Fake()
        r = _router(fake, tmp_path, monkeypatch)
        first = asyncio.create_task(_send(r, "one"))
        await _spin()
        resp = await _send(r, "two")
        assert resp["ok"] and resp["injected"] is True and resp["steered"] is True and resp["msg_id"]
        assert "held" not in resp
        assert r.outbox[NAME]["held"] == []
        assert len(fake.steers) == 1 and "two" in fake.steers[0] and "from g-em" in fake.steers[0]
        log = _log(tmp_path)
        assert f" STEERED {NAME} {resp['msg_id']} " in log and "latency_s=" in log and " HELD " not in log
        await fake.run_turn()
        await first
        assert len(fake.turns) == 1  # the steered message is never queued a second time

    asyncio.run(go())


def test_refused_steer_holds_with_deliver_by_and_the_bound_is_stated(tmp_path, monkeypatch):
    async def go():
        fake = Fake(steer_result=None)
        r = _router(fake, tmp_path, monkeypatch)
        first = asyncio.create_task(_send(r, "one"))
        await _spin()
        t0 = time.time()
        resp = await _send(r, "two")
        assert resp["ok"] and resp["held"] is True and "injected" not in resp
        assert t0 + pr.INFLIGHT_AGE_BOUND_S - 5 <= resp["deliver_by"] <= time.time() + pr.INFLIGHT_AGE_BOUND_S
        assert resp["deliver_when"].startswith(f"at the start of {NAME}'s next turn, by ")
        assert f"deliver_by={time.strftime('%H:%M:%S', time.localtime(resp['deliver_by']))}" in _log(tmp_path)
        await fake.run_turn()
        await _spin()
        await fake.run_turn()
        await first
        assert len(fake.turns) == 2 and "two" in fake.turns[1]  # delivered at the next turn start, once
        await _drain(r)

    asyncio.run(go())


def test_no_steer_adapter_falls_back_to_hold(tmp_path, monkeypatch):
    async def go():
        fake = Fake()
        r = _router(fake, tmp_path, monkeypatch, steer=False)
        first = asyncio.create_task(_send(r, "one"))
        await _spin()
        resp = await _send(r, "two")
        assert resp["held"] is True and "deliver_by" in resp and fake.steers == []
        await fake.run_turn()
        await _spin()
        await fake.run_turn()
        await first
        await _drain(r)

    asyncio.run(go())


def test_after_the_bound_steer_is_retried_once_and_lands(tmp_path, monkeypatch):
    async def go():
        monkeypatch.setattr(pr, "INFLIGHT_AGE_BOUND_S", 0.05)
        results = iter([None, "turn-2"])
        fake = Fake(steer_result=lambda: next(results))
        r = _router(fake, tmp_path, monkeypatch)
        first = asyncio.create_task(_send(r, "one"))
        await _spin()
        resp = await _send(r, "two")
        assert resp["held"] is True
        await asyncio.sleep(0.2)
        assert len(fake.steers) == 2 and r.outbox[NAME]["held"] == []
        log = _log(tmp_path)
        assert " STEERED " in log and "HOLD-OVERDUE" not in log
        await fake.run_turn()
        await first
        assert len(fake.turns) == 1  # steered once, never queued again
        await _drain(r)

    asyncio.run(go())


def test_after_the_bound_a_never_echoing_inflight_item_is_abandoned_and_the_held_message_delivers(tmp_path, monkeypatch):
    async def go():
        monkeypatch.setattr(pr, "INFLIGHT_AGE_BOUND_S", 0.05)
        fake = Fake(steer_result=None)
        r = _router(fake, tmp_path, monkeypatch)
        first = asyncio.create_task(_send(r, "one"))
        await _spin()
        resp = await _send(r, "two")
        await asyncio.sleep(0.07)
        log = _log(tmp_path)
        assert resp["held"] is True and "INFLIGHT-AGED" in log and pr.AGED_OUTCOME in log
        assert r.outbox[NAME]["held"] == [] and len(fake.steers) == 2
        assert len(fake.queue) == 2 and "two" in fake.queue[1][0]  # delivered behind the stuck item, never dropped
        failed = r.outbox[NAME]["failed"]
        assert len(failed) == 1 and r.outbox[NAME]["outcomes"] == {failed[0]: pr.AGED_OUTCOME}
        assert r.codex_pending(NAME)["outcomes"] == {failed[0]: pr.AGED_OUTCOME}
        await fake.run_turn()
        await fake.run_turn()
        await first
        assert len(fake.turns) == 2
        await _drain(r)

    asyncio.run(go())


def test_a_flushed_item_that_never_echoes_fails_its_messages_with_the_typed_outcome(tmp_path, monkeypatch):
    async def go():
        monkeypatch.setattr(pr, "INFLIGHT_AGE_BOUND_S", 0.05)
        fake = Fake(steer_result=None)
        r = _router(fake, tmp_path, monkeypatch)
        first = asyncio.create_task(_send(r, "one"))
        await _spin()
        await _send(r, "two")
        await asyncio.sleep(0.4)
        box = r.outbox[NAME]
        assert box["inflight"] is None and box["held"] == []
        assert len(box["failed"]) == 2 and set(box["outcomes"].values()) == {pr.AGED_OUTCOME}
        assert _log(tmp_path).count("INFLIGHT-AGED") == 2
        await _drain(r)
        first.cancel()

    asyncio.run(go())


def test_a_held_message_never_outlives_its_deliver_by(tmp_path, monkeypatch):
    async def go():
        monkeypatch.setattr(pr, "INFLIGHT_AGE_BOUND_S", 0.05)
        fake = Fake(steer_result=None)
        r = _router(fake, tmp_path, monkeypatch)
        first = asyncio.create_task(_send(r, "one"))
        await _spin()
        resp = await _send(r, "two")
        await asyncio.sleep(max(0.0, resp["deliver_by"] - time.time()) + 0.03)
        assert r.outbox[NAME]["held"] == [] and r.outbox[NAME]["inflight"] is not None
        assert "two" in r.outbox[NAME]["inflight"]["text"]
        await _drain(r)
        first.cancel()

    asyncio.run(go())


def test_an_echo_during_the_bound_retry_never_delivers_the_message_twice(tmp_path, monkeypatch):
    async def go():
        monkeypatch.setattr(pr, "INFLIGHT_AGE_BOUND_S", 0.05)
        gate = asyncio.Event()

        async def slow_steer():
            await gate.wait()
            return "turn-3"

        calls = []

        def result():
            calls.append(1)
            return None if len(calls) == 1 else slow_steer()

        fake = Fake(steer_result=result)
        r = _router(fake, tmp_path, monkeypatch)
        first = asyncio.create_task(_send(r, "one"))
        await _spin()
        resp = await _send(r, "two")
        assert resp["held"] is True
        await asyncio.sleep(0.1)  # the bound check is now awaiting steer with the message popped
        assert r.outbox[NAME]["held"] == []
        await fake.run_turn()  # echo of the inflight item arrives mid-retry
        await first
        assert fake.queue == []  # nothing coalesced: the message is not in held
        gate.set()
        await asyncio.sleep(0.1)
        assert fake.queue == [] and r.outbox[NAME]["held"] == [] and len(fake.turns) == 1
        await _drain(r)

    asyncio.run(go())


def test_a_refusal_after_an_echo_in_the_retry_requeues_the_message_to_the_next_turn(tmp_path, monkeypatch):
    async def go():
        monkeypatch.setattr(pr, "INFLIGHT_AGE_BOUND_S", 0.05)
        gate = asyncio.Event()

        async def refused_late():
            await gate.wait()
            return None

        calls = []

        def result():
            calls.append(1)
            return None if len(calls) == 1 else refused_late()

        fake = Fake(steer_result=result)
        r = _router(fake, tmp_path, monkeypatch)
        first = asyncio.create_task(_send(r, "one"))
        await _spin()
        await _send(r, "two")
        await asyncio.sleep(0.1)
        await fake.run_turn()
        await first
        gate.set()
        await _spin()
        assert len(fake.queue) == 1  # the refused message flushed as its own item, not stuck held
        await fake.run_turn()
        assert len(fake.turns) == 2 and "two" in fake.turns[1]
        await _drain(r)

    asyncio.run(go())


def test_steered_message_lands_ahead_of_the_unechoed_inflight_item(tmp_path, monkeypatch):
    async def go():
        fake = Fake()
        r = _router(fake, tmp_path, monkeypatch)
        first = asyncio.create_task(_send(r, "one"))
        await _spin()
        await _send(r, "two")
        assert fake.steers and fake.turns == []  # steered before the inflight item started its turn
        await fake.run_turn()
        await first
        assert "one" in fake.turns[0]

    asyncio.run(go())


def test_send_cli_prints_the_delivery_time_on_a_held_reply(monkeypatch, capsys):
    send = _load("unimatrix-send.py", "unimatrix_send_held_steer")
    by = time.mktime(time.strptime("2026-12-03 21:30:15", "%Y-%m-%d %H:%M:%S"))
    line = send.held_line("codex-a", {"pending": 2, "oldest_age_s": 5, "deliver_by": by})
    assert line == "held for codex-a: 2 pending, oldest 5s, delivers by 21:30:15 (next turn start)"
    assert send.held_line("codex-a", {"pending": 1, "oldest_age_s": 0}) == "held for codex-a: 1 pending, oldest 0s"
    aged = send.held_line("codex-a", {"pending": 1, "oldest_age_s": 0, "outcomes": {"a": "inflight-aged-undelivered"}})
    assert aged.endswith("; 1 earlier undelivered (inflight-aged-undelivered)")
