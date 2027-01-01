
from __future__ import annotations

import os
import subprocess
import sys

import pytest


@pytest.fixture
def sent(monkeypatch):
    calls = []
    guarded = os.kill
    monkeypatch.setitem(guarded.__globals__, "_real_os_kill", lambda pid, sig: calls.append((pid, sig)))
    return guarded, calls


def test_os_kill_is_the_tripwire():
    assert os.kill.__name__ == "_guarded_os_kill"


@pytest.mark.parametrize("pid", [0, -1])
def test_console_and_group_wide_pids_refused(sent, pid):
    guarded, calls = sent
    with pytest.raises(guarded.__globals__["ForeignProcessKill"]):
        guarded(pid, 0)
    assert calls == []


def test_parent_process_refused(sent):
    guarded, calls = sent
    with pytest.raises(guarded.__globals__["ForeignProcessKill"]):
        guarded(os.getppid(), 15)
    assert calls == []


def test_what_the_session_left_behind_may_be_ended_while_the_reaper_names_it(sent, monkeypatch):
    from coordinator_core.testing import orphan_reaper

    guarded, calls = sent
    monkeypatch.setattr(orphan_reaper, "ending", {os.getppid()})
    guarded(os.getppid(), 15)
    assert calls == [(os.getppid(), 15)]


@pytest.mark.skipif(sys.platform == "win32", reason="signal 0 is CTRL_C_EVENT on Windows")
def test_a_posix_liveness_probe_of_a_foreign_pid_passes(sent):
    guarded, calls = sent
    guarded(os.getppid(), 0)
    assert calls == [(os.getppid(), 0)]


def test_a_windows_signal_zero_to_a_foreign_pid_refused(sent, monkeypatch):
    guarded, calls = sent
    monkeypatch.setattr(sys, "platform", "win32")
    with pytest.raises(guarded.__globals__["ForeignProcessKill"]):
        guarded(os.getppid(), 0)
    assert calls == []


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_own_child_allowed(sent):
    guarded, calls = sent
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        guarded(child.pid, 0)
        assert calls == [(child.pid, 0)]
    finally:
        child.kill()
        child.wait()
