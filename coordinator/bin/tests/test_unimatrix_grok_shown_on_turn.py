"""A Grok message is marked shown only after a turn carrying it has started."""
from __future__ import annotations

import asyncio
import contextvars
import importlib.util
import json
import os
import sys
import tempfile
import time
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BIN))
from _unimatrix.adapters import grok as pg  # noqa: E402

SID = "01a1c000-0000-7000-8000-00000000c0c0"
OTHER = "01a1c000-0000-7000-8000-00000000c0c1"
ORIGIN = "01a1c001-0000-7000-8000-000000000001"


def load_script(filename):
    spec = importlib.util.spec_from_file_location(Path(filename).stem.replace("-", "_"), BIN / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    for key in ("GROK_SESSION_ID", "COORDINATOR_PARENT_SESSION_ID", "COORDINATOR_AGENT_WORKER",
                "COORDINATOR_AGENT_ROLE"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(pg, "native_session_kind", lambda *a, **k: "headless")


def _home(tmp_path, rows=None):
    (tmp_path / "active_sessions.json").write_text(
        json.dumps(rows if rows is not None else [{"session_id": SID, "pid": os.getpid(), "cwd": str(tmp_path)}]),
        encoding="utf-8")
    return tmp_path


def _pending(home, sid=SID):
    return sorted((pg.inbox_root(home, sid) / "pending").glob("*.json"))


def _rows(home, sid=SID):
    path = pg.inbox_root(home, sid) / "shown.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.is_file() else []


def _stop():
    return load_script("unimatrix-grok-stop.py")


def _queue(home, text, sid=SID, **extra):
    """A pending record as post_agent_mail writes it, with no listener and no wake."""
    msg_id = os.urandom(16).hex()
    pending = pg.inbox_root(home, sid) / "pending"
    pending.mkdir(parents=True, exist_ok=True)
    record = {"msg_id": msg_id, "role": "agent", "text": text, "sender": "peer", "queued_at": time.time(), **extra}
    (pending / f"{msg_id}.json").write_text(json.dumps(record), encoding="utf-8")
    return msg_id


def test_a_send_through_the_hold_inbox_stays_pending_until_a_turn_carries_it(tmp_path, monkeypatch):
    gc = load_script("grok-coordinator.py")
    router = load_script("unimatrix-peer-router.py")
    sender = load_script("unimatrix-send.py")
    stop = _stop()
    home = _home(tmp_path)
    monkeypatch.setenv("GROK_HOME", str(home))
    monkeypatch.setattr(sender, "_session_entries", lambda: [])
    monkeypatch.setattr(router, "codex_thread_metadata", lambda home, targets=None: {ORIGIN: {"source": "cli"}})
    monkeypatch.setattr(router._liveness(), "codex_holder_live", lambda row: True)
    (grok_peer,) = pg.discover_peers(home)
    peers = [grok_peer, {"name": "agent-klabauter-codex-test-1", "vendor": "codex", "target": ORIGIN}]
    monkeypatch.setattr(gc, "register_host_binding", lambda s: None)
    monkeypatch.setattr(gc, "session_for_pid", lambda rows, pid, eligible=None: rows[0] if rows else None)
    monkeypatch.setattr(pg, "native_subagent", lambda *a: False)
    import threading
    halt = threading.Event()
    holder = threading.Thread(target=gc._hold_inbox, args=(pg, os.getpid(), halt), daemon=True)

    async def exercise(endpoints):
        instance = router.Router(peers, state_dir=tmp_path, sessions_dir=tmp_path / "sessions",
                                 endpoint_dir=endpoints, adapters=router.default_adapters())
        control = await instance._bind_control()
        own = sender.own_target
        env = contextvars.ContextVar("env")
        env.set({"CODEX_THREAD_ID": ORIGIN})
        monkeypatch.setattr(sender, "own_target", lambda: own(env.get(), grok=lambda: ""))
        monkeypatch.setattr(sender, "_router", lambda: router)
        holder.start()
        try:
            for _ in range(100):
                if (pg.inbox_root(home, SID) / "listener.json").is_file():
                    break
                await asyncio.sleep(0.05)
            argv = ["--endpoint-dir", str(endpoints), "--to", grok_peer["name"], "wake me"]
            assert await asyncio.to_thread(sender.main, argv) == 0
        finally:
            halt.set()
            holder.join(5)
            control.close()

    with tempfile.TemporaryDirectory(prefix="umx-", dir=None if os.name == "nt" else "/tmp") as endpoints:
        asyncio.run(exercise(Path(endpoints)))
    pending = _pending(home)
    assert len(pending) == 1 and "wake me" in json.loads(pending[0].read_text())["text"]
    assert _rows(home) == []
    first = stop.decide({"promptId": "p1", "session_id": SID}, home=home)
    assert first["decision"] == "block" and "wake me" in first["reason"]
    assert len(_pending(home)) == 1 and _rows(home) == []
    assert stop.decide({"promptId": "p1", "session_id": SID, "stopHookActive": True}, home=home) is None
    assert _pending(home) == [] and [row["msg_id"] for row in _rows(home)] == [pending[0].stem]


def test_accepting_mail_never_removes_its_pending_file(tmp_path):
    home = _home(tmp_path)
    inbox = pg.AgentInbox(home, SID).start()
    try:
        assert pg.post_agent_mail(home, SID, "kept", sender="peer-a")["written"] is True
    finally:
        inbox.stop()
    (path,) = _pending(home)
    record = json.loads(path.read_text(encoding="utf-8"))
    assert record["sender"] == "peer-a" and isinstance(record["queued_at"], float)
    assert _rows(home) == []
    restarted = pg.AgentInbox(home, SID).start()
    restarted.stop()
    assert _pending(home) == [path]


def test_a_stop_without_proof_offers_the_mail_again_under_a_new_prompt(tmp_path):
    home = _home(tmp_path)
    mid = _queue(home, "again")
    stop = _stop()
    assert "again" in stop.decide({"promptId": "p1", "session_id": SID}, home=home)["reason"]
    assert "again" in stop.decide({"promptId": "p2", "session_id": SID}, home=home)["reason"]
    assert "again" in stop.decide({"promptId": "p3", "stopHookActive": True, "session_id": SID}, home=home)["reason"]
    assert [p.stem for p in _pending(home)] == [mid] and _rows(home) == []


def test_a_continuing_stop_confirms_only_the_offered_messages(tmp_path):
    home = _home(tmp_path)
    first = _queue(home, "first")
    stop = _stop()
    stop.decide({"promptId": "p1", "session_id": SID}, home=home)
    second = _queue(home, "second")
    decision = stop.decide({"promptId": "p1", "stopHookActive": True, "session_id": SID}, home=home)
    assert decision["reason"].endswith("second") and "first" not in decision["reason"]
    assert [row["msg_id"] for row in _rows(home)] == [first]
    assert [p.stem for p in _pending(home)] == [second]
    assert stop.decide({"promptId": "p1", "stopHookActive": True, "session_id": SID}, home=home) is None
    assert [row["msg_id"] for row in _rows(home)] == [first, second] and _pending(home) == []


def _write_updates(home, cwd, sid, entries):
    path = pg.session_updates_path(home, cwd, sid)
    path.parent.mkdir(parents=True)
    path.write_text("".join(json.dumps({"method": "_x.ai/session/update", "params": {"sessionId": sid, "update": u}})
                            + "\n" for u in entries), encoding="utf-8")


def _blocked_stop(prompt_id, text, blocked=True):
    return {"sessionUpdate": "hook_execution", "event_name": "stop", "prompt_id": prompt_id,
            "runs": [{"name": "h", "status": {"status": "failed", "error": f"blocked stop: {text}", "blocked": blocked}}]}


def test_a_cancelled_round_is_proven_by_the_session_updates(tmp_path):
    home = _home(tmp_path)
    mid = _queue(home, "cancelled round")
    line = pg.shown_line("cancelled round")
    assert pg.offer_mail(home, SID, "p1") == line
    _write_updates(home, str(tmp_path), SID, [_blocked_stop("p1", line), {"sessionUpdate": "agent_thought_chunk"}])
    assert pg.confirm_started(home, SID, "p2", False) == [mid]
    assert _pending(home) == [] and _rows(home)[0]["prompt_id"] == "p1"


@pytest.mark.parametrize("entries", [
    lambda line: [_blocked_stop("p1", line)],
    lambda line: [_blocked_stop("p1", line, blocked=False), {"sessionUpdate": "agent_message_chunk"}],
    lambda line: [_blocked_stop("other", line), {"sessionUpdate": "agent_message_chunk"}],
    lambda line: [_blocked_stop("p1", "something else"), {"sessionUpdate": "agent_message_chunk"}],
    lambda line: [{"sessionUpdate": "agent_message_chunk"}, _blocked_stop("p1", line)],
])
def test_updates_that_do_not_show_the_round_run_are_not_proof(tmp_path, entries):
    home = _home(tmp_path)
    _queue(home, "unproven")
    line = pg.offer_mail(home, SID, "p1")
    _write_updates(home, str(tmp_path), SID, entries(line))
    assert pg.confirm_started(home, SID, "p2", False) == []
    assert len(_pending(home)) == 1 and _rows(home) == []


def test_an_unreadable_updates_file_is_not_proof(tmp_path):
    home = _home(tmp_path)
    _queue(home, "no updates")
    pg.offer_mail(home, SID, "p1")
    assert pg.confirm_started(home, SID, "p2", True) == []
    assert len(_pending(home)) == 1


def test_legacy_plain_text_lines_become_pending_mail_once(tmp_path):
    home = _home(tmp_path)
    root = pg.inbox_root(home, SID)
    root.mkdir(parents=True)
    kept = json.dumps({"msg_id": "x" * 32, "line": "old", "prompt_id": "p", "shown_at": 1})
    (root / "shown.jsonl").write_text("UNIMATRIX-AGENT-MAIL [a] one\n" + kept + "\nUNIMATRIX-AGENT-MAIL [a] two\n",
                                      encoding="utf-8")
    offered = pg.offer_mail(home, SID, "p1")
    assert offered.splitlines() == ["UNIMATRIX-AGENT-MAIL [a] one", "UNIMATRIX-AGENT-MAIL [a] two"]
    assert (root / "shown.jsonl").read_text(encoding="utf-8") == kept + "\n"
    assert len(_pending(home)) == 2
    assert pg.offer_mail(home, SID, "p2").splitlines() == offered.splitlines()
    assert len(_pending(home)) == 2


def test_a_crash_between_the_row_and_the_unlink_yields_one_row(tmp_path, monkeypatch):
    home = _home(tmp_path)
    mid = _queue(home, "crashy")
    pg.offer_mail(home, SID, "p1")
    real = Path.unlink
    state = {"armed": True}

    def crash(self, *a, **k):
        if state["armed"] and self.name == f"{mid}.json":
            raise OSError("killed")
        return real(self, *a, **k)

    monkeypatch.setattr(Path, "unlink", crash)
    assert pg.confirm_started(home, SID, "p1", True) == [mid]
    state["armed"] = False
    assert len(_pending(home)) == 1 and len(_rows(home)) == 1
    assert pg.offer_mail(home, SID, "p2") is None
    assert _pending(home) == [] and len(_rows(home)) == 1
    assert pg.confirm_started(home, SID, "p2", True) == []


def test_an_offer_over_the_byte_limit_is_split_across_stops_with_nothing_lost(tmp_path, monkeypatch):
    home = _home(tmp_path)
    monkeypatch.setattr(pg, "OFFER_MAX_BYTES", 120)
    ids = [_queue(home, f"m{n} " + "x" * 60, queued_at=1000 + n) for n in range(3)]
    stop, shown = _stop(), []
    for n in range(4):
        decision = stop.decide({"promptId": "p1", "stopHookActive": n > 0, "session_id": SID}, home=home)
        if decision is None:
            break
        shown.append(decision["reason"])
        assert len(decision["reason"].splitlines()) == 1
    assert [s.split()[1] for s in shown] == ["m0", "m1", "m2"]
    assert [row["msg_id"] for row in _rows(home)] == ids and _pending(home) == []


def test_one_oversized_message_is_still_offered(tmp_path, monkeypatch):
    home = _home(tmp_path)
    monkeypatch.setattr(pg, "OFFER_MAX_BYTES", 10)
    _queue(home, "y" * 100)
    assert len(pg.offer_mail(home, SID, "p1")) > 10


def test_shown_rows_keep_only_the_last_500(tmp_path):
    home = _home(tmp_path)
    root = pg.inbox_root(home, SID)
    root.mkdir(parents=True)
    (root / "shown.jsonl").write_text("".join(json.dumps({"msg_id": f"{n:032x}"}) + "\n" for n in range(600)),
                                      encoding="utf-8")
    mid = _queue(home, "tail")
    pg.offer_mail(home, SID, "p1")
    assert pg.confirm_started(home, SID, "p1", True) == [mid]
    rows = _rows(home)
    assert len(rows) == 500 and rows[-1]["msg_id"] == mid and rows[0]["msg_id"] == f"{101:032x}"


def test_a_message_with_a_shown_row_is_removed_not_offered(tmp_path):
    home = _home(tmp_path)
    mid = _queue(home, "already shown")
    root = pg.inbox_root(home, SID)
    (root / "shown.jsonl").write_text(json.dumps({"msg_id": mid}) + "\n", encoding="utf-8")
    assert pg.offer_mail(home, SID, "p1") is None
    assert _pending(home) == []


def test_a_confirmed_message_writes_a_seen_receipt(tmp_path):
    home = _home(tmp_path)
    mid = _queue(home, "receipted")
    pg.offer_mail(home, SID, "p1")
    pg.confirm_started(home, SID, "p1", True)
    from _unimatrix import observed_state
    assert [row["msg_id"] for row in observed_state.seen_rows(mid)] == [mid]


def test_mail_under_another_session_of_the_same_process_is_offered_and_confirmed(tmp_path):
    home = _home(tmp_path, [{"session_id": SID, "pid": 4242}, {"session_id": OTHER, "pid": 4242}])
    mid = _queue(home, "re-keyed", sid=OTHER)
    assert pg.offer_mail(home, SID, "p1") == pg.shown_line("re-keyed")
    assert pg.confirm_started(home, SID, "p1", True) == [mid]
    assert _pending(home, OTHER) == [] and [r["msg_id"] for r in _rows(home, OTHER)] == [mid]


def test_overdue_mail_lists_only_old_unreported_unproven_records(tmp_path):
    home = _home(tmp_path)
    now = time.time()
    old = _queue(home, "old", queued_at=now - 700)
    _queue(home, "young", queued_at=now - 10)
    _queue(home, "reported", queued_at=now - 700, reported_at=now - 1)
    legacy = _queue(home, "legacy")
    path = pg.inbox_root(home, SID) / "pending" / f"{legacy}.json"
    record = json.loads(path.read_text())
    del record["queued_at"]
    path.write_text(json.dumps(record))
    got = pg.overdue_mail(home, now)
    assert [row["msg_id"] for row in got] == [old]
    assert got[0]["session_id"] == SID and got[0]["sender"] == "peer" and got[0]["text"] == "old"
    assert len(pg.overdue_mail(home, now, bound=5)) == 2
    shown = pg.inbox_root(home, SID) / "shown.jsonl"
    shown.write_text(json.dumps({"msg_id": old}) + "\n", encoding="utf-8")
    assert pg.overdue_mail(home, now) == []


def test_mark_reported_rewrites_the_record_and_never_revives_a_removed_one(tmp_path):
    home = _home(tmp_path)
    mid = _queue(home, "report me", queued_at=1.0)
    path = pg.inbox_root(home, SID) / "pending" / f"{mid}.json"
    assert pg.mark_reported(path, 99.0) is True
    assert json.loads(path.read_text())["reported_at"] == 99.0 and json.loads(path.read_text())["text"] == "report me"
    path.unlink()
    assert pg.mark_reported(path, 100.0) is False
    assert not path.exists() and _pending(home) == []


def test_post_agent_mail_records_sender_and_queue_time(tmp_path, monkeypatch):
    monkeypatch.setattr(pg, "wake", lambda *a, **k: {"woke": False, "live": True})
    before = time.time()
    receipt = pg.post_agent_mail(tmp_path, SID, "hello", sender="peer-x")
    record = json.loads(Path(receipt["custody"]).read_text(encoding="utf-8"))
    assert record["sender"] == "peer-x" and before <= record["queued_at"] <= time.time()
    assert pg.post_agent_mail(tmp_path, SID, "no sender")["queued"] is True
