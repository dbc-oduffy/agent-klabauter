"""A held send whose idle-wake fired prints `waking`, and `--status <msg_id>` reads the `woken` stage until an echo supersedes it."""
import asyncio
import importlib.util
import json
import sys
import time
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]
if str(BIN) not in sys.path:
    sys.path.insert(0, str(BIN))


def _load(filename, name):
    spec = importlib.util.spec_from_file_location(name, BIN / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


us = _load("unimatrix-send.py", "unimatrix_send_held_wake")
pr = _load("unimatrix-peer-router.py", "unimatrix_peer_router_held_wake")
from _unimatrix import message_status as ms  # noqa: E402

THR = "01a1b6aa-0000-7000-8000-0000000000ee"
NAME = "codex-a"
WOKE = {"idle": True, "woke": {"woke": True, "vendor": "codex"}}


@pytest.fixture(autouse=True)
def _home(monkeypatch, tmp_path):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()


def _held(**extra):
    return {"ok": True, "held": True, "msg_id": "m1", "pending": 1, "oldest_age_s": 0, "deliver_by": time.time() + 60, **extra}


def test_a_held_reply_with_a_fired_wake_says_waking_and_keeps_the_age_out_tail():
    line = us.held_line("codex-a", _held(**WOKE))
    assert line.startswith("waking, held for codex-a: 1 pending")
    assert "hold ages out at" in line and "a late echo reads delivered" in line


def test_a_held_reply_without_a_wake_or_with_a_failed_one_keeps_the_held_wording():
    plain = us.held_line("codex-a", _held())
    failed = us.held_line("codex-a", _held(idle=True, woke={"woke": False, "reason": "no private session server"}))
    assert plain.startswith("held for codex-a:") and "waking" not in plain
    assert failed == plain


def _write_journal(rows):
    path = ms.codex_outcomes_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps({"peer": NAME, "msg_id": "m1", **r}) + "\n" for r in rows), encoding="utf-8")


def _stage(rows):
    _write_journal(rows)
    result = ms.lookup("m1")
    return result["state"], ms.codex_stage(result["detail"]), ms.describe(result)


def test_status_reads_woken_under_queued_and_a_later_held_or_aged_row_never_masks_it():
    base = [{"event": "enqueued", "at": 1}, {"event": "held", "at": 2}, {"event": "woken", "at": 3}]
    assert _stage(base)[:2] == ("queued", "woken")
    assert "woke" in _stage(base)[2] and "no echo yet" in _stage(base)[2]
    assert _stage([*base, {"event": "held", "at": 4}])[:2] == ("queued", "woken")
    assert _stage([*base, {"event": "held", "at": 4, "outcome": pr.AGED_OUTCOME}])[:2] == ("queued", "woken")


def test_a_later_echo_supersedes_woken_and_a_delivered_row_stays_delivered():
    base = [{"event": "held", "at": 2}, {"event": "woken", "at": 3}]
    assert _stage([*base, {"event": "injected", "at": 4}])[:2] == ("queued", "echoed")
    assert _stage([*base, {"event": "delivered-hook", "at": 4}])[:2] == ("queued", "drained")
    assert _stage([*base, {"event": "harvested", "at": 5}])[0] == "replied"


async def _spin(n=40):
    for _ in range(n):
        await asyncio.sleep(0)


def _router(tmp_path, monkeypatch, receipt):
    seen = []

    async def adapter(peer, text):
        if receipt is not None:
            peer["on_idle_wake"](receipt)
        started = asyncio.get_running_loop().create_future()
        seen.append(started)
        if peer["on_queued"] is not None:
            peer["on_queued"]()
        await started
        peer["on_echoed"]()
        return "reply"

    async def steer(peer, text):
        return None

    monkeypatch.setattr(pr, "codex_thread_metadata", lambda home, targets=None: {THR: {}})
    monkeypatch.setattr(pr, "codex_is_sendable_root", lambda row: True)
    r = pr.Router([{"name": NAME, "vendor": "codex", "target": THR, "codexPid": 1}],
                  sessions_dir=tmp_path, state_dir=tmp_path, endpoint_dir=tmp_path,
                  adapters={"codex": adapter, "codex_steer": steer})
    monkeypatch.setattr(r, "peer_stale", lambda name: False)
    return r, seen


def _send(r, text):
    return r._dispatch({"op": "send", "to": NAME, "text": text, "as": "g-em"})


async def _held_behind_an_idle_boundary(r):
    first = asyncio.create_task(_send(r, "one"))
    async with asyncio.timeout(5):
        while not r.outbox.get(NAME, {}).get("inflight"):  # trap: a threaded journal write precedes it, so loop ticks alone race
            await asyncio.sleep(0.005)
    r.outbox[NAME]["inflight"]["boundary_at"] = time.time()  # the thread's turn ended: the held message flushes as a fresh turn
    resp = await asyncio.wait_for(_send(r, "two"), 5)
    return first, resp


def _finish(r, seen, first):
    async def go():
        for started in seen:
            if not started.done():
                started.set_result(None)
        await _spin()
        await first
        for t in list(r.tasks):
            t.cancel()
        await asyncio.gather(*r.tasks, return_exceptions=True)
    return go()


def test_the_router_held_reply_carries_the_wake_receipt_and_journals_woken(tmp_path, monkeypatch):
    async def go():
        r, seen = _router(tmp_path, monkeypatch, WOKE)
        first, resp = await _held_behind_an_idle_boundary(r)
        assert resp["held"] is True and resp["woke"] == {"woke": True, "vendor": "codex"} and resp["idle"] is True
        await r._journal_flush()
        rows = [json.loads(line) for line in ms.codex_outcomes_path().read_text(encoding="utf-8").splitlines()]
        assert [row["event"] for row in rows if row["msg_id"] == resp["msg_id"] and row["event"] == "woken"] == ["woken"]
        assert ms.lookup(resp["msg_id"])["state"] == "queued"
        assert us.held_line(NAME, resp).startswith("waking, held for")
        await _finish(r, seen, first)

    asyncio.run(go())


def test_the_router_held_reply_never_claims_a_wake_the_adapter_did_not_report(tmp_path, monkeypatch):
    async def go():
        monkeypatch.setattr(pr, "WAKE_RECEIPT_WAIT_S", 0.05)
        r, seen = _router(tmp_path, monkeypatch, None)
        first, resp = await _held_behind_an_idle_boundary(r)
        assert resp["held"] is True and "woke" not in resp and "idle" not in resp
        assert us.held_line(NAME, resp).startswith("held for")
        await _finish(r, seen, first)

    asyncio.run(go())


def test_every_held_receipt_prints_its_msg_id_and_a_bare_one_keeps_its_wording():
    assert "msg_id m1" in us.held_line(NAME, _held())
    assert "msg_id m1" in us.held_line(NAME, _held(**WOKE))
    assert "msg_id" not in us.held_line(NAME, {"pending": 1, "oldest_age_s": 0})


def _idle_tui_router(tmp_path, monkeypatch, receipt, steer_result=None):
    async def adapter(peer, text):
        if receipt is not None:
            peer["on_idle_wake"](receipt)
        if peer["on_queued"] is not None:
            peer["on_queued"]()
        peer["on_echoed"]()
        return "reply"

    async def steer(peer, text):
        return steer_result

    monkeypatch.setattr(pr, "codex_thread_metadata", lambda home, targets=None: {THR: {}})
    monkeypatch.setattr(pr, "codex_is_sendable_root", lambda row: True)
    r = pr.Router([{"name": NAME, "vendor": "codex", "target": THR, "codexPid": 1}],
                  sessions_dir=tmp_path, state_dir=tmp_path, endpoint_dir=tmp_path,
                  adapters={"codex": adapter, "codex_steer": steer})
    monkeypatch.setattr(r, "peer_stale", lambda name: False)
    monkeypatch.setattr(r, "thread_held", lambda thread: True)
    return r


def test_a_first_held_send_to_an_idle_ready_tui_peer_flushes_and_the_reply_says_waking(tmp_path, monkeypatch):
    async def go():
        r = _idle_tui_router(tmp_path, monkeypatch, WOKE)
        resp = await asyncio.wait_for(_send(r, "one"), 5)
        assert resp["held"] is True and resp["woke"] == {"woke": True, "vendor": "codex"}
        line = us.held_line(NAME, resp)
        assert line.startswith("waking, held for") and f"msg_id {resp['msg_id']}" in line
        await _spin()
        for t in list(r.tasks):
            t.cancel()
        await asyncio.gather(*r.tasks, return_exceptions=True)

    asyncio.run(go())


def test_a_first_held_send_to_a_tui_peer_whose_wake_failed_never_says_waking(tmp_path, monkeypatch):
    async def go():
        failed = {"idle": True, "woke": {"woke": False, "reason": "no private session server for this thread: no turn can be started"}}
        r = _idle_tui_router(tmp_path, monkeypatch, failed)
        resp = await asyncio.wait_for(_send(r, "one"), 5)
        assert resp["held"] is True and "waking" not in us.held_line(NAME, resp) and f"msg_id {resp['msg_id']}" in us.held_line(NAME, resp)
        await _spin()
        for t in list(r.tasks):
            t.cancel()
        await asyncio.gather(*r.tasks, return_exceptions=True)

    asyncio.run(go())
