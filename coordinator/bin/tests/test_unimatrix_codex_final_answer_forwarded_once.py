"""The router forwards a harvested Codex final answer to the original sender exactly once."""
import asyncio
import importlib.util
import json
import os
import sys
import time
from pathlib import Path

BIN = Path(__file__).resolve().parents[1]
BOUND_S = 2.0
THR = "01a1b6aa-0000-7000-8000-0000000000dd"
NAME = "codex-a"
CLAUDE, CLAUDE_EP = "claude-sender", "/tmp/cc-test/claude-sender.sock"
if str(BIN) not in sys.path:
    sys.path.insert(0, str(BIN))


def _load(filename, name):
    spec = importlib.util.spec_from_file_location(name, BIN / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


pr = _load("unimatrix-peer-router.py", "unimatrix_peer_router_forwarded_once")
from _unimatrix import message_status  # noqa: E402


def _router(adapter, tmp_path, monkeypatch, with_sender=True):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    monkeypatch.setattr(pr, "codex_thread_metadata", lambda h, targets=None: {THR: {}})
    monkeypatch.setattr(pr, "codex_is_sendable_root", lambda row: True)
    monkeypatch.setattr(pr._transport(), "endpoint_exists", lambda ep: True)
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    (tmp_path / "state").mkdir()
    if with_sender:
        (sessions / "claude.json").write_text(json.dumps(
            {"pid": os.getpid(), "name": CLAUDE, "messagingSocketPath": CLAUDE_EP, "sessionId": "claude-sid",
             "startedAt": int(time.time() * 1000)}), encoding="utf-8")
    r = pr.Router([{"name": NAME, "vendor": "codex", "target": THR, "codexPid": 1}], sessions_dir=sessions,
                  state_dir=tmp_path / "state", endpoint_dir=tmp_path, adapters={"codex": adapter})
    monkeypatch.setattr(r, "peer_stale", lambda name: False)
    r.delivered = []

    async def deliver(peer, endpoint, frame):
        r.delivered.append((peer, endpoint, json.dumps(frame, default=str)))

    monkeypatch.setattr(r, "_deliver_as_peer", deliver)
    return r, home


def _log(tmp_path):
    return (tmp_path / "state" / "unimatrix-peer-router.log").read_text(encoding="utf-8")


def _send(r, sender=CLAUDE):
    return r._dispatch({"op": "send", "to": NAME, "text": "probe", "as": sender})


def _harvested(home):
    rows = [json.loads(x) for x in message_status.codex_outcomes_path(home).read_text(encoding="utf-8").splitlines()]
    return [row for row in rows if row["event"] == "harvested"]


def test_a_send_op_delivers_the_answer_once_and_journals_forwarded_true(tmp_path, monkeypatch):
    async def go():
        async def adapter(peer, text):
            peer["on_echoed"]()
            return "the answer"

        r, home = _router(adapter, tmp_path, monkeypatch)
        out = await asyncio.wait_for(_send(r), BOUND_S)
        msg_id = out["msg_id"]
        await asyncio.wait_for(asyncio.gather(*r.tasks), BOUND_S)
        await r._journal_flush()
        assert len(r.delivered) == 1 and r.delivered[0][1] == CLAUDE_EP
        assert f"[reply] {NAME}: the answer" in r.delivered[0][2]
        [row] = _harvested(home)
        assert row["forwarded"] is True and "reason" not in row
        assert f"HARVESTED {NAME} {msg_id} forwarded {msg_id}" in _log(tmp_path)
        assert message_status.lookup(msg_id, home)["state"] == "replied"

    asyncio.run(go())


def test_an_inbound_frame_delivers_the_answer_once(tmp_path, monkeypatch):
    async def go():
        async def adapter(peer, text):
            peer["on_echoed"]()
            return "the answer"

        r, home = _router(adapter, tmp_path, monkeypatch)
        await asyncio.wait_for(r.handle_inbound(NAME, pr._contract().build_frame(CLAUDE_EP, CLAUDE, "probe")), BOUND_S)
        await asyncio.wait_for(asyncio.gather(*r.tasks), BOUND_S)
        assert len(r.delivered) == 1 and "the answer" in r.delivered[0][2]

    asyncio.run(go())


def test_a_resend_of_a_forwarded_id_delivers_nothing_more(tmp_path, monkeypatch):
    async def go():
        async def adapter(peer, text):
            peer["on_echoed"]()
            return "the answer"

        r, home = _router(adapter, tmp_path, monkeypatch)
        out = await asyncio.wait_for(_send(r), BOUND_S)
        msg_id = out["msg_id"]
        await asyncio.wait_for(asyncio.gather(*r.tasks), BOUND_S)
        assert len(r.delivered) == 1 and msg_id in r._forwarded_ids
        r.undelivered[msg_id] = {"sender": CLAUDE, "to": NAME, "text": "probe", "sent_at": time.time(),
                                 "outcome": "failed", "reported": False, "resent": False, "landed": False}
        again = await asyncio.wait_for(r._resend({"id": msg_id, "from": CLAUDE}), BOUND_S)
        assert again.get("ok") is True
        await asyncio.wait_for(asyncio.gather(*r.tasks), BOUND_S)
        assert len(r.delivered) == 1
        assert f"FORWARD-DUPLICATE-SKIPPED {msg_id}" in _log(tmp_path)

    asyncio.run(go())


def test_a_resend_of_an_unforwarded_id_forwards_the_answer_once(tmp_path, monkeypatch):
    async def go():
        async def adapter(peer, text):
            peer["on_echoed"]()
            return "the answer"

        r, home = _router(adapter, tmp_path, monkeypatch)
        r.undelivered["abc123abc123"] = {"sender": CLAUDE, "to": NAME, "text": "probe", "sent_at": time.time(),
                                         "outcome": "failed", "reported": False, "resent": False, "landed": False}
        out = await asyncio.wait_for(r._resend({"id": "abc123abc123", "from": CLAUDE}), BOUND_S)
        assert out.get("ok") is True
        await asyncio.wait_for(asyncio.gather(*r.tasks), BOUND_S)
        assert len(r.delivered) == 1 and "the answer" in r.delivered[0][2]
        assert "abc123abc123" in r._forwarded_ids

    asyncio.run(go())


def test_a_peer_that_already_answered_by_addressed_send_gets_no_second_copy(tmp_path, monkeypatch):
    async def go():
        async def adapter(peer, text):
            peer["on_echoed"]()
            for turn_set in r.addressed.get(NAME, ()):
                turn_set.add(CLAUDE)
            return "the answer"

        r, home = _router(adapter, tmp_path, monkeypatch)
        out = await asyncio.wait_for(_send(r), BOUND_S)
        await asyncio.wait_for(asyncio.gather(*r.tasks), BOUND_S)
        await r._journal_flush()
        assert r.delivered == []
        assert "DEDUP-ADDRESSED" in _log(tmp_path)
        assert out["msg_id"] not in r._forwarded_ids

    asyncio.run(go())


def test_an_unresolved_sender_journals_forwarded_false_with_a_reason_and_does_not_raise(tmp_path, monkeypatch):
    async def go():
        async def adapter(peer, text):
            peer["on_echoed"]()
            return "the answer"

        r, home = _router(adapter, tmp_path, monkeypatch, with_sender=False)
        out = await asyncio.wait_for(_send(r, sender="cli"), BOUND_S)
        msg_id = out["msg_id"]
        await asyncio.wait_for(asyncio.gather(*r.tasks), BOUND_S)
        await r._journal_flush()
        assert r.delivered == []
        [row] = _harvested(home)
        assert row["forwarded"] is False and row["reason"]
        assert f"HARVESTED {NAME} {msg_id} not-forwarded" in _log(tmp_path)
        assert msg_id not in r._forwarded_ids

    asyncio.run(go())


def test_a_delivery_exception_journals_forwarded_false_and_is_not_marked_forwarded(tmp_path, monkeypatch):
    async def go():
        async def adapter(peer, text):
            peer["on_echoed"]()
            return "the answer"

        r, home = _router(adapter, tmp_path, monkeypatch)

        async def boom(peer, endpoint, frame):
            raise OSError("pipe closed")

        monkeypatch.setattr(r, "_deliver_as_peer", boom)
        out = await asyncio.wait_for(_send(r), BOUND_S)
        await asyncio.wait_for(asyncio.gather(*r.tasks), BOUND_S)
        await r._journal_flush()
        [row] = _harvested(home)
        assert row["forwarded"] is False and "delivery failed" in row["reason"]
        assert out["msg_id"] not in r._forwarded_ids

    asyncio.run(go())


def test_the_forwarded_id_set_is_bounded(tmp_path, monkeypatch):
    async def go():
        async def adapter(peer, text):
            return "x"

        r, home = _router(adapter, tmp_path, monkeypatch)
        for i in range(pr.BOX_HISTORY_BOUND + 5):
            forward = r._forward_final_answer(NAME, CLAUDE, f"id{i}", sender_ep=CLAUDE_EP, return_name=CLAUDE,
                                              reply_to=None, origin_id=r._transport_identity(CLAUDE), addressed=set())
            assert await forward("answer") == ""
        assert len(r._forwarded_ids) == pr.BOX_HISTORY_BOUND

    asyncio.run(go())
