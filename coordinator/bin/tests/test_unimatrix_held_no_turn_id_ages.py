"""A held message on the STEER-SKIPPED no-turn-id path ages and notifies at its deliver_by, like a steer-refused sibling."""
import asyncio
import importlib.util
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
