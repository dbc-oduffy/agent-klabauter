"""A busy Codex peer's held message is read once: through hold, age-out, send, late echo and a router restart, by hook or by send reply.

Drives the real Router through `_serve_ctl` over a real held spool and the real unimatrix-codex-held-drain.py claim; only the Codex app-server is faked."""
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
THR = "01a1b6aa-0000-7000-8000-0000000000e2"
NAME = "codex-a"
CLAUDE, CLAUDE_EP = "claude-sender", "/tmp/cc-test/claude-sender.sock"
BUSY, TOKEN = "tok-busy-7f3a", "tok-held-91c2"
if str(BIN) not in sys.path:
    sys.path.insert(0, str(BIN))


def _load(filename, name):
    spec = importlib.util.spec_from_file_location(name, BIN / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


pr = _load("unimatrix-peer-router.py", "unimatrix_peer_router_held_inbox_e2e")
drain_mod = _load("unimatrix-codex-held-drain.py", "unimatrix_codex_held_drain_e2e")
message_status = pr._core_module("message_status")


class Server:
    """The Codex app-server: a native queue that lists and deletes entries, and a rollout of the turns that started.

    A queued entry becomes a turn only in `run_turn`, so a deleted entry never echoes. `mode` is what the withdraw call answers: `real` acts on the queue, `unknown` changes nothing."""

    def __init__(self):
        self.queue, self.rollout, self.mode, self.running, self.n = [], [], "unknown", True, 0

    async def adapter(self, peer, text):
        self.n += 1
        entry = {"cid": f"cid-{self.n}", "text": text, "started": asyncio.get_running_loop().create_future()}
        self.queue.append(entry)
        peer["on_client_id"](entry["cid"])
        if peer["on_queued"] is not None:
            peer["on_queued"]()
        await entry["started"]
        peer["on_echoed"]()
        return "reply"

    async def steer(self, peer, text):
        return None

    async def withdraw(self, peer, ids, since=None, timeout=1.0):
        if self.mode == "unknown":
            return {i: "unknown" for i in ids}
        out = {}
        for cid in ids:
            hit = [e for e in self.queue if e["cid"] == cid]
            if hit:
                self.queue.remove(hit[0])
                out[cid] = "withdrawn"
            else:
                out[cid] = "delivered" if any(r["cid"] == cid for r in self.rollout) else "absent"
        return out

    async def codex_running(self, peer):
        return self.running

    async def run_turn(self):
        """Start the oldest queued entry as a turn."""
        if self.queue:
            entry = self.queue.pop(0)
            self.rollout.append(entry)
            if not entry["started"].done():
                entry["started"].set_result(None)
        await asyncio.sleep(0.05)


class Peer:
    """What the Codex session was given: hook outputs and send replies, plus the server's started turns."""

    def __init__(self, server):
        self.server, self.hooks, self.replies = server, [], []

    def copies(self, token) -> int:
        return (sum(h.count(token) for h in self.hooks) + sum(r.count(token) for r in self.replies)
                + sum(e["text"].count(token) for e in self.server.rollout))


class _Reader:
    def __init__(self, line):
        self.line = line

    async def readline(self):
        return self.line


class _Writer:
    def __init__(self, fail=False, on_write=None):
        self.fail, self.on_write, self.out = fail, on_write, []

    def write(self, data):
        if self.on_write is not None:
            self.on_write()
        self.out.append(data)

    async def drain(self):
        if self.fail:
            raise ConnectionResetError("client gone")

    def close(self):
        pass


class Rig:
    """One router over `tmp_path`; `restart()` builds a second one on the same state dir."""

    def __init__(self, tmp_path, monkeypatch, server):
        self.tmp_path, self.monkeypatch, self.server = tmp_path, monkeypatch, server
        self.peer, self.frames, self.r = Peer(server), [], None
        self.home = tmp_path / "home"
        monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(self.home))
        monkeypatch.setenv("CODEX_THREAD_ID", THR)
        (self.home / "host-sessions" / "codex").mkdir(parents=True)
        (self.home / "host-sessions" / "codex" / f"{THR}.json").write_text(json.dumps({"name": NAME}), encoding="utf-8")
        monkeypatch.setattr(pr, "HOLD_BOUND_S", 0.1)
        monkeypatch.setattr(pr, "INFLIGHT_AGE_BOUND_S", 0.4)
        monkeypatch.setattr(pr, "HOOK_POLL_S", 0.05)
        monkeypatch.setattr(pr, "ABSENT_CONFIRM_S", 0.05)
        self.build()

    def build(self):
        state = self.home / "unimatrix" / "router"
        state.mkdir(parents=True, exist_ok=True)
        monkeypatch = self.monkeypatch
        monkeypatch.setattr(pr, "codex_thread_metadata", lambda h, targets=None: {THR: {}})
        monkeypatch.setattr(pr, "codex_is_sendable_root", lambda row: True)
        monkeypatch.setattr(pr._transport(), "endpoint_exists", lambda ep: True)
        sessions = self.tmp_path / "sessions"
        sessions.mkdir(exist_ok=True)
        (sessions / "claude.json").write_text(json.dumps(
            {"pid": os.getpid(), "name": CLAUDE, "messagingSocketPath": CLAUDE_EP, "sessionId": "claude-sid",
             "startedAt": int(time.time() * 1000)}), encoding="utf-8")
        s = self.server
        r = self.r = pr.Router([{"name": NAME, "vendor": "codex", "target": THR, "codexPid": 1}],
                               sessions_dir=sessions, state_dir=state, endpoint_dir=self.tmp_path,
                               adapters={"codex": s.adapter, "codex_steer": s.steer, "codex_withdraw": s.withdraw,
                                         "codex_running": s.codex_running})
        monkeypatch.setattr(r, "peer_stale", lambda name: False)

        async def transport(source, to, text, **kwargs):
            self.frames.append(f"{to}: {text}")
            return {"ok": True}

        monkeypatch.setattr(r, "_transport_send_to_session", transport)  # the notice's wire leg: a real transport face needs a live router lease
        r._reconcile_held_backlog()

    async def stop(self):
        pending = [*self.r.tasks, *self.r.age_tasks]
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)

    async def restart(self):
        await self.stop()
        self.build()

    @property
    def spool(self) -> Path:
        return self.home / "unimatrix" / "router" / "held-spool"

    def rows(self, suffix=None):
        return sorted(p.name for p in self.spool.glob("*" if suffix is None else f"*{suffix}"))

    def journal(self, mid=None):
        path = message_status.codex_outcomes_path()
        out = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()] if path.exists() else []
        return [r for r in out if mid is None or r.get("msg_id") == mid]

    def delivered_rows(self, mid):
        """The delivery rows of `mid`; a hook claim is written by the hook drain and again by the router that sees its `.hooked` row, so equal rows count once."""
        rows = [r for r in self.journal(mid) if r["event"] in ("injected", "delivered-hook")]
        return list({(r["event"], r.get("outcome")): r for r in rows}.values())

    def notices(self, mid) -> int:
        return sum(1 for f in self.frames if f"not read: your message {mid}" in f)

    def log(self) -> str:
        path = Path(self.r.log_path)
        return path.read_text(encoding="utf-8") if path.exists() else ""

    async def send_busy_and_held(self):
        """The peer is mid-turn: one message is queued natively and unechoed, a second is held behind it. Returns the held id."""
        r = self.r
        self.busy = asyncio.ensure_future(r._dispatch({"op": "send", "to": NAME, "text": BUSY, "as": CLAUDE}))
        await _until(lambda: r.outbox.get(NAME) and r.outbox[NAME]["inflight"] is not None)
        self.busy_id = r.outbox[NAME]["inflight"]["msgs"][0]["id"]
        resp = await r._dispatch({"op": "send", "to": NAME, "text": TOKEN, "as": CLAUDE})
        assert resp["ok"] and resp["held"] is True
        [held] = r.outbox[NAME]["held"]
        assert (self.spool / f"{held['id']}.json").exists()
        return held["id"]

    async def age_out(self, mid):
        """Wait until the held message's own native item aged out: it is `.flushed`, listed under aged, and its sender was told."""
        r = self.r
        await _until(lambda: any(m["id"] == mid for it in r.outbox[NAME].get("aged", ()) for m in it["msgs"])
                     and self.notices(mid) == 1 and self.notices(self.busy_id) == 1)
        assert (self.spool / f"{mid}.flushed").exists() and not (self.spool / f"{mid}.json").exists()
        assert "INFLIGHT-AGED" in self.log() and "UNDELIVERED-RECORDED" in self.log()

    async def peer_send(self, fail=False, between=None):
        """The peer's own unimatrix-send, through `_serve_ctl`; the reply counts for the peer only when it was written."""
        line = (json.dumps({"op": "send", "to": "nobody", "text": "x", "as": NAME}) + "\n").encode()
        writer = _Writer(fail=fail, on_write=between)
        await self.r._serve_ctl(_Reader(line), writer)
        reply = json.loads(writer.out[-1]) if writer.out else {}
        if not fail:
            self.peer.replies.append(reply.get("held_for_you", ""))
        await self.r._journal_flush()
        return reply

    def hook(self, check_mid=None):
        """The PostToolUse hook: the real drain claims, its answer is written to the peer, then the claim settles. `check_mid`'s journal is read between claim and settle."""
        text, claim = drain_mod.drain_for_response({"session_id": THR})
        if claim is None:
            return None
        if check_mid is not None:
            assert not self.delivered_rows(check_mid), "the journal says delivered before the hook answer was written"
        self.peer.hooks.append(text)
        claim.settle()
        return claim

    async def settle_journal(self):
        await asyncio.sleep(0.1)
        await self.r._journal_flush()


async def _until(pred, timeout=10.0):
    end = time.time() + timeout
    while not pred():
        assert time.time() < end, "condition not reached"
        await asyncio.sleep(0.01)


def _run(coro):
    asyncio.run(coro)


def _no_second_copy(rig, mid):
    for token in (BUSY, TOKEN):
        assert rig.peer.copies(token) == 1, f"{token} reached the peer {rig.peer.copies(token)} times"
    assert len(rig.delivered_rows(mid)) == 1, rig.delivered_rows(mid)
    assert rig.notices(mid) == 1 and rig.notices(rig.busy_id) == 1


def _assert_not_delivered(rig, mid):
    assert not rig.delivered_rows(mid), "the journal says delivered before the send reply was written"


def test_a_held_message_that_aged_out_is_in_the_reply_of_the_peers_own_send(tmp_path, monkeypatch):
    async def go():
        rig = Rig(tmp_path, monkeypatch, Server())
        mid = await rig.send_busy_and_held()
        await rig.age_out(mid)
        assert rig.peer.copies(TOKEN) == 0 and rig.server.running is True
        rig.server.mode = "real"
        reply = await rig.peer_send(between=lambda: _assert_not_delivered(rig, mid))
        assert TOKEN in reply["held_for_you"] and BUSY in reply["held_for_you"] and mid in reply["held_for_you_ids"]
        await rig.server.run_turn()
        await rig.settle_journal()
        _no_second_copy(rig, mid)
        assert rig.delivered_rows(mid)[0].get("outcome") == pr.HANDED_ON_SEND and rig.rows() == []
        await rig.stop()

    _run(go())


def test_a_late_native_echo_after_the_send_adds_no_second_copy_and_no_second_delivery_row(tmp_path, monkeypatch):
    async def go():
        rig = Rig(tmp_path, monkeypatch, Server())
        mid = await rig.send_busy_and_held()
        await rig.age_out(mid)
        items = [it for it in rig.r.outbox[NAME]["aged"]]
        assert items
        rig.server.mode = "real"
        reply = await rig.peer_send()
        assert TOKEN in reply["held_for_you"]
        assert rig.server.queue == [], "the native copies were deleted before the text was offered"
        await rig.server.run_turn()  # the native turn that would have echoed late finds nothing queued
        for item in items:
            rig.r._on_echo(NAME, item)  # and a forced echo of the old item changes nothing
        await rig.settle_journal()
        _no_second_copy(rig, mid)
        assert "LATE-ECHO" not in rig.log() and "INJECTED" not in rig.log()
        await rig.stop()

    _run(go())


@pytest.mark.parametrize("offer", ["hook", "send"])
def test_a_router_restart_between_age_out_and_the_offer_loses_nothing_and_repeats_no_notice(tmp_path, monkeypatch, offer):
    async def go():
        rig = Rig(tmp_path, monkeypatch, Server())
        mid = await rig.send_busy_and_held()
        await rig.age_out(mid)
        await rig.r._journal_flush()
        rig.server.mode = "real"
        await rig.restart()
        assert rig.r.outbox[NAME]["orphans"], "the aged row survived the restart"
        if offer == "send":
            reply = await rig.peer_send(between=lambda: _assert_not_delivered(rig, mid))
            assert TOKEN in reply["held_for_you"] and BUSY in reply["held_for_you"]
        else:
            rig.r._drain_orphans(NAME)  # the offer point a new router needs before a row is claimable: its next inbound or turn boundary
            await _until(lambda: (rig.spool / f"{mid}.json").exists())
            assert rig.hook(check_mid=mid) is not None
            assert TOKEN in rig.peer.hooks[-1]
        await rig.server.run_turn()
        await rig.settle_journal()
        _no_second_copy(rig, mid)
        await rig.stop()

    _run(go())


def test_a_withdraw_that_answers_unknown_then_a_restart_then_the_native_turn_gives_one_copy(tmp_path, monkeypatch):
    async def go():
        rig = Rig(tmp_path, monkeypatch, Server())
        mid = await rig.send_busy_and_held()
        await rig.age_out(mid)
        await rig.r._journal_flush()
        await rig.restart()
        assert rig.server.mode == "unknown"
        reply = await rig.peer_send()  # offered nothing new: the native copy is still the one offer
        assert "held_for_you" not in reply and rig.hook() is None
        assert rig.peer.copies(TOKEN) == 0
        await rig.server.run_turn()  # busy
        await rig.server.run_turn()  # the held text
        assert rig.peer.copies(TOKEN) == 1 and rig.peer.copies(BUSY) == 1
        rig.server.mode = "real"
        reply = await rig.peer_send()  # the withdraw now reads the turn as delivered
        assert "held_for_you" not in reply and rig.hook() is None
        await rig.settle_journal()
        _no_second_copy(rig, mid)
        assert rig.rows() == []
        await rig.stop()

    _run(go())


def test_a_send_reply_that_cannot_be_written_leaves_the_text_for_the_next_hook_call(tmp_path, monkeypatch):
    async def go():
        rig = Rig(tmp_path, monkeypatch, Server())
        mid = await rig.send_busy_and_held()
        await rig.age_out(mid)
        rig.server.mode = "real"
        reply = await rig.peer_send(fail=True)
        assert TOKEN in reply["held_for_you"], "the router built the reply"
        assert rig.peer.copies(TOKEN) == 0 and not rig.delivered_rows(mid), "an unwritten reply is not a delivery"
        assert (rig.spool / f"{mid}.json").exists()
        assert rig.hook(check_mid=mid) is not None and TOKEN in rig.peer.hooks[-1]
        await rig.server.run_turn()
        await rig.settle_journal()
        _no_second_copy(rig, mid)
        await rig.stop()

    _run(go())


def test_a_session_that_ended_keeps_the_holder_gone_outcome_and_its_sender_gets_no_unread_notice(tmp_path, monkeypatch):
    async def go():
        rig = Rig(tmp_path, monkeypatch, Server())
        mid = await rig.send_busy_and_held()
        rig.r._mark_holder_gone(NAME)
        await rig.r._journal_flush()
        assert [r for r in rig.journal(mid) if r.get("outcome") == pr.HOLDER_GONE_OUTCOME]
        await asyncio.sleep(pr.INFLIGHT_AGE_BOUND_S * 3)
        await rig.r._journal_flush()
        assert rig.notices(mid) == 0 and rig.notices(rig.busy_id) == 0
        assert "NOT-READ-REPORTED" not in rig.log() and not rig.delivered_rows(mid)
        assert rig.peer.copies(TOKEN) == 0
        await rig.stop()

    _run(go())
