"""Quiet window: round trip, expiry at read time, refusals, malformed records, apostrophes."""

from datetime import datetime, timedelta, timezone

import pytest

from coordinator_core import machine_resolver, quiet_window
from coordinator_core.testing.registry_sandbox import sandbox_registry_dir

T0 = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _sandbox(monkeypatch, tmp_path):
    sandbox_registry_dir(monkeypatch, tmp_path / "reg")


def test_unset_is_no_window():
    assert quiet_window.read(T0) is None
    assert quiet_window.held("sweep", T0) is None


def test_open_then_read_then_expire_without_close():
    window, replaced = quiet_window.open_window("me", "bench", 1, now=T0)
    assert replaced is None
    got = quiet_window.read(T0 + timedelta(seconds=30))
    assert got == window and got.owner == "me" and got.reason == "bench"
    line = quiet_window.held("sweep", T0 + timedelta(seconds=30))
    assert "sweep" in line and "me" in line and "bench" in line and window.expires_at.isoformat() in line
    assert quiet_window.read(T0 + timedelta(minutes=1)) is None
    assert quiet_window.held("sweep", T0 + timedelta(minutes=2)) is None


def test_apostrophe_reason_round_trips():
    quiet_window.open_window("me", "it's a bench", 5, now=T0)
    assert quiet_window.read(T0).reason == "it's a bench"


def test_open_over_live_window_reports_replaced():
    quiet_window.open_window("a", "first", 10, now=T0)
    _, replaced = quiet_window.open_window("b", "second", 10, now=T0)
    assert replaced.owner == "a"
    assert quiet_window.read(T0).owner == "b"


@pytest.mark.parametrize("owner,reason,minutes", [("", "r", 1), ("o", "  ", 1), ("o", "r", 0), ("o", "r", -3), ("o", "r", 24 * 60 + 1)])
def test_open_refuses_bad_input_and_writes_nothing(owner, reason, minutes):
    with pytest.raises(ValueError):
        quiet_window.open_window(owner, reason, minutes, now=T0)
    assert quiet_window.read(T0) is None


def test_open_accepts_the_maximum():
    quiet_window.open_window("o", "r", 24 * 60, now=T0)
    assert quiet_window.read(T0) is not None


@pytest.mark.parametrize(
    "raw",
    [
        "not json",
        "[1]",
        '{"owner":"o","reason":"r"}',
        '{"owner":"","reason":"r","expires_at":"2026-12-19T12:30:00+00:00"}',
        '{"owner":"o","reason":"r","expires_at":"garbage"}',
        '{"owner":"o","reason":"r","expires_at":"2026-12-25T12:00:00+00:00"}',
    ],
)
def test_malformed_or_too_far_ahead_is_no_window(raw):
    machine_resolver.registry_set(quiet_window.KEY, raw)
    assert quiet_window.read(T0) is None


def test_unreadable_registry_is_no_window(monkeypatch):
    def boom(key):
        raise OSError("unreadable")

    monkeypatch.setattr(machine_resolver, "registry_get", boom)
    assert quiet_window.read(T0) is None


def test_close_removes_the_key():
    quiet_window.open_window("o", "r", 5, now=T0)
    assert quiet_window.close_window() is True
    assert quiet_window.read(T0) is None
    assert quiet_window.close_window() is False


def test_cli_open_status_close(capsys):
    assert quiet_window.main(["open", "--owner", "me", "--reason", "bench", "--minutes", "1"]) == 0
    capsys.readouterr()
    assert quiet_window.main(["status"]) == 0
    out = capsys.readouterr().out
    assert "owner=me" in out and "reason=bench" in out and "expires_at=" in out
    assert quiet_window.main(["open", "--owner", "", "--reason", "x", "--minutes", "1"]) == 2
    assert quiet_window.main(["close"]) == 0
    quiet_window.main(["status"])
    assert capsys.readouterr().out.strip().endswith("closed")
