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


async def _until(pred, timeout=10.0):
    end = time.time() + timeout
    while not pred():
        assert time.time() < end, "condition not reached"
        await asyncio.sleep(0.01)


def _router(fake, tmp_path, monkeypatch, steer=True, wake=None):
    monkeypatch.setattr(pr, "codex_thread_metadata", lambda home, targets=None: {THR: {}})
    monkeypatch.setattr(pr, "codex_is_sendable_root", lambda row: True)
    adapters = {"codex": fake.adapter, "agy": fake.adapter}
    if steer:
        adapters["codex_steer"] = fake.steer
    if wake is not None:
        adapters["codex_wake"] = wake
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
        hold_s = min(pr.HOLD_BOUND_S, pr.INFLIGHT_AGE_BOUND_S)  # a held message steers at the hold bound, well before the age bound
        assert t0 + hold_s - 5 <= resp["deliver_by"] <= time.time() + hold_s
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
        assert resp["held"] is True and fake.steers == []
        assert resp["steer_skipped"] == "no-adapter" and "deliver_by" not in resp  # no steer to retry: no bound promised
        assert resp["deliver_when"] == f"at the start of {NAME}'s next turn"
        assert f" STEER-SKIPPED {NAME} {resp['msg_id']} no-adapter" in _log(tmp_path)
        await fake.run_turn()
        await _spin()
        await fake.run_turn()
        await first
        await _drain(r)

    asyncio.run(go())


def test_a_steer_returning_no_turn_id_logs_the_skip_and_keeps_the_deliver_by(tmp_path, monkeypatch):
    async def go():
        fake = Fake(steer_result=None)
        wakes = []

        async def wake(peer, text, track=None, on_reply=None):
            wakes.append(text)  # a turn is now running: no turn is ours to start
            return None

        r = _router(fake, tmp_path, monkeypatch, wake=wake)
        first = asyncio.create_task(_send(r, "one"))
        await _spin()
        resp = await _send(r, "two")
        assert "deliver_by" in resp and "steer_skipped" not in resp
        assert f" STEER-SKIPPED {NAME} {resp['msg_id']} no-turn-id" in _log(tmp_path)
        await fake.run_turn()
        await _spin()
        await fake.run_turn()
        await first
        await _drain(r)

    asyncio.run(go())


def test_after_the_bound_steer_is_retried_once_and_lands(tmp_path, monkeypatch):
    async def go():
        monkeypatch.setattr(pr, "HOLD_BOUND_S", 0.05)
        monkeypatch.setattr(pr, "INFLIGHT_AGE_BOUND_S", 5.0)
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


def test_a_held_message_being_steered_is_not_hook_claimable_and_its_row_is_dropped_once_steered(tmp_path, monkeypatch):
    async def go():
        monkeypatch.setattr(pr, "HOLD_BOUND_S", 0.05)
        monkeypatch.setattr(pr, "INFLIGHT_AGE_BOUND_S", 5.0)
        seen = []
        results = iter([None, "turn-2"])

        def steer():
            seen.append(sorted(p.name.split(".", 1)[1] for p in (tmp_path / "held-spool").glob("*")))
            return next(results)

        fake = Fake(steer_result=steer)
        r = _router(fake, tmp_path, monkeypatch)
        first = asyncio.create_task(_send(r, "one"))
        await _spin()
        resp = await _send(r, "two")
        await _until(lambda: len(fake.steers) == 2)
        await r._journal_flush()
        assert "handed" in seen[1] and "json" not in seen[1]  # the bound-check steer ran with the row taken by rename
        assert list((tmp_path / "held-spool").glob(f"{resp['msg_id']}.*")) == [], "journalled injected: the row is gone"
        await fake.run_turn()
        await first
        await _drain(r)

    asyncio.run(go())


def test_a_refused_steer_gives_the_row_back_to_the_spool(tmp_path, monkeypatch):
    async def go():
        monkeypatch.setattr(pr, "HOLD_BOUND_S", 0.05)
        monkeypatch.setattr(pr, "INFLIGHT_AGE_BOUND_S", 5.0)
        during = []

        def steer():
            during.extend(p.name.split(".", 1)[1] for p in (tmp_path / "held-spool").glob("*"))
            return None

        fake = Fake(steer_result=steer)
        r = _router(fake, tmp_path, monkeypatch)
        first = asyncio.create_task(_send(r, "one"))
        await _spin()
        resp = await _send(r, "two")
        await _until(lambda: "HOLD-OVERDUE" in _log(tmp_path))
        assert "handed" in during  # taken by rename before the steer left
        assert (tmp_path / "held-spool" / f"{resp['msg_id']}.json").exists() or r.outbox[NAME]["held"] == []
        assert not (tmp_path / "held-spool" / f"{resp['msg_id']}.handed").exists()
        await _drain(r)
        first.cancel()

    asyncio.run(go())


def test_after_the_bound_a_never_echoing_inflight_item_is_abandoned_and_the_held_message_delivers(tmp_path, monkeypatch):
    async def go():
        monkeypatch.setattr(pr, "INFLIGHT_AGE_BOUND_S", 0.05)
        fake = Fake(steer_result=None)
        r = _router(fake, tmp_path, monkeypatch)
        first = asyncio.create_task(_send(r, "one"))
        await _spin()
        resp = await _send(r, "two")
        await _until(lambda: 'INFLIGHT-AGED' in _log(tmp_path) and not r.outbox[NAME]['held'] and len(fake.queue) == 2)
        log = _log(tmp_path)
        assert resp["held"] is True and "INFLIGHT-AGED" in log and pr.AGED_OUTCOME in log
        assert r.outbox[NAME]["held"] == [] and 1 <= len(fake.steers) <= 20
        assert len(fake.queue) == 2 and "two" in fake.queue[1][0]  # delivered behind the stuck item, never dropped
        [aged_id] = r.outbox[NAME]["outcomes"]  # pending-aged, never failed
        assert r.outbox[NAME]["failed"] == [] and r.outbox[NAME]["outcomes"] == {aged_id: pr.AGED_OUTCOME}
        assert r.codex_pending(NAME)["outcomes"] == {aged_id: pr.AGED_OUTCOME}
        await fake.run_turn()
        await fake.run_turn()
        await first
        assert len(fake.turns) == 2
        await _drain(r)

    asyncio.run(go())


def test_a_flushed_item_that_never_echoes_ages_its_messages_with_the_typed_outcome_never_failed(tmp_path, monkeypatch):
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
        assert box["failed"] == [] and len(box["outcomes"]) == 2 and set(box["outcomes"].values()) == {pr.AGED_OUTCOME}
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
        # the adapter's queue outlives the inflight slot, which the age bound frees again
        await _until(lambda: any("two" in text for text, _ in fake.queue),
                     timeout=max(0.0, resp["deliver_by"] - time.time()) + 1.0)
        assert r.outbox[NAME]["held"] == []
        await _drain(r)
        first.cancel()

    asyncio.run(go())


def test_an_echo_during_the_bound_retry_never_delivers_the_message_twice(tmp_path, monkeypatch):
    async def go():
        monkeypatch.setattr(pr, "HOLD_BOUND_S", 0.05)
        monkeypatch.setattr(pr, "INFLIGHT_AGE_BOUND_S", 5.0)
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
        monkeypatch.setattr(pr, "HOLD_BOUND_S", 0.05)
        monkeypatch.setattr(pr, "INFLIGHT_AGE_BOUND_S", 5.0)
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
    assert line == ("held for codex-a: 2 pending, oldest 5s, not yet read; hold ages out at 21:30:15"
                    "; stays tracked to the 900s inflight bound, a late echo reads delivered")
    assert send.held_line("codex-a", {"pending": 1, "oldest_age_s": 0}) == "held for codex-a: 1 pending, oldest 0s"
    aged = send.held_line("codex-a", {"pending": 1, "oldest_age_s": 0, "outcomes": {"a": "inflight-aged-undelivered"}})
    assert aged.endswith("; 1 earlier waiting for codex-a's next turn, not lost (inflight-aged-undelivered)")
    late = send.held_line("codex-a", {"pending": 1, "oldest_age_s": 0, "outcomes": {"a": pr.LATE_OUTCOME},
                                      "late_latency_s": {"a": 139.2}})
    assert late == "held for codex-a: 1 pending, oldest 0s; a queued late, not seen (139.2s)"
    assert "not handed off" not in late
    bare = send.held_line("codex-a", {"pending": 0, "oldest_age_s": 0, "outcomes": {"a": pr.LATE_OUTCOME}})
    assert bare.endswith("; a queued late, not seen") and "not handed off" not in bare
    mixed = send.held_line("codex-a", {"pending": 0, "oldest_age_s": 0,
                                       "outcomes": {"a": pr.LATE_OUTCOME, "b": pr.AGED_OUTCOME},
                                       "late_latency_s": {"a": 427.7}})
    assert "; 1 earlier waiting for codex-a's next turn, not lost (inflight-aged-undelivered)" in mixed
    assert mixed.endswith("; a queued late, not seen (427.7s)")
    assert pr.LATE_OUTCOME.startswith(send._LATE_OUTCOME_PREFIX)
    assert not pr.AGED_OUTCOME.startswith(send._LATE_OUTCOME_PREFIX)


def test_a_late_echo_after_age_out_reconciles_to_delivered_late_and_the_held_line_drops_it(tmp_path, monkeypatch):
    send = _load("unimatrix-send.py", "unimatrix_send_late_echo")

    async def go():
        monkeypatch.setattr(pr, "INFLIGHT_AGE_BOUND_S", 0.3)
        fake = Fake(steer_result=None)
        r = _router(fake, tmp_path, monkeypatch)
        first = asyncio.create_task(_send(r, "one"))
        await _spin()
        resp = await _send(r, "two")
        await _until(lambda: r.outbox[NAME].get('outcomes') and r.outbox[NAME]['inflight'] is not None)
        box = r.outbox[NAME]
        [aged_id] = box["outcomes"]
        assert box["outcomes"] == {aged_id: pr.AGED_OUTCOME} and box["failed"] == []
        assert f"1 earlier waiting for {NAME}'s next turn" in send.held_line(NAME, {**r.codex_pending(NAME), "pending": 1})
        newer = box["inflight"]
        assert newer is not None and not newer["echoed"]
        await fake.run_turn()
        await first
        pend = r.codex_pending(NAME)
        assert pend["outcomes"] == {aged_id: pr.DELIVERED_LATE_OUTCOME}
        assert pend["failed"] == [] and aged_id not in box["failed"]
        assert pend["late_latency_s"][aged_id] >= 0.3
        line = send.held_line(NAME, pend)
        assert "not handed off" not in line and aged_id not in line and "not seen" not in line
        assert box["inflight"] is newer and not newer["echoed"]
        assert f" INJECTED {NAME} {aged_id} " in _log(tmp_path) and "echo=" in _log(tmp_path)
        await _drain(r)
        assert resp["held"] is True

    asyncio.run(go())


def test_a_duplicate_echo_does_not_double_reconcile_or_touch_the_newer_inflight_item(tmp_path, monkeypatch):
    async def go():
        monkeypatch.setattr(pr, "INFLIGHT_AGE_BOUND_S", 0.3)
        fake = Fake(steer_result=None)
        r = _router(fake, tmp_path, monkeypatch)
        first = asyncio.create_task(_send(r, "one"))
        await _spin()
        await _send(r, "two")
        await _until(lambda: r.outbox[NAME].get('outcomes') and r.outbox[NAME]['inflight'] is not None)
        box = r.outbox[NAME]
        [aged_id] = box["outcomes"]
        newer = box["inflight"]
        await fake.run_turn()
        await first
        latency = r.codex_pending(NAME)["late_latency_s"][aged_id]
        box["failed"].append("other")
        box["outcomes"]["other"] = pr.AGED_OUTCOME
        stale = {"msgs": [{"id": aged_id, "received": time.time() - 999, "sender": "g-em", "text": "one"}],
                 "echoed": False, "received": time.time() - 999}
        r._on_echo(NAME, stale)
        r._on_echo(NAME, stale)
        pend = r.codex_pending(NAME)
        assert pend["outcomes"][aged_id] == pr.DELIVERED_LATE_OUTCOME and pend["outcomes"]["other"] == pr.AGED_OUTCOME
        assert pend["failed"] == ["other"]
        assert pend["late_latency_s"][aged_id] == latency
        assert box["inflight"] is newer and not newer["echoed"]
        await _drain(r)

    asyncio.run(go())


def test_one_echo_covering_two_aged_ids_reconciles_each_once(tmp_path, monkeypatch):
    r = _router(Fake(steer_result=None), tmp_path, monkeypatch)
    now = time.time()
    box = {"inflight": None, "held": [], "failed": ["a", "b", "c"], "outcomes": {i: pr.AGED_OUTCOME for i in "abc"}}
    r.outbox[NAME] = box
    item = {"msgs": [{"id": "a", "received": now - 400}, {"id": "b", "received": now - 300}], "echoed": True}
    r._reconcile_late(NAME, box, item, now)
    pend = r.codex_pending(NAME)
    assert pend["failed"] == ["c"]
    assert pend["outcomes"] == {"a": pr.LATE_OUTCOME, "b": pr.LATE_OUTCOME, "c": pr.AGED_OUTCOME}
    assert pend["late_latency_s"] == {"a": 400.0, "b": 300.0}
    r._reconcile_late(NAME, box, item, now + 5)
    assert r.codex_pending(NAME)["late_latency_s"] == {"a": 400.0, "b": 300.0}


def _lookup(home, key):
    ms = pr._core_module("message_status")
    return ms.lookup(key, settings_home=home)


def test_the_durable_journal_records_aged_then_late_then_harvested_and_lookup_keeps_the_latency(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    ms = pr._core_module("message_status")

    def rows(key):
        import json
        path = ms.codex_outcomes_path(home)
        return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if key in x] if path.exists() else []

    async def go():
        monkeypatch.setattr(pr, "INFLIGHT_AGE_BOUND_S", 0.3)
        fake = Fake(steer_result=None)
        r = _router(fake, tmp_path, monkeypatch)
        first = asyncio.create_task(_send(r, "one"))
        await _spin()
        await _send(r, "two")
        box = r.outbox[NAME]
        await _until(lambda: box.get("outcomes") and box["inflight"] is not None)
        [aged_id] = box["outcomes"]
        await r._journal_flush()
        aged_rows = [x for x in rows(aged_id) if x.get("outcome") == pr.AGED_OUTCOME]
        assert len(aged_rows) == 1 and "late_latency_s" not in aged_rows[0]
        assert _lookup(home, aged_id)["detail"]["outcome"] == pr.AGED_OUTCOME
        await fake.run_turn()
        await _until(lambda: box.get("late_latency_s"))
        await r._journal_flush()
        latency = box["late_latency_s"][aged_id]
        late = [x for x in rows(aged_id) if x["event"] == "injected" and x.get("outcome") == pr.LATE_OUTCOME]
        assert len(late) == 1 and late[0]["late_latency_s"] == latency and "response" not in late[0]
        await first
        await _until(lambda: _lookup(home, aged_id)["detail"].get("event") == "harvested")
        done = _lookup(home, aged_id)
        assert done["state"] == "queued" and done["detail"]["forwarded"] is False
        assert done["detail"]["outcome"] == pr.LATE_OUTCOME and done["detail"]["late_latency_s"] == latency
        assert [x["event"] for x in rows(aged_id) if x.get("outcome")] == ["held", "injected", "harvested"]
        await _drain(r)

    asyncio.run(go())


def test_one_adapter_reply_after_a_duplicate_echo_injects_once_and_harvests_both_aged_ids(tmp_path, monkeypatch):
    async def go():
        r = _router(Fake(steer_result=None), tmp_path, monkeypatch)
        now = time.time()
        newer = {"msgs": [{"id": "n", "received": now, "sender": "g-em"}], "echoed": False, "received": now}
        box = {"inflight": newer, "held": [], "failed": ["a", "b", "x"],
               "outcomes": {i: pr.AGED_OUTCOME for i in ("a", "b", "x")},
               "p": {}}
        r.outbox[NAME] = box
        events = []
        r._journal_codex = lambda peer, ids, event, detail=None: events.append((event, list(ids), detail))

        async def wait(peer, ids, event, detail=None):
            events.append((event, list(ids), detail))
        r._journal_codex_wait = wait
        item = {"msgs": [{"id": "a", "received": now - 15.0, "sender": "g-em"}, {"id": "b", "received": now - 10.0, "sender": "g-em"}],
                "text": "t", "echoed": False, "received": now - 15.0}

        async def adapter(p, text):
            p["on_echoed"]()
            p["on_echoed"]()
            return "the reply"
        r.adapters["codex"] = adapter
        reply = await r._run_codex_item(NAME, item)
        assert reply == "the reply"
        injected = [x for x in events if x[0] == "injected"]
        assert len(injected) == 1 and injected[0][1] == ["a", "b"]  # one terminal row per id, carrying the late outcome
        assert {i: d["outcome"] for i, d in injected[0][2].items()} == {"a": pr.LATE_OUTCOME, "b": pr.LATE_OUTCOME}
        harvested = [x for x in events if x[0] == "harvested"]
        assert len(harvested) == 1 and harvested[0][1] == ["a", "b"]
        lat = {i: d["late_latency_s"] for i, d in harvested[0][2].items()}
        assert 14.9 <= lat["a"] <= 16.0 and 9.9 <= lat["b"] <= 11.0
        assert box["inflight"] is newer and not newer["echoed"]
        assert box["failed"] == ["x"] and box["outcomes"]["x"] == pr.AGED_OUTCOME

    asyncio.run(go())


def test_an_adapter_reply_with_no_echo_harvests_without_a_late_row_or_latency(tmp_path, monkeypatch):
    async def go():
        r = _router(Fake(steer_result=None), tmp_path, monkeypatch)
        now = time.time()
        box = {"inflight": None, "held": [], "failed": ["a", "b"],
               "outcomes": {"a": pr.AGED_OUTCOME, "b": pr.AGED_OUTCOME}, "p": {}}
        r.outbox[NAME] = box
        events = []
        r._journal_codex = lambda peer, ids, event, detail=None: events.append((event, list(ids), detail))

        async def wait(peer, ids, event, detail=None):
            events.append((event, list(ids), detail))
        r._journal_codex_wait = wait
        item = {"msgs": [{"id": "a", "received": now - 15.0, "sender": "g-em"}, {"id": "b", "received": now - 10.0, "sender": "g-em"}],
                "text": "t", "echoed": False, "received": now - 15.0}

        async def adapter(p, text):
            return "the reply"
        r.adapters["codex"] = adapter
        assert await r._run_codex_item(NAME, item) == "the reply"
        assert [e for e, _, _ in events] == ["harvested"] and events[0][1] == ["a", "b"]
        assert all(set(d) == {"forwarded"} and d["forwarded"] is False for d in events[0][2].values())
        assert not box.get("late_latency_s")
        assert box["outcomes"] == {"a": pr.AGED_OUTCOME, "b": pr.AGED_OUTCOME} and box["failed"] == ["a", "b"]

    asyncio.run(go())


def test_hold_overdue_logs_once_and_the_age_watch_releases_the_held_message_without_a_recheck(tmp_path, monkeypatch):
    async def go():
        monkeypatch.setattr(pr, "HOLD_BOUND_S", 0.05)
        monkeypatch.setattr(pr, "INFLIGHT_AGE_BOUND_S", 0.5)
        fake = Fake(steer_result=None)
        r = _router(fake, tmp_path, monkeypatch)
        first = asyncio.create_task(_send(r, "one"))
        await _spin()
        resp = await _send(r, "two")
        await _until(lambda: "HOLD-OVERDUE" in _log(tmp_path))
        await asyncio.sleep(0.2)
        assert resp["held"] is True and r.outbox[NAME]["held"] != [] and len(fake.steers) == 2
        rechecks = []
        monkeypatch.setattr(r, "_schedule_bound_check", lambda *a: rechecks.append(a))
        await _until(lambda: r.outbox[NAME]["held"] == [], timeout=3.0)
        log = _log(tmp_path)
        assert log.count("HOLD-OVERDUE") == 1 and "INFLIGHT-AGED" in log and rechecks == []
        assert "two" in r.outbox[NAME]["inflight"]["text"]
        await _drain(r)
        first.cancel()

    asyncio.run(go())


def test_an_unechoed_first_item_ages_out_at_its_own_bound_with_nothing_held(tmp_path, monkeypatch):
    async def go():
        monkeypatch.setattr(pr, "INFLIGHT_AGE_BOUND_S", 0.15)
        fake = Fake(steer_result=None)
        r = _router(fake, tmp_path, monkeypatch)
        t0 = time.time()
        first = asyncio.create_task(_send(r, "one"))
        await _spin()
        await _until(lambda: "INFLIGHT-AGED" in _log(tmp_path), timeout=3.0)
        assert 0.1 <= time.time() - t0 <= 1.0 and r.outbox[NAME]["inflight"] is None
        assert set(r.outbox[NAME]["outcomes"].values()) == {pr.AGED_OUTCOME}
        await _drain(r)
        first.cancel()

    asyncio.run(go())


def test_an_echo_cancels_the_item_age_watch(tmp_path, monkeypatch):
    async def go():
        monkeypatch.setattr(pr, "INFLIGHT_AGE_BOUND_S", 0.2)
        fake = Fake(steer_result=None)
        r = _router(fake, tmp_path, monkeypatch)
        first = asyncio.create_task(_send(r, "one"))
        await _spin()
        await _until(lambda: fake.queue and r.outbox[NAME]["inflight"] is not None)
        item = r.outbox[NAME]["inflight"]
        task = item["age_task"]
        await fake.run_turn()
        await first
        assert "age_task" not in item and task.done()
        await asyncio.sleep(0.4)
        assert "INFLIGHT-AGED" not in _log(tmp_path)
        await _drain(r)

    asyncio.run(go())


def test_a_hook_delivered_outcome_is_neither_waiting_nor_lost_in_the_sender_notices(monkeypatch):
    send = _load("unimatrix-send.py", "unimatrix_send_held_steer_hook")
    line = send.held_line("codex-a", {"pending": 0, "oldest_age_s": 0, "outcomes": {"a": "delivered-hook"}})
    assert line == "held for codex-a: 0 pending, oldest 0s"
    assert send._earlier_route_line({"outcomes": {"a": "delivered-hook"}}) == ""
    assert "earlier not handed off" in send.held_line("codex-a", {"pending": 0, "oldest_age_s": 0, "outcomes": {"a": "failed"}})
    assert send._earlier_route_line({"outcomes": {"a": "failed"}}) != ""


def test_status_reads_a_codex_held_id_as_held_then_a_drained_id_as_delivered_hook(tmp_path, monkeypatch, capsys):
    import json
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    send = _load("unimatrix-send.py", "unimatrix_send_held_steer_status")
    ms = send._core_module("message_status")
    path = ms.codex_outcomes_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    held_id, drained_id = "68a7c802", "03f42cab"
    rows = [
        {"event": "held", "msg_id": held_id, "peer": NAME, "outcome": "held"},
        {"event": "held", "msg_id": drained_id, "peer": NAME, "outcome": "held"},
        {"event": "delivered-hook", "msg_id": drained_id, "peer": NAME, "outcome": "delivered-hook"},
    ]
    path.write_text("".join(json.dumps(x) + "\n" for x in rows), encoding="utf-8")
    assert send._print_status(held_id) == 0
    held_out = capsys.readouterr().out
    assert "unknown" not in held_out and "held at the router" in held_out
    assert send._print_status(drained_id) == 0
    drained_out = capsys.readouterr().out
    assert "unknown" not in drained_out and "drained by" in drained_out and "'s hook into" in drained_out
    assert send._print_status("ffffffff") == 0
    assert "unknown" in capsys.readouterr().out
