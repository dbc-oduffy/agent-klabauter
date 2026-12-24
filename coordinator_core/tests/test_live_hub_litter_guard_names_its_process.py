"""The live session-hub litter guard blames a `<host>-<pid>` entry on the process that made it."""
from __future__ import annotations

import os
import platform
import subprocess
import sys

import psutil

from coordinator_core import conftest as cf


def _name(pid: int) -> str:
    return f"{platform.node()}-{pid}"


def test_an_entry_of_a_live_foreign_process_is_not_ours():
    foreign = psutil.Process(os.getpid()).parents()[-1].pid

    assert cf._named_by_a_foreign_live_process(_name(foreign))


def test_an_entry_of_this_process_or_its_child_is_ours():
    child = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE)
    try:
        assert not cf._named_by_a_foreign_live_process(_name(os.getpid()))
        assert not cf._named_by_a_foreign_live_process(_name(child.pid))
    finally:
        child.communicate(b"\n")


def test_an_entry_of_a_dead_process_or_another_shape_stays_flagged():
    child = subprocess.Popen([sys.executable, "-c", ""])
    child.wait()
    dead = child.pid
    del child

    assert psutil.pid_exists(dead) or not cf._named_by_a_foreign_live_process(_name(dead))
    assert not cf._named_by_a_foreign_live_process("oracle-sess")
    assert not cf._named_by_a_foreign_live_process("elsewhere-1")
