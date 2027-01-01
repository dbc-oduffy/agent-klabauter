"""A fire child that outlives the spawning call is waited, so its exit leaves no zombie."""
import os
import subprocess
import sys
import time

import pytest

from coordinator_core.ops.workflow_fire import fire

posix_only = pytest.mark.skipif(os.name != "posix", reason="zombies are a POSIX concern")


def _state(pid):
    """First letter of the process state from ``ps``; empty once the pid is gone."""
    out = subprocess.run(
        ["ps", "-o", "stat=", "-p", str(pid)],
        capture_output=True,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout
    return out.strip()[:1]


@posix_only
def test_running_child_is_reaped_after_it_exits():
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.3)"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    fire.reap_in_background(proc)
    deadline = time.time() + 10
    while proc.returncode is None and time.time() < deadline:
        time.sleep(0.05)
    assert proc.returncode == 0
    assert _state(proc.pid) != "Z"


@posix_only
def test_unreaped_child_stays_zombie_without_helper():
    proc = subprocess.Popen([sys.executable, "-c", "pass"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    deadline = time.time() + 10
    while _state(proc.pid) != "Z" and time.time() < deadline:
        time.sleep(0.05)
    assert _state(proc.pid) == "Z"
    proc.wait()


def test_helper_is_noop_for_exited_or_non_posix(monkeypatch):
    proc = subprocess.Popen([sys.executable, "-c", "pass"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    proc.wait()
    fire.reap_in_background(proc)
    monkeypatch.setattr(fire.os, "name", "nt")
    fire.reap_in_background(subprocess.Popen([sys.executable, "-c", "pass"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).__enter__())
