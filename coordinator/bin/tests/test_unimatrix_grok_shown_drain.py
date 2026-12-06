"""The Grok Stop hook drains mail the listener spooled under a re-keyed session id."""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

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


def _clean_env(monkeypatch) -> None:
    for key in ("GROK_SESSION_ID", "COORDINATOR_PARENT_SESSION_ID", "COORDINATOR_AGENT_WORKER",
                "COORDINATOR_AGENT_ROLE"):
        monkeypatch.delenv(key, raising=False)


def test_hook_drains_mail_spooled_under_the_first_id_of_a_resumed_process(tmp_path, monkeypatch):
    _clean_env(monkeypatch)
    _registry(tmp_path, [{"session_id": OLD, "pid": 4242, "opened_at": "2026-12-05T11:00:00Z"},
                         {"session_id": NEW, "pid": 4242, "opened_at": "2026-12-05T11:30:00Z"}])
    pg.append_shown(tmp_path, OLD, "UNIMATRIX-AGENT-MAIL [a] stale-keyed")
    decision = _stop().decide({"promptId": "p1", "session_id": NEW}, home=tmp_path)
    assert decision == {"decision": "block", "reason": "UNIMATRIX-AGENT-MAIL [a] stale-keyed"}
    assert _stop().decide({"promptId": "p2", "session_id": NEW}, home=tmp_path) is None


def test_hook_does_not_drain_another_process_session(tmp_path, monkeypatch):
    _clean_env(monkeypatch)
    _registry(tmp_path, [{"session_id": NEW, "pid": 4242}, {"session_id": OTHER, "pid": 9999}])
    pg.append_shown(tmp_path, OTHER, "UNIMATRIX-AGENT-MAIL [a] not mine")
    assert _stop().decide({"promptId": "p1", "session_id": NEW}, home=tmp_path) is None
    assert pg.take_shown(tmp_path, OTHER) == "UNIMATRIX-AGENT-MAIL [a] not mine"


def test_hook_with_no_registry_still_drains_its_own_id(tmp_path, monkeypatch):
    _clean_env(monkeypatch)
    pg.append_shown(tmp_path, NEW, "UNIMATRIX-AGENT-MAIL [a] direct")
    assert _stop().decide({"promptId": "p1", "session_id": NEW}, home=tmp_path)["reason"].endswith("direct")


def test_lock_failure_leaves_mail_pending_and_does_not_raise(tmp_path, monkeypatch):
    _clean_env(monkeypatch)
    pg.append_shown(tmp_path, NEW, "UNIMATRIX-AGENT-MAIL [a] locked")

    def broken(root):
        raise OSError("locking failed")

    monkeypatch.setattr(pg, "_lock_shown", broken)
    assert _stop().decide({"promptId": "p1", "session_id": NEW}, home=tmp_path) is None
    monkeypatch.undo()
    assert pg.take_shown(tmp_path, NEW) == "UNIMATRIX-AGENT-MAIL [a] locked"
