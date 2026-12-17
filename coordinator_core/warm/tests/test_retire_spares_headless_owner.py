"""`election._terminate_process_tree` retires the old server and its pool but never a headless workflow worker."""

from __future__ import annotations

import sys
from dataclasses import dataclass, field

import psutil
import pytest

from coordinator_core.warm import election, hang_restart

_WORKER_MODULE = "coordinator_core.ops.workflow_fire.headless"


@dataclass
class _Proc:
    pid: int
    args: list[str]
    children_of: list = field(default_factory=list)
    terminated: list = field(default_factory=list)

    def children(self, recursive=False):
        return self.children_of

    def cmdline(self):
        return self.args

    def create_time(self):
        return float(self.pid)

    def is_running(self):
        return True

    def terminate(self):
        self.terminated.append(self.pid)

    def kill(self):
        self.terminated.append(self.pid)


def _retire(monkeypatch: pytest.MonkeyPatch, root: _Proc, kids: list[_Proc]) -> list[int]:
    root.children_of = kids
    monkeypatch.setattr(psutil, "Process", lambda pid: root)
    monkeypatch.setattr(psutil, "wait_procs", lambda procs, timeout: (list(procs), []))
    # Classification of pool roles is _pool_victims' own contract; here every non-excluded child is a victim.
    seen: list[list[int]] = []

    def pass_through(children, server):
        seen.append([c.pid for c in children])
        return list(children), set()

    monkeypatch.setattr(hang_restart, "_pool_victims", pass_through)
    election._terminate_process_tree(root.pid)
    return seen[0]


def test_headless_worker_is_never_offered_for_termination(monkeypatch: pytest.MonkeyPatch) -> None:
    root = _Proc(100, [sys.executable, "server.py"])
    owner = _Proc(101, [sys.executable, "-P", "-m", _WORKER_MODULE, "--record", "x.json"])
    pool = _Proc(102, [sys.executable, "-c", "pool"])

    offered = _retire(monkeypatch, root, [owner, pool])

    assert offered == [pool.pid]
    assert owner.terminated == []
    assert pool.terminated == [pool.pid] and root.terminated == [root.pid]


def test_unreadable_cmdline_is_left_to_the_pool_classifier(monkeypatch: pytest.MonkeyPatch) -> None:
    root = _Proc(100, [sys.executable, "server.py"])
    pool = _Proc(102, [sys.executable, "-c", "pool"])

    def denied():
        raise psutil.AccessDenied(pool.pid)

    pool.cmdline = denied  # type: ignore[method-assign]

    assert _retire(monkeypatch, root, [pool]) == [pool.pid]
