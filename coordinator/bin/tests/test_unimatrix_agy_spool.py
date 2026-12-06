"""agy_spool: spool_append line shape, bound and lock; write_receipt/read_receipt round trip and bound."""
import importlib.util
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]
CONV = "conv-abc123"


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def sp():
    return _load("agy_spool_under_test", BIN / "_unimatrix" / "agy_spool.py")


def test_spool_append_writes_one_line_and_returns_id(sp, tmp_path):
    msg_id = sp.spool_append(tmp_path, CONV, "hello", "sender-1")
    lines = (tmp_path / f"{CONV}.queue.jsonl").read_text().splitlines()
    assert [json.loads(x) for x in lines] == [{"id": msg_id, "text": "hello", "from": "sender-1"}]
    assert len(msg_id) == 32 and int(msg_id, 16) >= 0


def test_spool_append_keeps_order_and_unique_ids(sp, tmp_path):
    ids = [sp.spool_append(tmp_path, CONV, f"m{i}", "s") for i in range(3)]
    rows = [json.loads(x) for x in (tmp_path / f"{CONV}.queue.jsonl").read_text().splitlines()]
    assert [r["id"] for r in rows] == ids and len(set(ids)) == 3
    assert [r["text"] for r in rows] == ["m0", "m1", "m2"]


def test_live_leg_drains_old_and_compact_spool_rows_together(sp, tmp_path, monkeypatch):
    path = sp.spool_path(tmp_path, CONV)
    path.write_text('{"id": "legacy-id", "text": "old message"}\n')
    msg_id = sp.spool_append(tmp_path, CONV, "new message", "sender")
    assert path.read_bytes().splitlines()[1] == (
        '{"id":"' + msg_id + '","text":"new message","from":"sender"}').encode()
    monkeypatch.setenv("AGY_LEG_SPOOL", str(path))
    monkeypatch.setenv("AGY_LEG_LOG", str(tmp_path / "leg.log"))
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", CONV)
    sent = []
    monkeypatch.setattr(sp._leg(), "send", lambda text: sent.append(text) or {"ok": True})
    sp._leg().drain()
    assert sent == ["old message", "new message"] and path.read_bytes() == b""


def test_spool_append_refuses_when_full_and_writes_nothing(sp, tmp_path):
    cap = sp._leg().SPOOL_MAX_BYTES
    spool = tmp_path / f"{CONV}.queue.jsonl"
    spool.write_bytes(b"x" * cap)
    with pytest.raises(OSError, match="spool full"):
        sp.spool_append(tmp_path, CONV, "late", "s")
    assert spool.stat().st_size == cap


def test_spool_append_just_under_cap_still_accepted(sp, tmp_path):
    spool = tmp_path / f"{CONV}.queue.jsonl"
    spool.write_bytes(b"x" * (sp._leg().SPOOL_MAX_BYTES - 4096))
    assert sp.spool_append(tmp_path, CONV, "fits", "s")


@pytest.mark.parametrize("bad", ["../evil", "a/b", "a\\b", "", "..", "x" * 129])
def test_unsafe_conv_is_refused(sp, tmp_path, bad):
    with pytest.raises(ValueError):
        sp.spool_append(tmp_path, bad, "t", "s")
    with pytest.raises(ValueError):
        sp.write_receipt(tmp_path, bad, "id", None)


def test_concurrent_appends_lose_nothing(sp, tmp_path):
    ids, errs = [], []

    def worker(n):
        try:
            ids.append(sp.spool_append(tmp_path, CONV, f"t{n}", "s"))
        except Exception as exc:  # noqa: BLE001
            errs.append(exc)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    rows = [json.loads(x) for x in (tmp_path / f"{CONV}.queue.jsonl").read_text().splitlines()]
    assert not errs and sorted(r["id"] for r in rows) == sorted(ids) and len(rows) == 12


def test_receipt_round_trip_and_absent(sp, tmp_path):
    assert sp.read_receipt(tmp_path, "nope") is None
    sp.write_receipt(tmp_path, CONV, "id1", "2026-11-26T14:00:00Z")
    assert sp.read_receipt(tmp_path, "id1") == {"id": "id1", "read_at": "2026-11-26T14:00:00Z"}
    assert sp.read_receipt(tmp_path, "id2") is None


def test_receipt_found_across_conversations(sp, tmp_path):
    sp.write_receipt(tmp_path, "conv-a", "ida")
    sp.write_receipt(tmp_path, "conv-b", "idb")
    assert sp.read_receipt(tmp_path, "idb")["id"] == "idb"
    assert sp.read_receipt(tmp_path, "ida")["id"] == "ida"


def test_receipt_default_stamp_is_iso_utc_now(sp, tmp_path):
    sp.write_receipt(tmp_path, CONV, "id1")
    stamp = sp.read_receipt(tmp_path, "id1")["read_at"]
    assert stamp.endswith("Z")
    parsed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    assert abs((datetime.now(timezone.utc) - parsed).total_seconds()) < 60


def test_receipt_datetime_is_normalised_to_utc(sp, tmp_path):
    aware = datetime(2026, 11, 26, 16, 0, 0, tzinfo=timezone(timedelta(hours=2)))
    sp.write_receipt(tmp_path, CONV, "id1", aware)
    assert sp.read_receipt(tmp_path, "id1")["read_at"] == "2026-11-26T14:00:00Z"


def test_write_receipt_drops_rows_older_than_ttl_and_keeps_fresh(sp, tmp_path):
    old = (datetime.now(timezone.utc) - timedelta(seconds=sp.RECEIPT_TTL_SECS + 600)).strftime("%Y-%m-%dT%H:%M:%SZ")
    fresh = (datetime.now(timezone.utc) - timedelta(seconds=60)).strftime("%Y-%m-%dT%H:%M:%SZ")
    sp.write_receipt(tmp_path, CONV, "old", old)
    sp.write_receipt(tmp_path, CONV, "fresh", fresh)
    sp.write_receipt(tmp_path, CONV, "new")
    ids = [json.loads(x)["id"] for x in (tmp_path / f"{CONV}.receipts.jsonl").read_text().splitlines()]
    assert ids == ["fresh", "new"]
    assert sp.read_receipt(tmp_path, "old") is None


def test_receipt_ttl_matches_hook_rung_ttl(sp):
    hook = _load("agy_hook_for_ttl", BIN / "unimatrix-agy-hook-pretool.py")
    assert sp.RECEIPT_TTL_SECS == hook.RUNG_TTL_SECS


def test_read_receipt_skips_garbled_lines(sp, tmp_path):
    (tmp_path / f"{CONV}.receipts.jsonl").write_text('not json\n{"id": "ok", "read_at": "2026-11-26T14:00:00Z"}\n')
    assert sp.read_receipt(tmp_path, "ok")["id"] == "ok"


def test_ensure_pending_record_writes_pinned_shape(sp, tmp_path):
    assert sp.ensure_pending_record(tmp_path, CONV, name="agy-session-x", cwd="/w") is True
    assert json.loads((tmp_path / f"{CONV}.json").read_text()) == {
        "conversation": CONV, "mode": "pending", "spooled": True, "name": "agy-session-x", "cwd": "/w"}
    assert list(tmp_path.glob("*.tmp.*")) == []


def test_ensure_pending_record_omits_absent_name_and_cwd(sp, tmp_path):
    sp.ensure_pending_record(tmp_path, CONV)
    assert json.loads((tmp_path / f"{CONV}.json").read_text()) == {
        "conversation": CONV, "mode": "pending", "spooled": True}


@pytest.mark.parametrize("existing", [{"mode": "live", "pid": 7}, {"mode": "pending", "pid": 9}])
def test_ensure_pending_record_never_overwrites(sp, tmp_path, existing):
    (tmp_path / f"{CONV}.json").write_text(json.dumps(existing))
    assert sp.ensure_pending_record(tmp_path, CONV, name="n") is False
    assert json.loads((tmp_path / f"{CONV}.json").read_text()) == existing


def test_ensure_pending_record_refuses_unsafe_conv(sp, tmp_path):
    with pytest.raises(ValueError):
        sp.ensure_pending_record(tmp_path, "../x")


def _adapter():
    import sys
    if str(BIN) not in sys.path:
        sys.path.insert(0, str(BIN))
    from _unimatrix.adapters import agy
    return agy


@pytest.fixture
def missing_leg(tmp_path, monkeypatch):
    import asyncio
    agy = _adapter()
    state = tmp_path / "unimatrix" / "agy-legs"
    state.mkdir(parents=True)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    monkeypatch.setenv("AGY_BRAIN_DIR", str(tmp_path / "brain"))

    def absent(endpoint, text):
        raise FileNotFoundError(endpoint)

    monkeypatch.setattr(agy, "to_leg", absent)
    peer = {"target": CONV, "endpoint": "absent"}
    return state, lambda: asyncio.run(agy.AgyAdapter().deliver(peer, "hi", from_="codex-peer"))


def test_spool_no_leg_writes_pending_record_and_spools(missing_leg):
    state, deliver = missing_leg
    (state / f"{CONV}.log").write_text("x")
    receipt = deliver()
    assert isinstance(receipt, dict) and receipt.get("spooled") is True, receipt
    assert receipt["from"] == "codex-peer" and receipt["queued"] is True
    assert json.loads((state / f"{CONV}.json").read_text())["mode"] == "pending"
    assert json.loads((state / f"{CONV}.queue.jsonl").read_text()) == {
        "id": receipt["msg_id"], "text": "hi", "from": "codex-peer"}


def test_queue_for_resume_writes_pending_record_line_and_wake(missing_leg):
    state, _ = missing_leg
    agy = _adapter()
    (state / f"{CONV}.log").write_text("x")
    assert not (state / f"{CONV}.json").exists()
    receipt = agy._queue_for_resume(CONV, "hi", "codex-peer")
    assert receipt != agy.NO_LEG
    assert set(receipt) == {"queued", "spooled", "msg_id", "from"}
    assert receipt["queued"] is True and receipt["spooled"] is True
    assert json.loads((state / f"{CONV}.json").read_text())["mode"] == "pending"
    assert json.loads((state / f"{CONV}.queue.jsonl").read_text())["id"] == receipt["msg_id"]
    assert (state / f"{CONV}.queue.wake").is_file()


def test_spool_no_leg_keeps_existing_live_record(missing_leg):
    state, deliver = missing_leg
    (state / f"{CONV}.log").write_text("x")
    (state / f"{CONV}.json").write_text(json.dumps({"mode": "live"}))
    assert deliver()["queued"]
    assert json.loads((state / f"{CONV}.json").read_text()) == {"mode": "live"}
    hook = _load("agy_live_replay", BIN / "unimatrix-agy-hook-pretool.py")
    payload = {"conversationId": CONV}
    steps = hook.pre_invocation_reply(payload)["injectSteps"]
    assert len(steps) == 1 and "--to codex-peer" in steps[0]["systemMessage"]["systemMessage"]
    hook.release_claims()
    assert hook.pre_invocation_reply(payload) == {}


def test_spool_no_leg_unknown_conversation_writes_no_record(missing_leg):
    state, deliver = missing_leg
    assert deliver() == _adapter().NO_LEG
    assert not (state / f"{CONV}.json").exists()
    assert list(state.iterdir()) == []


def test_spool_no_leg_full_queue_returns_refusal_without_wake(missing_leg):
    state, deliver = missing_leg
    (state / f"{CONV}.log").touch()
    spool = state / f"{CONV}.queue.jsonl"
    spool.write_bytes(b"x" * _adapter().agy_spool._leg().SPOOL_MAX_BYTES)
    size = spool.stat().st_size
    assert "delivery failed: spool full" in deliver()
    assert spool.stat().st_size == size and not (state / f"{CONV}.queue.wake").exists()


def test_arbitrary_transcript_path_is_not_identity(missing_leg, tmp_path):
    import asyncio
    state, _ = missing_leg
    forged = tmp_path / "transcript_full.jsonl"
    forged.write_text("")
    agy = _adapter()
    assert asyncio.run(agy.agy_turn("missing", forged, "hi", conversation_id=CONV)) == agy.NO_LEG
    assert asyncio.run(agy.AgyAdapter().deliver({"target": "../foreign"}, "hi")) == agy.NO_LEG
    assert list(state.iterdir()) == []


def test_named_router_send_recovers_on_canonical_transcript_and_hook_replays(missing_leg, tmp_path):
    import asyncio
    state, _ = missing_leg
    transcript = _adapter().transcript_path(CONV)
    transcript.parent.mkdir(parents=True)
    transcript.touch()
    router_module = _load("agy_fallback_router", BIN / "unimatrix-peer-router.py")
    peer = {"name": "agy-integration", "vendor": "agy", "target": CONV}
    router = router_module.Router([peer], sessions_dir=tmp_path / "sessions",
                                  state_dir=tmp_path / "router", endpoint_dir=tmp_path / "endpoints")
    response = asyncio.run(router._dispatch({"op": "send", "to": peer["name"], "as": "cli", "text": "replay me"}))
    assert response["ok"] and response["queued"] and response["spooled"] and "reply" not in response
    row = json.loads((state / f"{CONV}.queue.jsonl").read_text())
    assert row["id"] == response["msg_id"] and row["from"] == "cli"
    hook = _load("agy_router_replay", BIN / "unimatrix-agy-hook-pretool.py")
    payload = {"conversationId": CONV}
    output = hook.pre_invocation_reply(payload)
    assert "replay me" in output["injectSteps"][0]["systemMessage"]["systemMessage"]
    hook.release_claims()
    assert hook.pre_invocation_reply(payload) == {}


def test_concurrent_registration_and_missing_leg_send_preserve_owner_and_queue(missing_leg, monkeypatch):
    from types import SimpleNamespace
    state, deliver = missing_leg
    (state / f"{CONV}.log").touch()
    launch = _load("agy_registration_race", BIN / "unimatrix-agy-hook-launch.py")
    roster = launch.load_sibling("unimatrix-roster")
    monkeypatch.setenv("ANTIGRAVITY_LS_ADDRESS", "localhost:1")
    monkeypatch.setenv("ANTIGRAVITY_CSRF_TOKEN", "fixture")
    proc = SimpleNamespace(pid=os.getpid(), poll=lambda: None)
    monkeypatch.setattr(launch.subprocess, "Popen", lambda *a, **kw: proc)
    barrier = threading.Barrier(2)

    def register():
        barrier.wait()
        return launch.start({"conversationId": CONV, "agyPid": os.getpid()}, roster, state)

    with ThreadPoolExecutor(max_workers=1) as pool:
        registration = pool.submit(register)
        barrier.wait()
        receipt = deliver()
        assert registration.result() is None
    record = json.loads((state / f"{CONV}.json").read_text())
    assert record["mode"] == "live" and record["agy_pid"] == os.getpid()
    assert json.loads((state / f"{CONV}.queue.jsonl").read_text())["id"] == receipt["msg_id"]


@pytest.mark.parametrize("marker,delivered", [(b"parent_cascade_id", False), (b"top-level", True)])
def test_pre_invocation_never_delivers_to_a_proven_child(missing_leg, tmp_path, monkeypatch, marker, delivered):
    import sqlite3
    state, deliver = missing_leg
    (state / f"{CONV}.log").write_text("x")
    (state / f"{CONV}.json").write_text(json.dumps({"mode": "live"}))
    assert deliver()["queued"]
    store = tmp_path / "conversations"
    store.mkdir()
    with sqlite3.connect(store / f"{CONV}.db") as db:
        db.execute("CREATE TABLE gen_metadata (idx INTEGER, data BLOB)")
        db.execute("INSERT INTO gen_metadata VALUES (0, ?)", (marker,))
    monkeypatch.setenv("UNIMATRIX_AGY_CONVERSATIONS_DIR", str(store))
    hook = _load("agy_child_refusal", BIN / "unimatrix-agy-hook-pretool.py")
    reply = hook.pre_invocation_reply({"conversationId": CONV})
    if delivered:
        assert len(reply["injectSteps"]) == 1
        hook.release_claims()
    else:
        assert reply == {} and (state / f"{CONV}.queue.jsonl").is_file()
        assert "child-refused" in (state / f"{CONV}.log").read_text()
