"""A Codex peer's own send hands back what is held for it; aged and failed ids are reported to their sender and re-sendable once."""
import asyncio
import importlib.util
import json
import time
from pathlib import Path

BIN = Path(__file__).resolve().parents[1]


def _load(filename, name):
    spec = importlib.util.spec_from_file_location(name, BIN / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


pr = _load("unimatrix-peer-router.py", "unimatrix_peer_router_hand_on_send")
THR_A = "01a1b6aa-0000-7000-8000-0000000000aa"
THR_B = "01a1b6aa-0000-7000-8000-0000000000bb"
A, B = "codex-a", "codex-b"


class Fake:
    """A Codex adapter that never echoes until `run_turn`; `script` overrides the reply for a not-handed or stranded outcome."""

    def __init__(self, script=None):
        self.queue, self.turns, self.script = [], [], script

    async def adapter(self, peer, text):
        if self.script is not None:
            return self.script
        started = asyncio.get_running_loop().create_future()
        self.queue.append((text, started))
        if peer["on_queued"] is not None:
            peer["on_queued"]()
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


def _router(fake, tmp_path, monkeypatch):
    monkeypatch.setattr(pr, "codex_thread_metadata", lambda home, targets=None: {THR_A: {}, THR_B: {}})
    monkeypatch.setattr(pr, "codex_is_sendable_root", lambda row: True)
    r = pr.Router([{"name": A, "vendor": "codex", "target": THR_A, "codexPid": 1},
                   {"name": B, "vendor": "codex", "target": THR_B, "codexPid": 2}],
                  sessions_dir=tmp_path, state_dir=tmp_path, endpoint_dir=tmp_path,
                  adapters={"codex": fake.adapter, "codex_steer": fake.steer})
    monkeypatch.setattr(r, "peer_stale", lambda name: False)
    return r


def _send(r, text, sender="g-em", to=A):
    return r._dispatch({"op": "send", "to": to, "text": text, "as": sender})


def _bogus(r, sender):
    return r._dispatch({"op": "send", "to": "nobody", "text": "x", "as": sender})


def _log(tmp_path):
    return (tmp_path / "unimatrix-peer-router.log").read_text(encoding="utf-8")


async def _hold_one(r):
    first = asyncio.create_task(_send(r, "one"))
    await _inflight(r)
    held = await _send(r, "two")
    assert held["ok"] and held["held"] is True
    return first


def test_a_codex_peer_with_a_pending_hold_that_sends_receives_the_held_messages_before_the_hold_ages_out(tmp_path, monkeypatch):
    async def go():
        monkeypatch.setattr(pr, "HOLD_BOUND_S", 0.3)
        monkeypatch.setattr(pr, "INFLIGHT_AGE_BOUND_S", 0.3)
        fake = Fake()
        r = _router(fake, tmp_path, monkeypatch)
        first = await _hold_one(r)
        [held] = r.outbox[A]["held"]
        resp = await _send(r, "ping", sender=A, to=B)
        assert resp["ok"] is True
        assert "two" in resp["held_for_you"] and "from g-em" in resp["held_for_you"]
        assert resp["held_for_you_ids"] == [held["id"]]
        assert r.outbox[A]["held"] == [] and held["flushed"].is_set()
        await asyncio.sleep(0.6)
        log = _log(tmp_path)
        assert f"HANDED-ON-SEND {A} {held['id']}" in log and "latency_s=" in log
        aged_ids = ",".join(ln.split()[3] for ln in log.splitlines() if " INFLIGHT-AGED " in ln)
        assert "HOLD-OVERDUE" not in log and held["id"] not in aged_ids  # the unechoed inflight items age at their own bound; the handed message never does
        assert held["id"] not in r.undelivered
        await fake.run_turn()
        await first
        assert len(fake.turns) == 1 and "two" not in fake.turns[0]  # handed once, never queued as well
        await _drain(r)

    asyncio.run(go())


def test_the_held_messages_ride_an_error_reply_too_and_a_second_send_hands_nothing(tmp_path, monkeypatch):
    async def go():
        fake = Fake()
        r = _router(fake, tmp_path, monkeypatch)
        first = await _hold_one(r)
        resp = await _bogus(r, A)
        assert resp["ok"] is False and "two" in resp["held_for_you"]
        again = await _bogus(r, A)
        assert "held_for_you" not in again and "held_for_you_ids" not in again
        await fake.run_turn()
        await first
        await _drain(r)

    asyncio.run(go())


def test_an_inflight_item_is_never_handed_on_send(tmp_path, monkeypatch):
    async def go():
        fake = Fake()
        r = _router(fake, tmp_path, monkeypatch)
        first = asyncio.create_task(_send(r, "one"))
        await _inflight(r)
        resp = await _bogus(r, A)
        assert "held_for_you" not in resp and r.outbox[A]["inflight"] is not None
        await fake.run_turn()
        await first
        await _drain(r)

    asyncio.run(go())


def _aged(r, fake, tmp_path):
    async def go():
        first = asyncio.create_task(_send(r, "one"))
        await _inflight(r)
        await _send(r, "two")
        await _until(lambda: "INFLIGHT-AGED" in _log(tmp_path) and len(fake.queue) == 2)
        return first

    return go()


def test_an_aged_out_id_is_reported_once_to_its_original_sender_and_resends_once(tmp_path, monkeypatch):
    async def go():
        monkeypatch.setattr(pr, "INFLIGHT_AGE_BOUND_S", 0.05)
        fake = Fake()
        r = _router(fake, tmp_path, monkeypatch)
        first = await _aged(r, fake, tmp_path)
        [aged_id] = r.outbox[A]["outcomes"]
        assert (await _bogus(r, "someone-else")).get("undelivered") is None
        reply = await _bogus(r, "g-em")
        entry = reply["undelivered"][aged_id]
        assert entry["to"] == A and entry["outcome"] == pr.AGED_OUTCOME and entry["sent_at"] <= time.time()
        assert aged_id not in (await _bogus(r, "g-em")).get("undelivered", {})  # reported once, then cleared
        assert "UNDELIVERED-RECORDED" in _log(tmp_path)
        bad = await r._dispatch({"op": "resend", "id": aged_id, "from": "someone-else"})
        assert bad["ok"] is False and "original sender" in bad["error"]
        unknown = await r._dispatch({"op": "resend", "id": "nope", "from": "g-em"})
        assert unknown["ok"] is False and "nope" in unknown["error"]
        pending = await r._dispatch({"op": "resend", "id": aged_id, "from": "g-em"})
        assert pending["ok"] is False and "still pending" in pending["error"]  # its text is kept: a resend would duplicate it
        assert r.undelivered[aged_id]["resent"] is False
        await _drain(r)
        first.cancel()

    asyncio.run(go())


def test_a_late_echo_after_the_report_refuses_the_resend(tmp_path, monkeypatch):
    async def go():
        monkeypatch.setattr(pr, "INFLIGHT_AGE_BOUND_S", 0.05)
        fake = Fake()
        r = _router(fake, tmp_path, monkeypatch)
        first = await _aged(r, fake, tmp_path)
        [aged_id] = r.outbox[A]["outcomes"]
        assert aged_id in (await _bogus(r, "g-em"))["undelivered"]
        await fake.run_turn()  # the aged item's native enqueue lands after all
        await first
        landed = await r._dispatch({"op": "resend", "id": aged_id, "from": "g-em"})
        assert landed["ok"] is False and "landed" in landed["error"]
        await _drain(r)

    asyncio.run(go())


def test_a_late_echo_before_the_report_means_it_is_never_reported(tmp_path, monkeypatch):
    async def go():
        monkeypatch.setattr(pr, "INFLIGHT_AGE_BOUND_S", 0.05)
        fake = Fake()
        r = _router(fake, tmp_path, monkeypatch)
        first = await _aged(r, fake, tmp_path)
        [aged_id] = r.outbox[A]["outcomes"]
        await fake.run_turn()
        await first
        assert aged_id not in (await _bogus(r, "g-em")).get("undelivered", {})
        await _drain(r)

    asyncio.run(go())


def test_aged_while_sending_is_set_only_when_the_send_preceded_the_age_out_and_a_hand_on_send_clears_it(tmp_path, monkeypatch):
    async def go():
        monkeypatch.setattr(pr, "INFLIGHT_AGE_BOUND_S", 0.4)
        fake = Fake()
        r = _router(fake, tmp_path, monkeypatch)
        first = asyncio.create_task(_send(r, "one"))
        await _inflight(r)
        await _bogus(r, A)  # the peer sends while "one" is pending, before it ages
        assert "aged_while_sending" not in r.codex_pending(A)
        await _send(r, "two")
        await _until(lambda: "INFLIGHT-AGED" in _log(tmp_path) and len(fake.queue) == 2)
        [aged_id] = r.outbox[A]["outcomes"]
        pending = r.codex_pending(A)
        assert pending["aged_while_sending"]["ids"] == [aged_id] and pending["aged_while_sending"]["last_send_age_s"] >= 0
        await _send(r, "three")  # held behind the flushed "two" item
        resp = await _bogus(r, A)
        assert "three" in resp["held_for_you"]
        assert "aged_while_sending" not in r.codex_pending(A)
        first.cancel()
        await _drain(r)

    asyncio.run(go())


def test_a_send_that_follows_the_age_out_does_not_name_the_peer_as_aged_while_sending(tmp_path, monkeypatch):
    async def go():
        monkeypatch.setattr(pr, "INFLIGHT_AGE_BOUND_S", 0.05)
        fake = Fake()
        r = _router(fake, tmp_path, monkeypatch)
        first = await _aged(r, fake, tmp_path)
        await _bogus(r, A)  # the age-out preceded this send
        assert "aged_while_sending" not in r.codex_pending(A)
        first.cancel()
        await _drain(r)

    asyncio.run(go())


def test_a_not_handed_id_lands_in_the_senders_undelivered_with_outcome_failed(tmp_path, monkeypatch):
    async def go():
        fake = Fake(script="not handed off: boom")
        r = _router(fake, tmp_path, monkeypatch)
        resp = await _send(r, "one")
        assert resp["ok"] is False
        [(mid, kept)] = r.undelivered.items()
        assert kept["outcome"] == "failed" and kept["to"] == A and "one" in kept["text"]
        entry = resp["undelivered"][mid]  # the failure precedes the reply, so the same reply reports it
        assert entry["outcome"] == "failed" and entry["to"] == A
        assert "undelivered" not in await _bogus(r, "g-em")
        await _drain(r)

    asyncio.run(go())


def test_a_strand_failed_id_lands_in_the_senders_undelivered(tmp_path, monkeypatch):
    async def go():
        fake = Fake(script=pr.STRANDED_REPLY)
        r = _router(fake, tmp_path, monkeypatch)
        resp = await _send(r, "one")
        assert "STRAND-FAILED" in _log(tmp_path)
        [mid] = r.undelivered
        assert resp["undelivered"][mid]["outcome"] == "failed"
        assert mid in r.outbox[A]["failed"]
        await _drain(r)

    asyncio.run(go())


class _Reader:
    def __init__(self, line):
        self.line = line

    async def readline(self):
        return self.line


class _Writer:
    def __init__(self, fail):
        self.fail, self.out = fail, []

    def write(self, data):
        self.out.append(data)

    async def drain(self):
        if self.fail:
            raise ConnectionResetError("client gone")

    def close(self):
        pass


def _serve(r, sender, fail):
    import json
    line = (json.dumps({"op": "send", "to": "nobody", "text": "x", "as": sender}) + "\n").encode()
    writer = _Writer(fail)
    return r._serve_ctl(_Reader(line), writer), writer


def test_a_send_reply_whose_write_fails_offers_its_handed_ids_again_never_dropped(tmp_path, monkeypatch):
    async def go():
        fake = Fake()
        r = _router(fake, tmp_path, monkeypatch)
        first = await _hold_one(r)
        [held] = r.outbox[A]["held"]
        coro, _w = _serve(r, A, fail=True)
        await coro
        assert [m["id"] for m in r.outbox[A]["held"]] == [held["id"]] and held["id"] not in r._handed
        assert r._held_spool_path(held["id"]).exists() and not r._held_spool_path(held["id"]).with_suffix(".handed").exists()
        assert held["id"] not in r.undelivered
        coro, w = _serve(r, A, fail=False)
        await coro
        import json
        assert json.loads(w.out[-1])["held_for_you_ids"] == [held["id"]]
        await r._journal_flush()  # the `injected` row, and with it the row's removal, follows the written reply
        assert not r._held_spool_path(held["id"]).exists() and not r._held_spool_path(held["id"]).with_suffix(".handed").exists()
        await fake.run_turn()
        await first
        await _drain(r)

    asyncio.run(go())


def test_a_send_reply_that_is_written_keeps_no_handed_record(tmp_path, monkeypatch):
    async def go():
        fake = Fake()
        r = _router(fake, tmp_path, monkeypatch)
        first = await _hold_one(r)
        coro, _w = _serve(r, A, fail=False)
        await coro
        assert r.undelivered == {} and r._handed == {}
        await fake.run_turn()
        await first
        await _drain(r)

    asyncio.run(go())


def test_one_senders_21_aged_ids_never_evict_another_senders_unreported_entry(tmp_path, monkeypatch):
    async def go():
        r = _router(Fake(), tmp_path, monkeypatch)
        r._record_undelivered(A, [{"id": "other", "sender": "quiet", "text": "t", "received": 1.0}], "failed")
        for n in range(pr.UNDELIVERED_BOUND + 1):
            r._record_undelivered(A, [{"id": f"n{n}", "sender": "noisy", "text": "t", "received": 1.0}], "failed")
        assert "other" in r.undelivered and "n0" not in r.undelivered and f"n{pr.UNDELIVERED_BOUND}" in r.undelivered
        assert "UNDELIVERED-EVICTED" in _log(tmp_path) and "n0" in _log(tmp_path)

    asyncio.run(go())


def test_aged_while_sending_clears_once_the_inflight_bound_passes_with_no_new_age_out(tmp_path, monkeypatch):
    async def go():
        monkeypatch.setattr(pr, "INFLIGHT_AGE_BOUND_S", 0.4)
        fake = Fake()
        r = _router(fake, tmp_path, monkeypatch)
        first = asyncio.create_task(_send(r, "one"))
        await _inflight(r)
        await _bogus(r, A)
        await _send(r, "two")
        await _until(lambda: "INFLIGHT-AGED" in _log(tmp_path) and len(fake.queue) == 2)
        assert "aged_while_sending" in r.codex_pending(A)
        await asyncio.sleep(0.5)
        assert "aged_while_sending" not in r.codex_pending(A)
        first.cancel()
        await _drain(r)

    asyncio.run(go())


def test_the_resend_store_is_bounded(tmp_path, monkeypatch):
    async def go():
        r = _router(Fake(), tmp_path, monkeypatch)
        for n in range(pr.UNDELIVERED_BOUND + 5):
            r._record_undelivered(A, [{"id": f"m{n}", "sender": "g-em", "text": "t", "received": 1.0}], "failed")
        assert len(r.undelivered) == pr.UNDELIVERED_BOUND and "m0" not in r.undelivered and f"m{pr.UNDELIVERED_BOUND + 4}" in r.undelivered

    asyncio.run(go())


class WFake(Fake):
    """A Fake whose queued items carry a client id (`cid-N`, N the queue depth) and whose withdraw answers from `results`; an id with no result reads `unknown`."""

    def __init__(self, results=None):
        super().__init__()
        self.results, self.withdraw_calls, self.running = dict(results or {}), [], None

    async def adapter(self, peer, text):
        started = asyncio.get_running_loop().create_future()
        self.queue.append((text, started))
        peer["on_client_id"](f"cid-{len(self.queue)}")
        if peer["on_queued"] is not None:
            peer["on_queued"]()
        await started
        peer["on_echoed"]()
        return "reply"

    async def withdraw(self, peer, ids, since=None, timeout=1.0):
        self.withdraw_calls.append(list(ids))
        return {i: self.results.get(i, "unknown") for i in ids}

    async def codex_running(self, peer):
        return self.running


def _wrouter(fake, tmp_path, monkeypatch, extra=()):
    monkeypatch.setattr(pr, "codex_thread_metadata", lambda home, targets=None: {THR_A: {}, THR_B: {}})
    monkeypatch.setattr(pr, "codex_is_sendable_root", lambda row: True)
    r = pr.Router([{"name": A, "vendor": "codex", "target": THR_A, "codexPid": 1},
                   {"name": B, "vendor": "codex", "target": THR_B, "codexPid": 2}, *extra],
                  sessions_dir=tmp_path, state_dir=tmp_path, endpoint_dir=tmp_path,
                  adapters={"codex": fake.adapter, "codex_steer": fake.steer, "codex_withdraw": fake.withdraw,
                            "codex_running": fake.codex_running})
    monkeypatch.setattr(r, "peer_stale", lambda name: False)
    return r


def _rows(tmp_path, suffix=None):
    return sorted(p.name for p in (tmp_path / "held-spool").glob("*" if suffix is None else f"*{suffix}"))


def test_one_send_hands_over_an_inflight_and_a_held_message_together_and_each_once(tmp_path, monkeypatch):
    async def go():
        fake = WFake({"cid-1": "withdrawn"})
        r = _wrouter(fake, tmp_path, monkeypatch)
        first = await _hold_one(r)
        [held] = r.outbox[A]["held"]
        item = r.outbox[A]["inflight"]
        [inflight_id] = [m["id"] for m in item["msgs"]]
        assert _rows(tmp_path, ".flushed") == [f"{inflight_id}.flushed"] and item["client_message_id"] == "cid-1"
        resp = await _bogus(r, A)
        assert resp["held_for_you_ids"] == [inflight_id, held["id"]]  # oldest first, the withdrawn native item included
        assert resp["held_for_you"].count("one") == 1 and resp["held_for_you"].count("two") == 1
        assert fake.withdraw_calls == [["cid-1"]] and r.outbox[A]["inflight"] is None and item["withdrawn"] is True
        assert {n.rsplit(".", 1)[1] for n in _rows(tmp_path)} == {"handed"}, "taken by rename, dropped only after the reply is written"
        again = await _bogus(r, A)
        assert "held_for_you" not in again and len(fake.queue) == 1
        first.cancel()
        await _drain(r)

    asyncio.run(go())


def test_the_rows_of_a_handed_message_are_dropped_once_the_reply_is_written_and_a_late_echo_changes_nothing(tmp_path, monkeypatch):
    async def go():
        fake = WFake({"cid-1": "withdrawn"})
        r = _wrouter(fake, tmp_path, monkeypatch)
        first = asyncio.create_task(_send(r, "one"))
        await _inflight(r)
        item = r.outbox[A]["inflight"]
        coro, w = _serve(r, A, fail=False)
        await coro
        await r._journal_flush()
        assert _rows(tmp_path) == [] and len(json.loads(w.out[-1])["held_for_you_ids"]) == 1
        r._on_echo(A, item)  # the native copy ran after all: nothing is recorded a second time
        await r._journal_flush()
        assert item["echoed"] is False and "INJECTED" not in _log(tmp_path)
        first.cancel()
        await _drain(r)

    asyncio.run(go())


def test_a_single_absent_offers_nothing_and_a_second_one_later_agrees(tmp_path, monkeypatch):
    async def go():
        monkeypatch.setattr(pr, "ABSENT_CONFIRM_S", 0.05)
        fake = WFake({"cid-1": "absent"})
        r = _wrouter(fake, tmp_path, monkeypatch)
        first = asyncio.create_task(_send(r, "one"))
        await _inflight(r)
        resp = await _bogus(r, A)
        assert "held_for_you" not in resp and r.outbox[A]["inflight"] is not None and "absent_at" in r.outbox[A]["inflight"]
        await asyncio.sleep(0.08)
        resp = await _bogus(r, A)
        assert "one" in resp["held_for_you"] and r.outbox[A]["inflight"] is None
        first.cancel()
        await _drain(r)

    asyncio.run(go())


def test_an_aged_item_whose_first_withdraw_was_unknown_is_handed_on_a_later_send(tmp_path, monkeypatch):
    async def go():
        monkeypatch.setattr(pr, "INFLIGHT_AGE_BOUND_S", 0.05)
        fake = WFake()
        r = _wrouter(fake, tmp_path, monkeypatch)
        first = await _aged(r, fake, tmp_path)
        [aged_id] = r.outbox[A]["outcomes"]
        assert [i["msgs"][0]["id"] for i in r.outbox[A]["aged"]] == [aged_id]  # kept until echoed or reclaimed
        assert r.codex_pending(A)["pending"] >= 1 and _rows(tmp_path, ".flushed")
        resp = await _bogus(r, A)
        assert aged_id not in resp.get("held_for_you_ids", [])
        fake.results["cid-1"] = "withdrawn"
        resp = await _bogus(r, A)
        assert aged_id in resp["held_for_you_ids"] and r.outbox[A]["aged"] == []
        first.cancel()
        await _drain(r)

    asyncio.run(go())


def test_one_send_hands_over_the_messages_of_both_outboxes_of_the_sender_oldest_first(tmp_path, monkeypatch):
    async def go():
        fake = WFake()
        r = _wrouter(fake, tmp_path, monkeypatch, extra=[{"name": "codex-a2", "vendor": "codex", "target": THR_A, "codexPid": 3}])
        first = asyncio.create_task(_send(r, "one"))
        await _inflight(r)
        await _send(r, "two")
        second = asyncio.create_task(_send(r, "three", to="codex-a2"))
        await _until(lambda: (r.outbox.get("codex-a2") or {}).get("inflight") is not None)
        await _send(r, "four", to="codex-a2")
        resp = await r._dispatch({"op": "send", "to": "nobody", "text": "x", "as": A, "as_target": THR_A})
        assert resp["held_for_you"].index("two") < resp["held_for_you"].index("four") and len(resp["held_for_you_ids"]) == 2
        first.cancel()
        second.cancel()
        await _drain(r)

    asyncio.run(go())


def test_a_hook_claim_racing_a_send_gives_the_text_once(tmp_path, monkeypatch):
    async def go():
        fake = WFake()
        r = _wrouter(fake, tmp_path, monkeypatch)
        first = await _hold_one(r)
        [held] = r.outbox[A]["held"]
        assert r._held_spool_path(held["id"]).exists()
        assert r._spool_move(held["id"], ".json", ".claimed")  # the hook claimed the row before the send's rename
        resp = await _bogus(r, A)
        assert "held_for_you" not in resp and r.outbox[A]["held"] == [held]
        first.cancel()
        await _drain(r)

    asyncio.run(go())


def test_a_reclaimed_message_is_held_with_a_claimable_row_and_flushes_once_the_peer_is_idle(tmp_path, monkeypatch):
    async def go():
        monkeypatch.setattr(pr, "INFLIGHT_AGE_BOUND_S", 0.05)
        monkeypatch.setattr(pr, "HOLD_BOUND_S", 0.1)
        fake = WFake({"cid-1": "withdrawn"})
        r = _wrouter(fake, tmp_path, monkeypatch)
        first = asyncio.create_task(_send(r, "one"))
        await _inflight(r)
        await _until(lambda: "RECLAIMED" in _log(tmp_path))
        [back] = [m for m in r.outbox[A]["held"] if "one" in m["text"]]
        assert back["deliver_by"] > time.time() and not back["flushed"].is_set()
        await _until(lambda: len(fake.queue) == 2)  # no hook, no send: it is flushed natively once nothing runs
        assert "one" in fake.queue[1][0]
        first.cancel()
        await _drain(r)

    asyncio.run(go())
