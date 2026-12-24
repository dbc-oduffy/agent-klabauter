"""While a Codex holder is gone, a held message reads `receiver gone since <t>; will deliver on return` in --status and the held notice."""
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
if str(BIN) not in sys.path:
    sys.path.insert(0, str(BIN))

from _unimatrix import message_status as ms  # noqa: E402

THR = "01a1b6aa-0000-7000-8000-0000000000ee"
NAME = "codex-a"


def _load(filename, name):
    spec = importlib.util.spec_from_file_location(name, BIN / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


pr = _load("unimatrix-peer-router.py", "unimatrix_peer_router_holder_gone_status")


class Fake:
    async def adapter(self, peer, text):
        await asyncio.Event().wait()

    async def steer(self, peer, text):
        return None


@pytest.fixture
def home(tmp_path, monkeypatch):
    settings = tmp_path / "settings"
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings))
    return settings


def _router(tmp_path, monkeypatch):
    monkeypatch.setattr(pr, "codex_thread_metadata", lambda home, targets=None: {THR: {}})
    monkeypatch.setattr(pr, "codex_is_sendable_root", lambda row: True)
    fake = Fake()
    row = {"name": NAME, "vendor": "codex", "target": THR, "codexPid": 1, "tui": True}
    r = pr.Router([row], sessions_dir=tmp_path, state_dir=tmp_path, endpoint_dir=tmp_path,
                  adapters={"codex": fake.adapter, "codex_steer": fake.steer})
    monkeypatch.setattr(r, "peer_stale", lambda name: False)
    return r


def _rows(home):
    path = ms.codex_outcomes_path(home)
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def _cli_status(home, msg_id):
    env = {**os.environ, "COORDINATOR_SETTINGS_HOME": str(home)}
    done = subprocess.run([sys.executable, str(BIN / "unimatrix-send.py"), "--status", msg_id],
                          capture_output=True, text=True, env=env, timeout=60)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def test_holder_gone_journals_held_row_and_status_and_notice_say_receiver_gone(tmp_path, monkeypatch, home):
    async def go():
        monkeypatch.setattr(pr, "HOLD_BOUND_S", 60)
        r = _router(tmp_path, monkeypatch)
        await r._dispatch({"op": "send", "to": NAME, "text": "first", "as": "g-em"})
        resp = await r._dispatch({"op": "send", "to": NAME, "text": "second", "as": "g-em"})
        assert resp["held"] is True
        msg_id = resp["msg_id"]
        before = time.time()
        r._mark_holder_gone(NAME)
        await r._journal_flush()
        since = r.holder_gone_since[NAME]
        assert before <= since <= time.time()
        pending = r.codex_pending(NAME)
        assert pending["holder_gone_since"] == since
        assert "receiver gone since" in pending["deliver_when"] and "will deliver on return" in pending["deliver_when"]
        gone = [row for row in _rows(home) if row["msg_id"] == msg_id and row.get("outcome") == "holder-gone"]
        assert len(gone) == 1 and gone[0]["event"] == "held" and gone[0]["since"] == since
        for t in list(r.tasks) + list(r.age_tasks):
            t.cancel()
        await asyncio.gather(*r.tasks, *r.age_tasks, return_exceptions=True)
        return msg_id, since

    msg_id, since = asyncio.run(go())
    text = _cli_status(home, msg_id)
    assert "receiver gone since " + time.strftime("%H:%M:%S", time.localtime(since)) in text
    assert "will deliver on return" in text


def test_every_entry_into_dead_holders_stamps_since_and_return_clears_it(tmp_path, monkeypatch, home):
    async def go():
        r = _router(tmp_path, monkeypatch)
        r._mark_holder_gone(NAME)
        first = r.holder_gone_since[NAME]
        r._mark_holder_gone(NAME)
        assert r.holder_gone_since[NAME] == first
        r._clear_holder_gone(NAME)
        assert NAME not in r.dead_holders and NAME not in r.holder_gone_since
        assert "holder_gone_since" not in r.codex_pending(NAME)

    asyncio.run(go())
    src = (BIN / "unimatrix-peer-router.py").read_text(encoding="utf-8")
    assert src.count("self.dead_holders.add(") == 1
    assert src.count("self.dead_holders.discard(") == 1


def test_return_journals_a_plain_held_row_so_status_stops_reading_gone(tmp_path, monkeypatch, home):
    async def go():
        monkeypatch.setattr(pr, "HOLD_BOUND_S", 60)
        r = _router(tmp_path, monkeypatch)
        await r._dispatch({"op": "send", "to": NAME, "text": "first", "as": "g-em"})
        resp = await r._dispatch({"op": "send", "to": NAME, "text": "second", "as": "g-em"})
        r._mark_holder_gone(NAME)
        r._clear_holder_gone(NAME)
        await r._journal_flush()
        for t in list(r.tasks) + list(r.age_tasks):
            t.cancel()
        await asyncio.gather(*r.tasks, *r.age_tasks, return_exceptions=True)
        return resp["msg_id"]

    msg_id = asyncio.run(go())
    text = _cli_status(home, msg_id)
    assert "receiver gone" not in text
    assert "held at the router" in text


@pytest.mark.parametrize("held_outcome", [{}, {"outcome": "holder-gone", "since": 1000.0}])
def test_status_reads_a_dormant_expiry_as_expired_over_the_earlier_held_row(home, held_outcome) -> None:
    rows = [{"at": 1, "peer": "p", "msg_id": "bb22", "event": "held", **held_outcome},
            {"at": 2, "peer": "p", "msg_id": "bb22", "event": "failed", "outcome": ms.HELD_EXPIRED_DORMANT}]
    path = ms.codex_outcomes_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    text = _cli_status(home, "bb22")
    assert "expired: p took no turn within the hold" in text and "--resend" in text
    assert "lost" not in text


def test_describe_renders_gone_stage_and_a_live_held_row_is_unchanged(home):
    rows = [{"at": 1, "peer": "p", "msg_id": "aa11", "event": "held"}]
    path = ms.codex_outcomes_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(rows[0]) + "\n")
    assert ms.codex_stage(rows[0]) == "held"
    gone = {**rows[0], "outcome": "holder-gone", "since": 1000.0}
    assert ms.codex_stage(gone) == "gone"
    text = ms.describe(ms.lookup("aa11", home))
    assert "receiver gone" not in text and "held at the router" in text
