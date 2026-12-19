"""A Codex peer's send back to the sender of a message it was handed journals `replied`, and `unimatrix-send.py --status <id>` reads replied."""
import asyncio
import importlib.util
import json
import os
import subprocess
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


pr = _load("unimatrix-peer-router.py", "unimatrix_peer_router_held_replied")
A, B, C = "codex-a", "codex-b", "codex-c"
TARGETS = {A: "01a1b6aa-0000-7000-8000-0000000000a1", B: "01a1b6aa-0000-7000-8000-0000000000b2",
           C: "01a1b6aa-0000-7000-8000-0000000000c3"}


class Fake:
    """A Codex adapter that echoes a queued turn only when `run_turn` is called."""

    def __init__(self):
        self.queue = []

    async def adapter(self, peer, text):
        started = asyncio.get_running_loop().create_future()
        self.queue.append(started)
        if peer["on_queued"] is not None:
            peer["on_queued"]()
        await started
        peer["on_echoed"]()
        return "reply"

    async def steer(self, peer, text):
        return None

    async def run_turn(self):
        self.queue.pop(0).set_result(None)
        await _spin()


async def _spin(n=40):
    for _ in range(n):
        await asyncio.sleep(0)


async def _until(pred, timeout=10.0):
    end = time.time() + timeout
    while not pred():
        assert time.time() < end, "condition not reached"
        await asyncio.sleep(0.01)


async def _journal_settled(r):
    await _until(lambda: not getattr(r, "_journal_pending", None))


def _router(fake, tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setattr(pr, "codex_thread_metadata", lambda home, targets=None: {t: {} for t in TARGETS.values()})
    monkeypatch.setattr(pr, "codex_is_sendable_root", lambda row: True)
    r = pr.Router([{"name": n, "vendor": "codex", "target": t, "codexPid": i}
                   for i, (n, t) in enumerate(TARGETS.items(), start=1)],
                  sessions_dir=tmp_path, state_dir=tmp_path, endpoint_dir=tmp_path,
                  adapters={"codex": fake.adapter, "codex_steer": fake.steer})
    monkeypatch.setattr(r, "peer_stale", lambda name: False)
    return r


def _send(r, text, sender, to):
    return r._dispatch({"op": "send", "to": to, "text": text, "as": sender})


def _rows(tmp_path, msg_id):
    path = ms.codex_outcomes_path(tmp_path / "settings")
    if not path.exists():
        return []
    return [row for row in map(json.loads, path.read_text().splitlines()) if row.get("msg_id") == msg_id]


def _status(tmp_path, msg_id):
    env = {**os.environ, "COORDINATOR_SETTINGS_HOME": str(tmp_path / "settings")}
    done = subprocess.run([sys.executable, str(BIN / "unimatrix-send.py"), "--status", msg_id],
                          capture_output=True, text=True, env=env, timeout=60)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


async def _deliver_from(r, fake, sender):
    """Send one message `sender` -> A and let A's turn echo it; returns its id."""
    task = asyncio.create_task(_send(r, "question", sender, A))
    await _until(lambda: fake.queue)
    await fake.run_turn()
    await task
    return next(iter(r.outbox[A]["evidence"]))


def test_a_reply_to_the_original_sender_journals_replied_and_status_reads_replied(tmp_path, monkeypatch):
    async def go():
        fake = Fake()
        r = _router(fake, tmp_path, monkeypatch)
        mid = await _deliver_from(r, fake, B)
        await _journal_settled(r)
        assert "replied" not in [x["event"] for x in _rows(tmp_path, mid)]
        assert not _status(tmp_path, mid).startswith("replied")
        resp = await _send(r, "answer", A, B)
        assert resp["ok"] is True
        await _journal_settled(r)
        rows = _rows(tmp_path, mid)
        assert rows[-1]["event"] == "replied" and rows[-1]["reply_to"] == B and rows[-1]["peer"] == A
        assert _status(tmp_path, mid).startswith("replied")
        assert mid not in r.outbox[A]["senders"]
        await _send(r, "again", A, B)
        await _journal_settled(r)
        assert [x["event"] for x in _rows(tmp_path, mid)].count("replied") == 1
    asyncio.run(go())


def test_a_send_to_a_third_party_never_journals_replied(tmp_path, monkeypatch):
    async def go():
        fake = Fake()
        r = _router(fake, tmp_path, monkeypatch)
        mid = await _deliver_from(r, fake, B)
        await _send(r, "unrelated", A, C)
        await _journal_settled(r)
        assert "replied" not in [x["event"] for x in _rows(tmp_path, mid)]
        assert not _status(tmp_path, mid).startswith("replied")
        assert r.outbox[A]["senders"][mid] == B
    asyncio.run(go())


def test_an_id_never_handed_to_the_replier_is_never_replied(tmp_path, monkeypatch):
    async def go():
        fake = Fake()
        r = _router(fake, tmp_path, monkeypatch)
        first = asyncio.create_task(_send(r, "one", B, A))
        await _until(lambda: fake.queue)
        held = await _send(r, "two", B, A)
        assert held["held"] is True
        [held_id] = [m["id"] for m in r.outbox[A]["held"]]
        await _send(r, "answer", A, B)
        await _journal_settled(r)
        events = [x["event"] for x in _rows(tmp_path, held_id)]
        assert "replied" not in events
        await fake.run_turn()
        await first
    asyncio.run(go())


def test_a_replied_row_ranks_above_queued_in_the_status_reader(tmp_path):
    path = ms.codex_outcomes_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [{"peer": A, "msg_id": "abc123def456", "event": "injected", "at": 1},
            {"peer": A, "msg_id": "abc123def456", "event": "replied", "reply_to": B, "at": 2}]
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    assert ms.lookup("abc123def456", tmp_path)["state"] == "replied"
