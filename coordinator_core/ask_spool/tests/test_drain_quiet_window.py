"""An open quiet window holds a spool retry and an engine-minted recovery; a first fire goes ahead; a held retry is no drain."""

from __future__ import annotations

import pytest

from coordinator_core import quiet_window
from coordinator_core.ask_spool import drain


@pytest.fixture
def window(monkeypatch):
    state = {"open": True}
    monkeypatch.setattr(quiet_window, "held", lambda work, now=None: f"{work} waits" if state["open"] else None)
    return state


def test_a_retry_and_a_recovery_wait_while_the_window_is_open_and_a_first_fire_does_not(window):
    assert drain.waits_for_quiet_window({"fire_attempts": 1}) is True
    assert drain.waits_for_quiet_window({"recovery_event": "e"}) is True
    assert drain.waits_for_quiet_window({"fire_attempts": 0}) is False
    assert drain.waits_for_quiet_window({}) is False


def test_nothing_waits_once_the_window_has_lapsed(window):
    window["open"] = False
    assert drain.waits_for_quiet_window({"fire_attempts": 2}) is False
    assert drain.waits_for_quiet_window({"recovery_event": "e"}) is False


def test_a_due_retry_is_not_the_cause_of_a_drain_while_held_and_is_after_the_window(window, tmp_path, monkeypatch):
    kicks: list = []
    monkeypatch.setattr(drain, "_owed_fires", lambda root: {"s1": 0.0})
    monkeypatch.setattr(drain, "_owed_waits", lambda root, sid: drain.waits_for_quiet_window({"fire_attempts": 1}))
    assert drain.held_tick([tmp_path], kicks.append, now=10.0) is True
    assert kicks == []
    window["open"] = False
    drain.held_tick([tmp_path], kicks.append, now=10.0)
    assert kicks == [tmp_path]


def test_a_first_launch_owed_fire_still_kicks_a_drain_while_the_window_is_open(window, tmp_path, monkeypatch):
    kicks: list = []
    monkeypatch.setattr(drain, "_owed_fires", lambda root: {"s1": 0.0})
    monkeypatch.setattr(drain, "_owed_waits", lambda root, sid: drain.waits_for_quiet_window({"fire_attempts": 0}))
    drain.held_tick([tmp_path], kicks.append, now=10.0)
    assert kicks == [tmp_path]
