"""A message held for a Codex session by a prior router process is delivered or reported expired at that session's next turn boundary, and the journal only grows."""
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
X, Y, Z, W = "orphanx00001", "harvestd0002", "agedheld0003", "enqonly00004"
if str(BIN) not in sys.path:
    sys.path.insert(0, str(BIN))


def _load(filename, name):
    spec = importlib.util.spec_from_file_location(name, BIN / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


pr = _load("unimatrix-peer-router.py", "unimatrix_peer_router_held_backlog_drain")
message_status = pr._core_module("message_status")
journal = pr._core_module("journal")


def _seed_rows():
    """The journal a prior router left: X held (orphan), Y harvested, Z aged-held (handed to the app-server), W enqueued only."""
    t = time.time() - 600

    def row(i, mid, event, **extra):
        return {"at": t + i, "peer": NAME, "msg_id": mid, "event": event, **extra}

    return [row(0, X, "enqueued"), row(1, Y, "enqueued"), row(2, Z, "enqueued"), row(3, W, "enqueued"),
            row(4, X, "held"), row(5, Y, "harvested"), row(6, Z, "held", outcome=pr.AGED_OUTCOME)]


def _seed_log_lines():
    """The prior router's INBOUND lines: the only place an orphan's sender survives."""
    return [f"10:00:0{i} INBOUND {NAME} {mid} from={CLAUDE} received=10:00:0{i}" for i, mid in enumerate((X, Y, Z, W))]


def _spool_entry(mid=X, text=f"[{CLAUDE}] spooled held text"):
    return {"id": mid, "sender": CLAUDE, "received": time.time() - 600, "text": text}


def _build(tmp_path, monkeypatch, adapter, rows=(), log_lines=(), spool=()):
    """A Router over `tmp_path` with the journal, router log and held spool seeded BEFORE it is constructed; startup reconcile has run on return."""
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    monkeypatch.setattr(pr, "codex_thread_metadata", lambda h, targets=None: {THR: {}})
    monkeypatch.setattr(pr, "codex_is_sendable_root", lambda row: True)
    monkeypatch.setattr(pr._transport(), "endpoint_exists", lambda ep: True)
    sessions = tmp_path / "sessions"
    sessions.mkdir(exist_ok=True)
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    (sessions / "claude.json").write_text(json.dumps(
        {"pid": os.getpid(), "name": CLAUDE, "messagingSocketPath": CLAUDE_EP, "sessionId": "claude-sid",
         "startedAt": int(time.time() * 1000)}), encoding="utf-8")
    for r in rows:
        journal.append(message_status.codex_outcomes_path(), r)
    if log_lines:
        with open(state / "unimatrix-peer-router.log", "a", encoding="utf-8") as f:
            f.write("\n".join(log_lines) + "\n")
    for entry in spool:
        target = state / "held-spool" / f"{entry['id']}.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(entry), encoding="utf-8")
    r = pr.Router([{"name": NAME, "vendor": "codex", "target": THR, "codexPid": 1}],
                  sessions_dir=sessions, state_dir=state, endpoint_dir=tmp_path, adapters={"codex": adapter})
    monkeypatch.setattr(r, "peer_stale", lambda name: False)

    async def deliver(peer, endpoint, frame):
        return None

    monkeypatch.setattr(r, "_deliver_as_peer", deliver)
    reconcile = getattr(r, "_reconcile_held_backlog", None)
    if reconcile is not None and not _orphans(r):
        reconcile()
    return r


def _orphans(r):
    return list((r.outbox.get(NAME) or {}).get("orphans") or [])


def _orphan_ids(r):
    return [o["id"] for o in _orphans(r)]


def _journal_path():
    return message_status.codex_outcomes_path()


def _journal_rows():
    return [json.loads(line) for line in _journal_path().read_text(encoding="utf-8").splitlines() if line.strip()]


def _rows_for(mid, rows=None):
    return [r for r in (_journal_rows() if rows is None else rows) if r.get("msg_id") == mid]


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
    """Cancel the router's own timers so the test never waits out a bound."""
    pending = list(r.tasks)
    for task in pending:
        task.cancel()
    await asyncio.gather(*pending, return_exceptions=True)


def test_interface_the_drain_builds_to():
    """The names the router change builds to: reconcile and drain methods, the expiry outcome and the `expired` stage word."""
    assert callable(getattr(pr.Router, "_reconcile_held_backlog", None))
    assert callable(getattr(pr.Router, "_drain_orphans", None))
    assert getattr(pr, "HELD_EXPIRED_RESTART", None) == EXPIRED
    assert "expired" in message_status.CODEX_STAGE_WORDS


def test_orphan_is_untouched_until_the_peers_next_turn_boundary(tmp_path, monkeypatch):
    """AC1b/AC3: startup reconcile lists only X (Y harvested, Z aged-held, W enqueued-only are not orphans) and writes no journal row."""
    async def go():
        calls = []
        r = _build(tmp_path, monkeypatch, _turn_adapter(calls), _seed_rows(), _seed_log_lines())
        before = _journal_path().read_bytes()
        await _settle(r)
        after = _journal_path().read_bytes()
        out = (_orphans(r), before, after, len(calls))
        await _stop(r)
        return out

    orphans, before, after, n_calls = asyncio.run(go())
    assert [o["id"] for o in orphans] == [X]
    assert orphans[0]["sender"] == CLAUDE and orphans[0]["text"] is None and "received" in orphans[0]
    assert after == before and n_calls == 0


def test_textless_orphan_expires_once_at_the_boundary_and_is_reported_to_its_sender(tmp_path, monkeypatch):
    """AC1/AC1b/AC1c/AC2: one adapter turn fires the boundary; X gains one `failed` row (HELD_EXPIRED_RESTART), Y/Z/W gain none, the original sender's next send reports X, `resend` refuses it, no journal line is rewritten, and a second router makes no new orphan."""
    async def go():
        calls = []
        r = _build(tmp_path, monkeypatch, _turn_adapter(calls), _seed_rows(), _seed_log_lines())
        original = _journal_path().read_bytes()
        original_lines = len(_journal_rows())
        await r.turn(NAME, f"[{CLAUDE}] ping")
        await _settle(r)
        after = _journal_path().read_bytes()
        new_x = _rows_for(X)[2:]
        others = {mid: len(_rows_for(mid)) for mid in (Y, Z, W)}
        resp = await r._dispatch({"op": "send", "to": NAME, "text": "next", "as": CLAUDE})
        turns_before_resend = len(calls)
        resent = await r._resend({"op": "resend", "id": X, "from": CLAUDE})
        await _settle(r)
        entry = r.undelivered.get(X)
        x_after_resend = len(_rows_for(X))
        turns_after_resend = len(calls)
        await _stop(r)
        second = _build(tmp_path, monkeypatch, _turn_adapter([]))
        second_orphans = _orphan_ids(second)
        await _settle(second)
        rows_after_second = len(_rows_for(X))
        await _stop(second)
        return (original, original_lines, after, new_x, others, resp, resent, entry, x_after_resend,
                turns_before_resend, turns_after_resend, second_orphans, rows_after_second)

    (original, original_lines, after, new_x, others, resp, resent, entry, x_after_resend,
     turns_before, turns_after, second_orphans, rows_after_second) = asyncio.run(go())
    assert len(new_x) == 1, f"X needs exactly one terminal row at the boundary, found {new_x}"
    assert new_x[0]["event"] == "failed" and new_x[0].get("outcome") == EXPIRED and new_x[0]["peer"] == NAME
    assert message_status.codex_stage(new_x[0]) == "expired"
    assert message_status.lookup(X)["state"] == "not_handed"
    assert others == {Y: 2, Z: 2, W: 1}
    assert after.startswith(original) and len(_journal_rows()) >= original_lines + 1
    assert X in (resp.get("undelivered") or {}), f"the sender's next send must report X; got {resp}"
    assert resp["undelivered"][X]["outcome"] == EXPIRED and resp["undelivered"][X]["to"] == NAME
    assert entry is not None and entry["text"] is None
    assert resent.get("ok") is False
    assert turns_after == turns_before and x_after_resend == len(new_x) + 2
    assert second_orphans == [] and rows_after_second == x_after_resend


def test_orphans_also_drain_when_the_orphaned_peer_itself_sends(tmp_path, monkeypatch):
    """The `_annotate_send` seam: codex-a sending before any item runs is evidence of a live turn and drains X exactly once."""
    async def go():
        calls = []
        r = _build(tmp_path, monkeypatch, _turn_adapter(calls), _seed_rows(), _seed_log_lines())
        before = len(_rows_for(X))
        await r._dispatch({"op": "send", "to": CLAUDE, "text": "hello", "as": NAME})
        await _settle(r)
        first = _rows_for(X)
        await r._dispatch({"op": "send", "to": CLAUDE, "text": "again", "as": NAME})
        await _settle(r)
        second = _rows_for(X)
        resp = await r._dispatch({"op": "send", "to": NAME, "text": "next", "as": CLAUDE})
        await _stop(r)
        return before, first, second, resp, len(calls)

    before, first, second, resp, n_calls = asyncio.run(go())
    assert len(first) == before + 1 and first[-1]["event"] == "failed" and first[-1].get("outcome") == EXPIRED
    assert len(second) == len(first), "a second send by the same peer must not drain X again"
    assert X in (resp.get("undelivered") or {})


def test_spooled_orphan_is_coalesced_into_the_next_item_and_journalled_delivered(tmp_path, monkeypatch):
    """Spooled text survives the restart: X joins the next item's text, gains injected/harvested rows and no `failed` row, and its spool entry is cleared."""
    async def go():
        calls = []
        r = _build(tmp_path, monkeypatch, _turn_adapter(calls), _seed_rows(), _seed_log_lines(), [_spool_entry()])
        orphans = list(_orphans(r))
        spool_file = Path(r.state_dir) / "held-spool" / f"{X}.json"
        before = _journal_path().read_bytes()
        await asyncio.sleep(TURN_S * 3)
        untouched = _journal_path().read_bytes() == before
        await r.turn(NAME, f"[{CLAUDE}] ping")
        await _settle(r)
        await _settle(r)
        out = (orphans, untouched, list(calls), _rows_for(X)[2:], spool_file.exists(), dict(r.undelivered))
        await _stop(r)
        return out

    orphans, untouched, calls, new_x, spool_left, undelivered = asyncio.run(go())
    assert [o["id"] for o in orphans] == [X] and orphans[0]["text"] == f"[{CLAUDE}] spooled held text"
    assert untouched
    assert any("spooled held text" in c for c in calls), f"X's spooled text never reached the peer: {calls}"
    assert new_x and {r["event"] for r in new_x} <= {"injected", "harvested"} and "failed" not in {r["event"] for r in new_x}
    assert not spool_left and X not in undelivered


def test_no_journal_line_is_removed_or_rewritten(tmp_path, monkeypatch):
    """AC2: after reconcile and a drain, the original journal bytes are a strict prefix of the file."""
    async def go():
        calls = []
        r = _build(tmp_path, monkeypatch, _turn_adapter(calls), _seed_rows(), _seed_log_lines())
        original = _journal_path().read_bytes()
        await r.turn(NAME, f"[{CLAUDE}] ping")
        await _settle(r)
        after = _journal_path().read_bytes()
        await _stop(r)
        return original, after

    original, after = asyncio.run(go())
    assert after.startswith(original) and len(after) > len(original)
