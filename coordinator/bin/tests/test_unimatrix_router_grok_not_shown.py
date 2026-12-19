"""The router retries unshown Grok mail and tells the sender once when a message has waited past its bound."""
import asyncio
import importlib.util
import json
import time
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("unimatrix_peer_router_grok_not_shown", BIN / "unimatrix-peer-router.py")
pr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pr)

SID = "0123abcd-1111-2222-3333-444455556666"
NAME = "grok-proj"
NOW = 1_800_000_000.0
BOUND = 600


@pytest.fixture(autouse=True)
def _quiet(tmp_path, monkeypatch):
    monkeypatch.setenv("VIBE_HOME", str(tmp_path / "vibe-home"))
    monkeypatch.setattr(pr.Router, "mirror_stale_dir", str(tmp_path / "mirror-stale"))


def _router(tmp_path, grok_home="default"):
    for sub in ("sessions", "eps", "state"):
        (tmp_path / sub).mkdir(exist_ok=True)
    home = tmp_path / "grok"
    home.mkdir(exist_ok=True)
    peer = {"name": NAME, "vendor": "grok", "target": SID, "cwd": str(tmp_path)}
    return pr.Router([peer], sessions_dir=tmp_path / "sessions", state_dir=tmp_path / "state",
                     endpoint_dir=tmp_path / "eps", adapters={},
                     grok_home=home if grok_home == "default" else grok_home)


def _pending(home, msg_id, *, sender="em", queued_at=NOW - BOUND, text="please look at this", **extra):
    directory = Path(home) / "unimatrix-inbox" / SID / "pending"
    directory.mkdir(parents=True, exist_ok=True)
    record = {"msg_id": msg_id, "role": "agent", "text": text, "sender": sender, **extra}
    if queued_at is not None:
        record["queued_at"] = queued_at
    path = directory / f"{msg_id}.json"
    path.write_text(json.dumps(record), encoding="utf-8")
    return path


def _record(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


class _Wakes:
    def __init__(self, monkeypatch):
        self.calls = []
        grok = pr._sibling("unimatrix-peer-grok.py", "unimatrix_peer_grok")
        monkeypatch.setattr(grok, "wake", lambda home, sid: self.calls.append(sid) or {"woke": False, "reason": "test"})


def _notices(router, monkeypatch, replies=None):
    sent = []
    queue = list(replies or [])

    async def dispatch(req):
        sent.append(req)
        return queue.pop(0) if queue else {"ok": True, "written": True}
    monkeypatch.setattr(router, "_dispatch", dispatch)
    return sent


def _sweep(router, now):
    asyncio.run(router._sweep_grok_mail(now=now))


def test_before_the_bound_nothing_is_reported_and_the_session_is_woken_once(tmp_path, monkeypatch):
    r = _router(tmp_path)
    path = _pending(r.grok_home, "m1", queued_at=NOW - BOUND + 100)
    wakes, sent = _Wakes(monkeypatch), _notices(r, monkeypatch)
    _sweep(r, NOW)
    _sweep(r, NOW + 30)
    assert sent == [] and "reported_at" not in _record(path)
    assert wakes.calls == [SID]  # once per WAKE_INFLIGHT_SECS


def test_at_the_bound_one_notice_names_the_message_and_none_on_the_second_sweep(tmp_path, monkeypatch):
    r = _router(tmp_path)
    path = _pending(r.grok_home, "m1", text="x" * 200)
    _Wakes(monkeypatch)
    sent = _notices(r, monkeypatch)
    _sweep(r, NOW)
    _sweep(r, NOW + 30)
    assert len(sent) == 1
    req = sent[0]
    assert req["op"] == "send" and req["as"] == "agent-klabauter-engine" and req["engine_notice"] is True and req["to"] == "em"
    assert req["text"].startswith(f'not shown: your message m1 ("{"x" * 80}") to {NAME} has waited 10 min;')
    assert "x" * 81 not in req["text"] and req["text"].endswith("Do not resend.")
    assert _record(path)["reported_at"] == NOW and path.is_file()  # still pending


def test_a_new_router_on_the_same_directory_reports_mail_once(tmp_path, monkeypatch):
    first = _router(tmp_path)
    _pending(first.grok_home, "m1")
    _Wakes(monkeypatch)
    sent = _notices(first, monkeypatch)
    _sweep(first, NOW)
    second = _router(tmp_path)
    sent_again = _notices(second, monkeypatch)
    _sweep(second, NOW + 60)
    assert len(sent) == 1 and sent_again == []


def test_a_new_router_reports_what_an_earlier_one_queued(tmp_path, monkeypatch):
    first = _router(tmp_path)
    _pending(first.grok_home, "m1")
    _Wakes(monkeypatch)
    second = _router(tmp_path)
    sent = _notices(second, monkeypatch)
    _sweep(second, NOW)
    assert [req["to"] for req in sent] == ["em"]


def test_a_refused_notice_repeats_and_stops_at_an_hour(tmp_path, monkeypatch):
    r = _router(tmp_path)
    path = _pending(r.grok_home, "m1", queued_at=NOW - BOUND)
    _Wakes(monkeypatch)
    sent = _notices(r, monkeypatch, replies=[{"ok": False, "error": "nope"}] * 5)
    _sweep(r, NOW)
    _sweep(r, NOW + 30)
    assert len(sent) == 2 and "reported_at" not in _record(path)
    _sweep(r, NOW - BOUND + 3600)
    assert len(sent) == 3 and "reported_at" in _record(path)
    _sweep(r, NOW + 7200)
    assert len(sent) == 3


def test_a_shown_message_is_never_reported(tmp_path, monkeypatch):
    r = _router(tmp_path)
    _pending(r.grok_home, "m1")
    shown = Path(r.grok_home) / "unimatrix-inbox" / SID / "shown.jsonl"
    shown.write_text(json.dumps({"msg_id": "m1", "line": "x", "prompt_id": "p", "shown_at": NOW}) + "\n",
                     encoding="utf-8")
    wakes, sent = _Wakes(monkeypatch), _notices(r, monkeypatch)
    _sweep(r, NOW)
    assert sent == [] and wakes.calls == []


@pytest.mark.parametrize("sender", [None, "", "cli", "agent-klabauter-engine"])
def test_a_notice_is_not_sent_to_no_sender_cli_or_the_engine_so_an_unshown_notice_cannot_loop(tmp_path, monkeypatch, sender):
    r = _router(tmp_path)
    path = _pending(r.grok_home, "m1", sender=sender)
    _Wakes(monkeypatch)
    sent = _notices(r, monkeypatch)
    _sweep(r, NOW)
    assert sent == [] and _record(path)["reported_at"] == NOW


def test_a_record_without_queued_at_causes_no_wake_and_no_notice(tmp_path, monkeypatch):
    r = _router(tmp_path)
    path = _pending(r.grok_home, "m1", queued_at=None)
    wakes, sent = _Wakes(monkeypatch), _notices(r, monkeypatch)
    _sweep(r, NOW + 86400)
    assert sent == [] and wakes.calls == [] and "reported_at" not in _record(path)


def test_a_router_without_a_grok_home_never_sweeps(tmp_path, monkeypatch):
    r = _router(tmp_path, grok_home=None)
    assert r.grok_home is None
    calls = []

    async def sweep(now=None):
        calls.append(now)
    monkeypatch.setattr(r, "_sweep_grok_mail", sweep)
    monkeypatch.setattr(pr, "LEG_SCAN_SECONDS", 0)

    async def go():
        task = asyncio.create_task(r._scan_discovered())
        await asyncio.sleep(0.2)
        task.cancel()
    asyncio.run(go())
    assert calls == []


def test_the_scan_loop_sweeps_at_most_once_per_interval(tmp_path, monkeypatch):
    r = _router(tmp_path)
    calls = []

    async def sweep(now=None):
        calls.append(now)
    monkeypatch.setattr(r, "_sweep_grok_mail", sweep)
    monkeypatch.setattr(pr, "LEG_SCAN_SECONDS", 0)

    async def go():
        task = asyncio.create_task(r._scan_discovered())
        await asyncio.sleep(0.3)
        task.cancel()
    asyncio.run(go())
    assert len(calls) == 1


@pytest.mark.parametrize("reply_to, sender_name, want", [
    ("sess.far-box", "em", "sess.far-box"),   # a far sender is answered at its reply address
    (None, "em", "em"),                       # no reply address: the sender's own name
    ("", "em", None),                         # an unreplyable frame names no sender
])
def test_a_frame_from_a_far_sender_records_its_reply_address_as_the_mail_sender(tmp_path, monkeypatch, reply_to, sender_name, want):
    r = _router(tmp_path)
    seen = []

    async def turn(peer, text, addressed=None, deliver_only=False, source_name=None, **kw):
        seen.append((source_name, deliver_only))
        return {"written": True, "msg_id": "m"}
    monkeypatch.setattr(r, "turn", turn)
    monkeypatch.setattr(r, "_inbound_origin", lambda frame, rows=None: ("ep", sender_name, "hello", reply_to))
    asyncio.run(r.handle_inbound(NAME, {}))
    assert seen == [(want, False)]


def test_turn_hands_a_grok_adapter_the_source_name_and_leaves_deliver_only_alone(tmp_path):
    r = _router(tmp_path)
    peers = []

    async def grok(peer, text):
        peers.append(peer)
        return {"written": True, "msg_id": "m", "channel": "agent-inbox"}
    r.adapters["grok"] = grok
    asyncio.run(r.turn(NAME, "hi", deliver_only=True, source_name="em"))
    assert peers[0]["source_name"] == "em" and "deliver_only" not in peers[0]


def test_the_send_reply_for_a_grok_peer_carries_the_agent_inbox_channel(tmp_path):
    r = _router(tmp_path)

    async def grok(peer, text):
        return {"written": True, "msg_id": "m-1", "channel": "agent-inbox"}
    r.adapters["grok"] = grok
    resp = asyncio.run(r._dispatch({"op": "send", "as": "cli", "to": NAME, "text": "hello"}))
    assert resp["ok"] is True and resp["written"] is True and resp["channel"] == "agent-inbox"


def test_a_written_reply_without_a_channel_keeps_its_old_shape(tmp_path):
    r = _router(tmp_path)

    async def grok(peer, text):
        return {"written": True, "msg_id": "m-1"}
    r.adapters["grok"] = grok
    resp = asyncio.run(r._dispatch({"op": "send", "as": "cli", "to": NAME, "text": "hello"}))
    assert resp == {"ok": True, "written": True, "msg_id": "m-1"}
