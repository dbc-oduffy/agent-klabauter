"""The Grok Stop hook offers mail queued under a re-keyed session id and records it shown once a round starts."""
from __future__ import annotations

import importlib.util
import json
import sys
import time
import uuid
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BIN))
from _unimatrix.adapters import grok as pg  # noqa: E402

OLD, NEW, OTHER = "sid-old-0001", "sid-new-0002", "sid-other-0003"


def _stop():
    spec = importlib.util.spec_from_file_location("unimatrix_grok_stop_drain", BIN / "unimatrix-grok-stop.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _registry(home: Path, rows: list) -> None:
    (home / "active_sessions.json").write_text(json.dumps(rows), encoding="utf-8")


@pytest.fixture(autouse=True)
def _clean_env(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    for key in ("GROK_SESSION_ID", "COORDINATOR_PARENT_SESSION_ID", "COORDINATOR_AGENT_WORKER",
                "COORDINATOR_AGENT_ROLE"):
        monkeypatch.delenv(key, raising=False)


def _queue(home: Path, sid: str, text: str) -> str:
    msg_id = uuid.uuid4().hex
    pending = pg.inbox_root(home, sid) / "pending"
    pending.mkdir(parents=True, exist_ok=True)
    (pending / f"{msg_id}.json").write_text(
        json.dumps({"msg_id": msg_id, "role": "agent", "text": text, "queued_at": time.time()}), encoding="utf-8")
    return msg_id


def _pending(home: Path, sid: str) -> list:
    return sorted(p.stem for p in (pg.inbox_root(home, sid) / "pending").glob("*.json"))


def _shown(home: Path, sid: str) -> list:
    path = pg.inbox_root(home, sid) / "shown.jsonl"
    return [json.loads(line)["msg_id"] for line in path.read_text(encoding="utf-8").splitlines()] if path.is_file() else []


def test_hook_drains_mail_spooled_under_the_first_id_of_a_resumed_process(tmp_path):
    _registry(tmp_path, [{"session_id": OLD, "pid": 4242, "opened_at": "2026-12-05T11:00:00Z"},
                         {"session_id": NEW, "pid": 4242, "opened_at": "2026-12-05T11:30:00Z"}])
    mid = _queue(tmp_path, OLD, "[a] stale-keyed")
    decision = _stop().decide({"promptId": "p1", "session_id": NEW}, home=tmp_path)
    assert decision == {"decision": "block", "reason": "UNIMATRIX-AGENT-MAIL [a] stale-keyed"}
    assert _stop().decide({"promptId": "p1", "stopHookActive": True, "session_id": NEW}, home=tmp_path) is None
    assert _pending(tmp_path, OLD) == [] and _shown(tmp_path, OLD) == [mid]


def test_hook_does_not_drain_another_process_session(tmp_path):
    _registry(tmp_path, [{"session_id": NEW, "pid": 4242}, {"session_id": OTHER, "pid": 9999}])
    mid = _queue(tmp_path, OTHER, "[a] not mine")
    assert _stop().decide({"promptId": "p1", "session_id": NEW}, home=tmp_path) is None
    assert _stop().decide({"promptId": "p1", "stopHookActive": True, "session_id": NEW}, home=tmp_path) is None
    assert _pending(tmp_path, OTHER) == [mid] and _shown(tmp_path, OTHER) == []


def test_hook_with_no_registry_still_offers_its_own_id(tmp_path):
    _queue(tmp_path, NEW, "[a] direct")
    assert _stop().decide({"promptId": "p1", "session_id": NEW}, home=tmp_path)["reason"].endswith("direct")


def test_lock_failure_leaves_mail_pending_and_does_not_raise(tmp_path, monkeypatch):
    mid = _queue(tmp_path, NEW, "[a] locked")

    def broken(root):
        raise OSError("locking failed")

    monkeypatch.setattr(pg, "_lock_shown", broken)
    assert _stop().decide({"promptId": "p1", "session_id": NEW}, home=tmp_path) is None
    assert _stop().decide({"promptId": "p1", "stopHookActive": True, "session_id": NEW}, home=tmp_path) is None
    monkeypatch.undo()
    assert _pending(tmp_path, NEW) == [mid] and _shown(tmp_path, NEW) == []
