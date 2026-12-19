"""A steer that finds no running turn wakes an idle Codex thread with turn/start instead of holding the message."""
import asyncio
import importlib.util
import sys
from pathlib import Path

BIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_unimatrix_codex_held_steer import Fake, NAME, _drain, _log, _router, _send, _spin  # noqa: E402


def _load(filename, name):
    spec = importlib.util.spec_from_file_location(name, BIN / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TurnNotStarted(RuntimeError):
    pass


def test_an_idle_steer_miss_starts_the_turn_and_holds_nothing(tmp_path, monkeypatch):
    async def go():
        fake = Fake(steer_result=None)
        turn_end = asyncio.Event()
        calls = []

        async def wake(peer, text, track=None, on_reply=None):
            calls.append(text)

            async def turn():
                await turn_end.wait()
                await on_reply("final")

            track(asyncio.get_running_loop().create_task(turn()))
            return True

        r = _router(fake, tmp_path, monkeypatch, wake=wake)
        first = asyncio.create_task(_send(r, "one"))
        await _spin()
        resp = await asyncio.wait_for(_send(r, "two"), 5)  # returns while the woken turn is still running
        assert resp["ok"] and resp["injected"] is True and "held" not in resp and "deliver_by" not in resp
        assert not turn_end.is_set() and len(calls) == 1 and "two" in calls[0]
        assert r.outbox[NAME]["held"] == []
        log = _log(tmp_path)
        assert f" IDLE-WOKEN {NAME} {resp['msg_id']} " in log and "STEER-SKIPPED" not in log
        turn_end.set()
        await _spin()
        assert "FINAL-ANSWER-NOT-FORWARDED" in _log(tmp_path)
        await fake.run_turn()
        await first
        await _drain(r)

    asyncio.run(go())


def test_a_turn_not_started_keeps_the_hold(tmp_path, monkeypatch):
    async def go():
        fake = Fake(steer_result=None)

        async def wake(peer, text, track=None, on_reply=None):
            raise TurnNotStarted("turn/start refused")

        r = _router(fake, tmp_path, monkeypatch, wake=wake)
        first = asyncio.create_task(_send(r, "one"))
        await _spin()
        resp = await _send(r, "two")
        assert resp.get("held") is True and "deliver_by" in resp
        log = _log(tmp_path)
        assert f" IDLE-WAKE-FAILED {NAME} {resp['msg_id']} TurnNotStarted" in log
        assert f" STEER-SKIPPED {NAME} {resp['msg_id']} no-turn-id" in log and "IDLE-WOKEN" not in log
        await fake.run_turn()
        await _spin()
        await fake.run_turn()
        await first
        await _drain(r)

    asyncio.run(go())


def test_a_running_turn_race_keeps_the_hold_with_deliver_by(tmp_path, monkeypatch):
    async def go():
        fake = Fake(steer_result=None)

        async def wake(peer, text, track=None, on_reply=None):
            return None

        r = _router(fake, tmp_path, monkeypatch, wake=wake)
        first = asyncio.create_task(_send(r, "one"))
        await _spin()
        resp = await _send(r, "two")
        assert resp.get("held") is True and "deliver_by" in resp
        assert "IDLE-WOKEN" not in _log(tmp_path)
        await fake.run_turn()
        await _spin()
        await fake.run_turn()
        await first
        await _drain(r)

    asyncio.run(go())


def test_the_codex_wake_adapter_returns_true_at_turn_start_and_raises_when_it_fails(monkeypatch):
    pr = _load("unimatrix-peer-router.py", "unimatrix_peer_router_wake")
    codex = _load("unimatrix-peer-codex.py", "unimatrix_peer_codex_wake")
    wake = pr.default_adapters()["codex_wake"]
    monkeypatch.setattr(pr, "_load", lambda filename, name: codex, raising=False)
    monkeypatch.setattr(codex, "_tui_session_endpoint", lambda thread, cwd: "/tmp/private.sock")
    release = asyncio.Event()

    async def idle_turn(sock, thread_id, text, timeout=None, on_queued=None, on_echoed=None):
        on_queued()
        await release.wait()
        return "final"

    async def failing(sock, thread_id, text, timeout=None, on_queued=None, on_echoed=None):
        raise codex.TurnNotStarted("no")

    async def go():
        tracked, replies = [], []

        async def on_reply(text):
            replies.append(text)

        monkeypatch.setattr(codex, "start_idle_turn", idle_turn)
        peer = {"target": "t", "tui": True, "cwd": "/x"}
        assert await asyncio.wait_for(wake(peer, "hi", track=tracked.append, on_reply=on_reply), 5) is True
        assert len(tracked) == 1 and not tracked[0].done()
        release.set()
        await tracked[0]
        assert replies == ["final"]
        monkeypatch.setattr(codex, "start_idle_turn", failing)
        try:
            await wake(peer, "hi", track=tracked.append, on_reply=on_reply)
        except codex.TurnNotStarted:
            return
        raise AssertionError("TurnNotStarted was swallowed")

    asyncio.run(go())
