"""Tests for agent_pipe.notice_ledger: one send per unchanged outcome, one more per changed outcome."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.agent_pipe import bridge, codex_app_server, notice_ledger, roster
from coordinator_core.agent_pipe.contract import _pipe_root

FROM, SUBJECT, TARGET = "workflow.fire", "fire-1", "peer"


@pytest.fixture(autouse=True)
def _home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))


class _Route:
    """bridge.route double returning scripted statuses and recording every message."""

    def __init__(self, *results: tuple[str, str | None]) -> None:
        self.results = list(results) or [("queued", None)]
        self.sent: list[bridge.BridgeMessage] = []

    def __call__(self, msg: bridge.BridgeMessage) -> bridge.Delivery:
        self.sent.append(msg)
        status, reason = self.results.pop(0) if len(self.results) > 1 else self.results[0]
        return bridge.Delivery(status, reason, msg)


@pytest.fixture
def route(monkeypatch: pytest.MonkeyPatch) -> _Route:
    double = _Route()
    monkeypatch.setattr(bridge, "route", double)
    return double


def _ledger_files() -> list[Path]:
    return sorted((_pipe_root() / "notices").glob("*.json"))


def _outcomes() -> dict:
    (path,) = _ledger_files()
    return json.loads(path.read_text(encoding="utf-8"))


def _bind_codex(monkeypatch: pytest.MonkeyPatch, with_argv: bool = True) -> None:
    binding = {"kind": "codex", "id": "thread-1", "token": None, "argv": ["codex", "app-server"] if with_argv else None}
    monkeypatch.setattr(roster, "resolve", lambda name: dict(binding) if name == TARGET else None)


def _state_reads(monkeypatch: pytest.MonkeyPatch, answer) -> list[tuple]:
    calls: list[tuple] = []

    def fake(argv, thread_id, message_id):
        calls.append((argv, thread_id, message_id))
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(codex_app_server, "submission_state", fake, raising=False)
    return calls


def test_unchanged_delivered_outcome_is_routed_once(route: _Route) -> None:
    first = notice_ledger.deliver(SUBJECT, FROM, TARGET, "done", already_notified=False)
    second = notice_ledger.deliver(SUBJECT, FROM, TARGET, "done")
    third = notice_ledger.deliver(SUBJECT, FROM, TARGET, "done", already_notified=True)
    assert first.status == "queued"
    assert (second.status, third.status) == ("already-delivered", "already-delivered")
    assert len(route.sent) == 1
    assert second.msg.id == first.msg.id
    assert list(_outcomes().values()) == [{"state": "delivered", "message_id": first.msg.id}]


def test_changed_outcome_is_sent_once_with_a_new_id(route: _Route) -> None:
    a = notice_ledger.deliver(SUBJECT, FROM, TARGET, "unknown")
    b = notice_ledger.deliver(SUBJECT, FROM, TARGET, "clean, landed", already_notified=True)
    notice_ledger.deliver(SUBJECT, FROM, TARGET, "clean, landed")
    assert len(route.sent) == 2
    assert a.msg.id != b.msg.id
    assert len(_outcomes()) == 2


def test_message_id_is_stable_across_retries_and_keyed_by_text(route: _Route) -> None:
    route.results = [("unroutable", "codex queue: boom")]
    first = notice_ledger.deliver(SUBJECT, FROM, TARGET, "x")
    second = notice_ledger.deliver(SUBJECT, FROM, TARGET, "x")
    other = notice_ledger.deliver(SUBJECT, FROM, TARGET, "y")
    assert first.msg.id == second.msg.id != other.msg.id


def test_legacy_notified_record_without_a_file_is_seeded_not_routed(route: _Route) -> None:
    got = notice_ledger.deliver(SUBJECT, FROM, TARGET, "done", already_notified=True)
    assert got.status == "already-delivered"
    assert route.sent == []
    assert next(iter(_outcomes().values()))["state"] == "delivered"


def test_legacy_flag_does_not_silence_a_changed_outcome(route: _Route) -> None:
    notice_ledger.deliver(SUBJECT, FROM, TARGET, "first")
    got = notice_ledger.deliver(SUBJECT, FROM, TARGET, "second", already_notified=True)
    assert got.status == "queued"
    assert len(route.sent) == 2


@pytest.mark.parametrize("status,reason", [("refused", "paused:workflow.fire>peer"), ("unroutable", "no binding"),
                                           ("unroutable", "codex binding has no app-server argv")])
def test_refused_send_the_call_created_leaves_no_file_then_sends_on_resume(
        route: _Route, status: str, reason: str) -> None:
    route.results = [(status, reason), ("queued", None)]
    held = notice_ledger.deliver(SUBJECT, FROM, TARGET, "done")
    assert held.status == status
    assert _ledger_files() == []
    sent = notice_ledger.deliver(SUBJECT, FROM, TARGET, "done")
    assert sent.status == "queued"
    assert len(route.sent) == 2


def test_codex_queue_failure_keeps_attempting_and_never_resends_on_present_read(
        route: _Route, monkeypatch: pytest.MonkeyPatch) -> None:
    _bind_codex(monkeypatch)
    route.results = [("unroutable", "codex queue: timed out")]
    first = notice_ledger.deliver(SUBJECT, FROM, TARGET, "done")
    assert first.status == "unroutable"
    assert next(iter(_outcomes().values()))["state"] == "attempting"
    reads = _state_reads(monkeypatch, True)
    again = notice_ledger.deliver(SUBJECT, FROM, TARGET, "done")
    assert (again.status, again.reason) == ("queued", "already accepted")
    assert reads == [(["codex", "app-server"], "thread-1", first.msg.id)]
    assert len(route.sent) == 1
    assert next(iter(_outcomes().values()))["state"] == "delivered"
    assert notice_ledger.deliver(SUBJECT, FROM, TARGET, "done").status == "already-delivered"


def test_absent_read_back_routes_again_with_the_same_id(route: _Route, monkeypatch: pytest.MonkeyPatch) -> None:
    _bind_codex(monkeypatch)
    route.results = [("unroutable", "codex queue: timed out"), ("queued", None)]
    first = notice_ledger.deliver(SUBJECT, FROM, TARGET, "done")
    _state_reads(monkeypatch, False)
    second = notice_ledger.deliver(SUBJECT, FROM, TARGET, "done")
    assert second.status == "queued"
    assert [m.id for m in route.sent] == [first.msg.id, first.msg.id]
    assert next(iter(_outcomes().values()))["state"] == "delivered"


def test_unreadable_codex_state_sends_nothing_and_stays_attempting(
        route: _Route, monkeypatch: pytest.MonkeyPatch) -> None:
    _bind_codex(monkeypatch)
    route.results = [("unroutable", "codex queue: timed out")]
    notice_ledger.deliver(SUBJECT, FROM, TARGET, "done")
    _state_reads(monkeypatch, TimeoutError("queue/list"))
    got = notice_ledger.deliver(SUBJECT, FROM, TARGET, "done")
    assert got.status == "unroutable"
    assert got.reason.startswith("codex acceptance unknown:")
    assert len(route.sent) == 1
    assert next(iter(_outcomes().values()))["state"] == "attempting"


def test_attempting_survives_a_pause_and_an_unbound_tick_without_dropping(
        route: _Route, monkeypatch: pytest.MonkeyPatch) -> None:
    _bind_codex(monkeypatch)
    route.results = [("unroutable", "codex queue: timed out"), ("refused", "paused:workflow.fire>peer"),
                     ("unroutable", "no binding"), ("queued", None)]
    notice_ledger.deliver(SUBJECT, FROM, TARGET, "done")
    _state_reads(monkeypatch, False)
    assert notice_ledger.deliver(SUBJECT, FROM, TARGET, "done").status == "refused"
    monkeypatch.setattr(roster, "resolve", lambda name: None)
    assert notice_ledger.deliver(SUBJECT, FROM, TARGET, "done").status == "unroutable"
    assert next(iter(_outcomes().values()))["state"] == "attempting"
    _bind_codex(monkeypatch)
    reads = _state_reads(monkeypatch, True)
    assert notice_ledger.deliver(SUBJECT, FROM, TARGET, "done").reason == "already accepted"
    assert len(reads) == 1
    assert len(route.sent) == 3


def test_ledger_write_failure_propagates_before_any_send(route: _Route, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(notice_ledger, "atomic_write_bytes", boom)
    with pytest.raises(OSError):
        notice_ledger.deliver(SUBJECT, FROM, TARGET, "done")
    assert route.sent == []


def test_ledger_file_is_one_hashed_name_per_notice_under_the_pipe_root(route: _Route, tmp_path: Path) -> None:
    notice_ledger.deliver(SUBJECT, FROM, TARGET, "a")
    notice_ledger.deliver(SUBJECT, FROM, TARGET, "b")
    notice_ledger.deliver("fire-2", FROM, TARGET, "a")
    files = _ledger_files()
    assert len(files) == 2
    assert all(f.parent == tmp_path / "agent-pipe" / "notices" and len(f.stem) == 64 for f in files)
