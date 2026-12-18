"""A fire child that outlives the spawning call is waited, so its exit leaves no zombie."""
import os
import subprocess
import sys
import time

import pytest

from coordinator_core.ops.workflow_fire import fire

posix_only = pytest.mark.skipif(os.name != "posix", reason="zombies are a POSIX concern")


def _state(pid):
    with open(f"/proc/{pid}/stat") as handle:
        return handle.read().rsplit(")", 1)[1].split()[0]


@posix_only
def test_running_child_is_reaped_after_it_exits():
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.3)"])
    fire.reap_in_background(proc)
    deadline = time.time() + 10
    while proc.returncode is None and time.time() < deadline:
        time.sleep(0.05)
    assert proc.returncode == 0
    assert not os.path.exists(f"/proc/{proc.pid}") or _state(proc.pid) != "Z"


@posix_only
def test_unreaped_child_stays_zombie_without_helper():
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    time.sleep(1)
    assert _state(proc.pid) == "Z"
    proc.wait()


def test_helper_is_noop_for_exited_or_non_posix(monkeypatch):
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    fire.reap_in_background(proc)
    monkeypatch.setattr(fire.os, "name", "nt")
    fire.reap_in_background(subprocess.Popen([sys.executable, "-c", "pass"]).__enter__())
