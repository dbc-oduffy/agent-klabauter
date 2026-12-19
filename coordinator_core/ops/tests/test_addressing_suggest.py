"""coordinator_core.ops.tests.test_addressing_suggest -- the "addressing.suggest" op, through its default call with a fake snapshot."""

from __future__ import annotations

import os

import psutil
import pytest

from coordinator_core.ipc import CallerFacingValidationError
from coordinator_core.ops.addressing_suggest import _addressing_suggest
from coordinator_core.session import harness_registry as hr
from coordinator_core.session import peer_roster


def _record(name, socket):
    pid = os.getpid()
    return hr.RegistryRecord(
        pid=pid, start_epoch=psutil.Process(pid).create_time(), cwd="/repo/x", name=name, messaging_socket_path=socket
    )


@pytest.fixture
def live(monkeypatch):
    snap = {
        "sid-a": _record("agent-klabauter", "/sock/a.sock"),
        "sid-b": _record("agent-klabauter-74f4", "/sock/b.sock"),
        "sid-c": _record("other-session", "/sock/c.sock"),
    }
    monkeypatch.setattr(hr, "snapshot", lambda: snap)
    monkeypatch.setattr(hr, "self_record", lambda: None)
    return snap


def test_default_call_transposed_letter_and_missing_suffix(live):
    assert _addressing_suggest({"name": "agent-klabauter-7f44"}) == {
        "suggestions": ["agent-klabauter-74f4", "agent-klabauter"]}


def test_default_call_no_match_is_empty(live):
    assert _addressing_suggest({"name": "qqqqzzzzxxxx"}) == {"suggestions": []}


def test_default_call_limit(live):
    assert _addressing_suggest({"name": "agent-klabauter-7f44", "limit": 1}) == {
        "suggestions": ["agent-klabauter-74f4"]}


def test_name_live_only_on_another_box_is_not_returned(live):
    rows = [{"name": "agent-klabauter-74f4", "same_box": False, "live": True, "stale": False}]
    assert _addressing_suggest({"name": "agent-klabauter-7f44", "rows": rows}) == {"suggestions": []}


def test_default_call_drops_a_roster_row_on_a_foreign_box(monkeypatch):
    from types import SimpleNamespace

    roster = [
        SimpleNamespace(name="agent-klabauter-74f4", address="agent-klabauter-74f4", box="far-box"),
        SimpleNamespace(name="agent-klabauter", address="agent-klabauter", box="this-box"),
    ]
    monkeypatch.setattr(peer_roster, "build_roster", lambda **k: roster)
    monkeypatch.setattr(peer_roster, "_local_box", lambda: "this-box")
    assert _addressing_suggest({"name": "agent-klabauter-7f44"}) == {"suggestions": ["agent-klabauter"]}


def test_stale_and_dead_rows_are_dropped(live):
    rows = [
        {"name": "agent-klabauter-74f4", "same_box": True, "live": True, "stale": True},
        {"name": "agent-klabauter-7f4", "same_box": True, "live": False, "stale": False},
        {"name": "agent-klabauter-7f45", "same_box": True, "live": True, "stale": False},
    ]
    assert _addressing_suggest({"name": "agent-klabauter-7f44", "rows": rows}) == {
        "suggestions": ["agent-klabauter-7f45"]}


def test_supplied_rows_cause_no_roster_read(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("roster read")

    monkeypatch.setattr(peer_roster, "build_roster", boom)
    rows = [{"name": "agent-klabauter-7f45", "same_box": True, "live": True, "stale": False}]
    assert _addressing_suggest({"name": "agent-klabauter-7f44", "rows": rows}) == {
        "suggestions": ["agent-klabauter-7f45"]}


def test_failed_census_is_an_error_not_an_empty_list(monkeypatch):
    def broken():
        raise OSError("registry unreadable")

    monkeypatch.setattr(hr, "snapshot", broken)
    with pytest.raises(OSError):
        _addressing_suggest({"name": "agent-klabauter-7f44"})


def test_empty_snapshot_is_an_error(monkeypatch):
    monkeypatch.setattr(hr, "snapshot", lambda: {})
    with pytest.raises(peer_roster.EmptySnapshotError):
        _addressing_suggest({"name": "agent-klabauter-7f44"})


@pytest.mark.parametrize("params", [
    {}, {"name": 3}, {"name": "a", "box": "x"}, {"name": "a", "limit": "2"}, {"name": "a", "limit": True},
    {"name": "a", "rows": "nope"}, {"name": "a", "rows": ["x"]},
])
def test_unknown_or_wrongly_typed_param_is_refused(params):
    with pytest.raises(CallerFacingValidationError):
        _addressing_suggest(params)
