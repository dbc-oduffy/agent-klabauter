"""INFLIGHT-AGED is pending-aged, never failed: age-out frees the slot without a re-enqueue and a later echo reconciles the id to delivered."""
import asyncio
import importlib.util
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

BIN = Path(__file__).resolve().parents[1]
BOUND_S = 2.0
TURN_GAP_S = 596.2  # longest observed echo latency of an aged Codex id
if str(BIN) not in sys.path:
    sys.path.insert(0, str(BIN))


def _load(filename, name):
    spec = importlib.util.spec_from_file_location(name, BIN / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


pr = _load("unimatrix-peer-router.py", "unimatrix_peer_router_aged_not_terminal")
from _unimatrix import message_status  # noqa: E402

THR = "01a1b6aa-0000-7000-8000-0000000000ee"
NAME = "codex-a"
CLAUDE, CLAUDE_EP = "claude-sender", "/tmp/cc-test/claude-sender.sock"


def _router(adapter, tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    monkeypatch.setattr(pr, "codex_thread_metadata", lambda h, targets=None: {THR: {}})
    monkeypatch.setattr(pr, "codex_is_sendable_root", lambda row: True)
    monkeypatch.setattr(pr._transport(), "endpoint_exists", lambda ep: True)
    sessions = tmp_path / "sessions"
    sessions.mkdir()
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
    logs = []
    real_log = r.log
    monkeypatch.setattr(r, "log", lambda tag, *a: (logs.append((tag, *a)), real_log(tag, *a))[1])
    return r, home, logs


def _send(r, text):
    return r._dispatch({"op": "send", "to": NAME, "text": text, "as": CLAUDE})


def _rows(home):
    path = message_status.codex_outcomes_path(home)
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


async def _until(predicate):
    for _ in range(int(BOUND_S / 0.01)):
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not reached")


def _status(home, msg_id):
    env = {**os.environ, "COORDINATOR_SETTINGS_HOME": str(home)}
    done = subprocess.run([sys.executable, str(BIN / "unimatrix-send.py"), "--status", msg_id],
                          capture_output=True, text=True, env=env, timeout=60)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def test_the_age_bound_is_sized_above_the_observed_codex_turn_gap():
    assert pr.INFLIGHT_AGE_BOUND_S > TURN_GAP_S


def test_a_message_that_ages_out_is_pending_aged_then_delivered_by_its_late_echo(tmp_path, monkeypatch):
    """The 40237aa1ce12 sequence: INBOUND, INFLIGHT-AGED while unechoed, INJECTED later; --status reads queued, pending-aged, delivered."""
    async def go():
        calls = []
        late, done = asyncio.Event(), asyncio.Event()

        async def adapter(peer, text):
            calls.append(text)
            if peer["on_queued"] is not None:
                peer["on_queued"]()
            if len(calls) == 1:
                peer["on_client_id"]("client-late")
                await late.wait()
            peer["on_echoed"]()
            await done.wait()
            return "answer"

        r, home, logs = _router(adapter, tmp_path, monkeypatch)
        monkeypatch.setattr(pr, "INFLIGHT_AGE_BOUND_S", 0.05)
        sending = asyncio.create_task(_send(r, "probe"))
        await _until(lambda: len(calls) == 1)
        await r._journal_flush()
        msg_id = _rows(home)[0]["msg_id"]
        queued = _status(home, msg_id)

        await asyncio.wait_for(_send(r, "next"), BOUND_S)
        await _until(lambda: any(row.get("outcome") == pr.AGED_OUTCOME for row in _rows(home)))
        await r._journal_flush()
        aged = _status(home, msg_id)
        pending = r.codex_pending(NAME)
        assert msg_id not in pending["failed"] and pending["outcomes"][msg_id] == pr.AGED_OUTCOME
        assert not [row for row in _rows(home) if row["msg_id"] == msg_id and row["event"] == "failed"]

        late.set()
        await _until(lambda: [row for row in _rows(home) if row["msg_id"] == msg_id and row["event"] == "injected"])
        await r._journal_flush()
        delivered = _status(home, msg_id)
        done.set()
        await asyncio.gather(sending, *r.tasks, return_exceptions=True)

        assert "no echo yet" in queued and "pending past" in aged and "later turn" in delivered
        assert len({queued, aged, delivered}) == 3
        for line in (queued, aged, delivered):
            assert not line.startswith(("unknown", "not handed")) and "not found" not in line
        tags = [entry[0] for entry in logs if msg_id in entry]
        assert tags.index("INBOUND") < tags.index("INFLIGHT-AGED") < tags.index("INJECTED")
        assert r.codex_pending(NAME)["failed"] == []

    asyncio.run(go())


def test_age_out_frees_the_slot_for_the_next_message_without_re_enqueuing_the_aged_one(tmp_path, monkeypatch):
    async def go():
        calls, slots = [], []
        late, done = asyncio.Event(), asyncio.Event()

        async def adapter(peer, text):
            calls.append(text)
            slots.append([m["id"] for m in r.outbox[NAME]["inflight"]["msgs"]])  # read on entry, before the bound can free it
            if peer["on_queued"] is not None:
                peer["on_queued"]()
            if len(calls) == 1:
                await late.wait()
            peer["on_echoed"]()
            await done.wait()
            return "answer"

        r, home, _ = _router(adapter, tmp_path, monkeypatch)
        monkeypatch.setattr(pr, "INFLIGHT_AGE_BOUND_S", 0.05)
        sending = asyncio.create_task(_send(r, "probe"))
        await _until(lambda: len(calls) == 1)
        [aged_id] = slots[0]
        following = asyncio.create_task(_send(r, "next"))  # held behind "probe", or direct when it has already aged out
        await _until(lambda: len(calls) == 2)
        assert slots[1] and aged_id not in slots[1]  # the slot went to the next message, not back to the aged one
        late.set()
        await asyncio.sleep(0.1)
        done.set()
        await asyncio.wait_for(following, BOUND_S)
        await asyncio.gather(sending, *r.tasks, return_exceptions=True)
        assert sum("probe" in text for text in calls) == 1 and len(calls) == 2

    asyncio.run(go())


def test_a_late_echo_clears_the_aged_verdict_and_writes_one_injected_row(tmp_path, monkeypatch):
    async def go():
        r, home, _ = _router(lambda peer, text: None, tmp_path, monkeypatch)
        item = {"msgs": [{"id": "abc123abc123", "sender": "s", "received": time.time() - 3, "text": "t"}],
                "text": "t", "echoed": False, "started": time.time(), "received": time.time() - 3}
        r.outbox[NAME] = {"inflight": None, "held": [], "failed": [], "p": {}}
        box = r.outbox[NAME]
        box["inflight"] = item
        r._age_out(NAME, box, item)
        assert box["inflight"] is None and box["failed"] == [] and box["outcomes"]["abc123abc123"] == pr.AGED_OUTCOME
        box["failed"] = ["abc123abc123"]  # an earlier failed verdict
        r._on_echo(NAME, item)
        await r._journal_flush()
        assert box["failed"] == [] and box["outcomes"]["abc123abc123"] == pr.LATE_OUTCOME
        injected = [row for row in _rows(home) if row["event"] == "injected"]
        assert len(injected) == 1 and injected[0]["outcome"] == pr.LATE_OUTCOME and injected[0]["late_latency_s"] >= 3
        r._on_echo(NAME, item)
        await r._journal_flush()
        assert len([row for row in _rows(home) if row["event"] == "injected"]) == 1  # a repeated echo is a no-op

    asyncio.run(go())


def _flushed_item(r, mid="abc123abc123"):
    msg = {"id": mid, "sender": CLAUDE, "received": time.time() - 3, "text": "t"}
    r._spool_held(NAME, msg, ".flushed")
    item = {"msgs": [msg], "text": "t", "echoed": False, "started": time.time(), "received": time.time() - 3}
    r.outbox[NAME] = box = {"inflight": item, "held": [], "failed": [], "p": {}}
    return box, item, r._held_spool_path(mid).with_suffix(".flushed")


def test_an_aged_id_keeps_its_row_until_it_is_read_and_a_late_echo_then_drops_it(tmp_path, monkeypatch):
    async def go():
        r, home, _ = _router(lambda peer, text: None, tmp_path, monkeypatch)
        box, item, row = _flushed_item(r)
        r._age_out(NAME, box, item)
        assert row.exists() and box["aged"] == [item] and r.codex_pending(NAME)["pending"] == 1
        r._on_echo(NAME, item)
        await r._journal_flush()
        assert not row.exists() and box["aged"] == []

    asyncio.run(go())


def test_a_session_that_has_ended_keeps_the_holder_gone_outcome_and_loses_its_row(tmp_path, monkeypatch):
    async def go():
        r, home, _ = _router(lambda peer, text: None, tmp_path, monkeypatch)
        box, item, row = _flushed_item(r)
        r.dead_holders.add(NAME)
        r._age_out(NAME, box, item)
        assert not row.exists() and not box.get("aged")
        assert await r._reclaim_items(NAME, [item]) == []

    asyncio.run(go())


def test_stranded_on_a_withdrawn_item_neither_re_enqueues_nor_marks_it_failed(tmp_path, monkeypatch):
    async def go():
        calls = []

        async def adapter(peer, text):
            calls.append(text)
            r.outbox[NAME]["inflight"]["withdrawn"] = True  # a send reclaimed the native copy meanwhile
            return pr.STRANDED_REPLY

        r, home, _ = _router(adapter, tmp_path, monkeypatch)
        await asyncio.wait_for(_send(r, "probe"), BOUND_S)
        await r._journal_flush()
        assert len(calls) == 1 and not [row for row in _rows(home) if row["event"] in ("failed", "harvested")]
        assert r.outbox[NAME]["failed"] == []

    asyncio.run(go())


def _aged_and_echoed(r):
    item = {"msgs": [{"id": "abc123abc123", "sender": CLAUDE, "received": time.time() - 3, "text": "t"}],
            "text": "t", "echoed": False, "started": time.time(), "received": time.time() - 3}
    r.outbox[NAME] = box = {"inflight": item, "held": [], "failed": [], "p": {}}
    r._age_out(NAME, box, item)
    box["aged_while_sending"], box["aged_while_sending_at"] = ["abc123abc123"], time.time()
    return box, item


def test_a_late_echoed_id_is_retired_from_the_late_records_by_its_senders_next_send(tmp_path, monkeypatch):
    async def go():
        r, home, _ = _router(lambda peer, text: None, tmp_path, monkeypatch)
        box, item = _aged_and_echoed(r)
        r._on_echo(NAME, item)
        await r._journal_flush()
        assert r.undelivered["abc123abc123"]["landed"] is True
        assert "aged_while_sending" not in box and box["outcomes"]["abc123abc123"] == pr.LATE_OUTCOME
        resp = await r._dispatch({"op": "send", "to": "nobody", "text": "x", "as": CLAUDE})
        assert "undelivered" not in resp
        pending = r.codex_pending(NAME)
        assert "abc123abc123" not in pending.get("outcomes", {}) and "abc123abc123" not in pending.get("late_latency_s", {})
        assert [row["event"] for row in _rows(home) if row["msg_id"] == "abc123abc123"][-1] == "injected"

    asyncio.run(go())


def test_another_senders_send_leaves_the_late_records_of_an_id_it_did_not_send(tmp_path, monkeypatch):
    async def go():
        r, home, _ = _router(lambda peer, text: None, tmp_path, monkeypatch)
        box, item = _aged_and_echoed(r)
        r._on_echo(NAME, item)
        await r._dispatch({"op": "send", "to": "nobody", "text": "x", "as": "someone-else"})
        assert box["outcomes"]["abc123abc123"] == pr.LATE_OUTCOME and "abc123abc123" in box["late_latency_s"]

    asyncio.run(go())


def test_codex_pending_reports_an_aged_then_echoed_id_delivered_with_its_sender(tmp_path, monkeypatch):
    """INJECTED evidence overrides the late outcome in codex_pending; the id carries its sender."""
    async def go():
        r, home, _ = _router(lambda peer, text: None, tmp_path, monkeypatch)
        box, item = _aged_and_echoed(r)
        before = r.codex_pending(NAME)
        assert before["outcomes"]["abc123abc123"] == pr.AGED_OUTCOME and before["senders"]["abc123abc123"] == CLAUDE
        r._on_echo(NAME, item)
        pending = r.codex_pending(NAME)
        assert box["outcomes"]["abc123abc123"] == pr.LATE_OUTCOME  # the box record is unchanged
        assert pending["outcomes"]["abc123abc123"] == pr.DELIVERED_LATE_OUTCOME
        assert pending["evidence"]["abc123abc123"] == "INJECTED" and pending["senders"]["abc123abc123"] == CLAUDE
        assert not pending["outcomes"]["abc123abc123"].startswith("queued-late")

    asyncio.run(go())


def test_codex_pending_keeps_an_aged_id_without_evidence_undelivered(tmp_path, monkeypatch):
    async def go():
        r, _, _ = _router(lambda peer, text: None, tmp_path, monkeypatch)
        _aged_and_echoed(r)
        assert r.codex_pending(NAME)["outcomes"]["abc123abc123"] == pr.AGED_OUTCOME

    asyncio.run(go())


@pytest.mark.parametrize("tag", ["HANDED-ON-SEND", "HARVESTED"])
def test_codex_pending_reads_handed_on_send_and_harvested_evidence_as_delivered(tmp_path, monkeypatch, tag):
    async def go():
        r, _, _ = _router(lambda peer, text: None, tmp_path, monkeypatch)
        box, item = _aged_and_echoed(r)
        r._note_evidence(box, item["msgs"], tag)
        pending = r.codex_pending(NAME)
        assert pending["outcomes"]["abc123abc123"] == pr.DELIVERED_LATE_OUTCOME and pending["evidence"]["abc123abc123"] == tag

    asyncio.run(go())


def test_send_evidence_constants_equal_the_router_constants():
    send = _load("unimatrix-send.py", "unimatrix_send_evidence_pin")
    assert send._DELIVERY_EVIDENCE_TAGS == pr.DELIVERY_EVIDENCE
    assert send._DELIVERED_AFTER_TIMEOUT == pr.DELIVERED_LATE_OUTCOME


def test_note_evidence_is_bounded_keeps_newest_ids_and_the_first_tag_per_id():
    box = {}
    first = [{"id": f"id{i:02d}", "sender": "s"} for i in range(pr.BOX_HISTORY_BOUND + 5)]
    pr.Router._note_evidence(box, first, "INJECTED")
    assert len(box["evidence"]) == pr.BOX_HISTORY_BOUND and len(box["senders"]) == pr.BOX_HISTORY_BOUND
    assert "id00" not in box["evidence"] and first[-1]["id"] in box["evidence"]
    pr.Router._note_evidence(box, first[-1:], "HARVESTED")
    assert box["evidence"][first[-1]["id"]] == "INJECTED"
