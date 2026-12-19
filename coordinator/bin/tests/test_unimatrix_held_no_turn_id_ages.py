"""A held message on the STEER-SKIPPED no-turn-id path ages and notifies at its deliver_by, like a steer-refused sibling."""
import asyncio
import importlib.util
import json
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

BIN = Path(__file__).resolve().parents[1]
THR = "01a1b6aa-0000-7000-8000-0000000000dd"
NAME = "codex-a"


def _load(filename, name):
    spec = importlib.util.spec_from_file_location(name, BIN / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


pr = _load("unimatrix-peer-router.py", "unimatrix_peer_router_no_turn_id_ages")


class Fake:
    """Codex peer whose steer finds no turn (None) and whose enqueued item `mode` decides: 'hang' never echoes or returns, 'return' returns without an echo."""

    def __init__(self, mode):
        self.mode, self.calls = mode, []

    async def adapter(self, peer, text):
        self.calls.append(text)
        if peer["on_queued"] is not None:
            peer["on_queued"]()
        if self.mode == "hang":
            await asyncio.Event().wait()
        return "queued-no-echo"

    async def steer(self, peer, text):
        return None


def _router(fake, tmp_path, monkeypatch, tui=True):
    monkeypatch.setattr(pr, "codex_thread_metadata", lambda home, targets=None: {THR: {}})
    monkeypatch.setattr(pr, "codex_is_sendable_root", lambda row: True)
    row = {"name": NAME, "vendor": "codex", "target": THR, "codexPid": 1}
    if tui:
        row["tui"] = True
    r = pr.Router([row], sessions_dir=tmp_path, state_dir=tmp_path, endpoint_dir=tmp_path,
                  adapters={"codex": fake.adapter, "codex_steer": fake.steer})
    monkeypatch.setattr(r, "peer_stale", lambda name: False)
    return r


def _send(r, text):
    return r._dispatch({"op": "send", "to": NAME, "text": text, "as": "g-em"})


def _log(tmp_path):
    return (tmp_path / "unimatrix-peer-router.log").read_text(encoding="utf-8")


async def _drain(r):
    for t in list(r.tasks) + list(r.age_tasks):
        t.cancel()
    await asyncio.gather(*r.tasks, *r.age_tasks, return_exceptions=True)


@pytest.mark.parametrize("mode", ["hang", "return"])
def test_no_turn_id_held_message_ages_and_is_recorded_undelivered_at_its_bound(tmp_path, monkeypatch, mode):
    async def go():
        monkeypatch.setattr(pr, "HOLD_BOUND_S", 0.05)
        monkeypatch.setattr(pr, "INFLIGHT_AGE_BOUND_S", 0.3)
        fake = Fake(mode)
        r = _router(fake, tmp_path, monkeypatch)
        resp = await _send(r, "hello")
        assert resp["held"] is True
        assert f" STEER-SKIPPED {NAME} {resp['msg_id']} no-turn-id" in _log(tmp_path)
        await asyncio.sleep(1.0)
        log = _log(tmp_path)
        await _drain(r)
        return resp["msg_id"], log, r

    msg_id, log, r = asyncio.run(go())
    assert "INFLIGHT-AGED" in log and f"UNDELIVERED-RECORDED {NAME} {msg_id}" in log, log
    assert msg_id in r.undelivered


class RunningFake(Fake):
    """A Fake whose steer finds no turn on the control socket (and says why) while `running` answers codex_running."""

    def __init__(self, running):
        super().__init__("hang")
        self.running = running

    async def steer(self, peer, text):
        peer["steer_outcome"]["reason"] = "no-running-turn"
        return None

    async def codex_running(self, peer):
        return self.running


def _running_router(fake, tmp_path, monkeypatch):
    r = _router(fake, tmp_path, monkeypatch)
    r.adapters["codex_running"] = fake.codex_running
    return r


def test_a_no_turn_id_steer_with_a_running_turn_stays_held_claimable_and_logs_why(tmp_path, monkeypatch):
    async def go():
        monkeypatch.setattr(pr, "HOLD_BOUND_S", 0.05)
        monkeypatch.setattr(pr, "HOOK_POLL_S", 0.02)
        monkeypatch.setattr(pr, "INFLIGHT_AGE_BOUND_S", 30)
        fake = RunningFake(True)
        r = _running_router(fake, tmp_path, monkeypatch)
        resp = await _send(r, "hello")
        assert resp["held"] is True and fake.calls == []
        assert f" STEER-SKIPPED {NAME} {resp['msg_id']} no-turn-id no-running-turn" in _log(tmp_path)
        await asyncio.sleep(0.4)  # well past the hold bound: the running turn keeps the message in the spool
        assert fake.calls == [] and (tmp_path / "held-spool" / f"{resp['msg_id']}.json").exists()
        assert [m["id"] for m in r.outbox[NAME]["held"]] == [resp["msg_id"]]
        fake.running = False
        for _ in range(100):
            if fake.calls:
                break
            await asyncio.sleep(0.02)
        await _drain(r)
        return fake.calls

    assert len(asyncio.run(go())) == 1  # flushed once the turn ended


def test_a_held_message_past_the_age_bound_is_reported_to_its_sender_once_while_the_turn_runs(tmp_path, monkeypatch):
    async def go():
        monkeypatch.setattr(pr, "HOLD_BOUND_S", 0.05)
        monkeypatch.setattr(pr, "HOOK_POLL_S", 0.02)
        monkeypatch.setattr(pr, "INFLIGHT_AGE_BOUND_S", 0.2)
        fake = RunningFake(True)
        r = _running_router(fake, tmp_path, monkeypatch)
        notices = []
        real = r._dispatch

        async def dispatch(req):
            if req.get("engine_notice"):
                notices.append(req)
                return {"ok": True}
            return await real(req)

        r._dispatch = dispatch
        resp = await _send(r, "hello there")
        await asyncio.sleep(0.8)
        row = json.loads((tmp_path / "held-spool" / f"{resp['msg_id']}.json").read_text(encoding="utf-8"))
        await _drain(r)
        return notices, row, fake.calls

    notices, row, calls = asyncio.run(go())
    assert len(notices) == 1 and notices[0]["to"] == "g-em" and calls == []
    text = notices[0]["text"]
    assert "not read" in text and "still pending" in text and "Do not resend" in text and "hello there" in text
    assert isinstance(row["reported_at"], float)  # a restart reads it and does not repeat the notice
