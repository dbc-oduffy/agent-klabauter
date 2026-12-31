"""A run_git on a dispatch pool worker is wall-bounded below STALL_DUMP_SECS by default."""
from __future__ import annotations

import subprocess
import sys
import time

import pytest

from coordinator_core.git import run as run_mod
from coordinator_core.git.run import run_git
from coordinator_core.warm import pool_hold, server


@pytest.fixture(autouse=True)
def _restore_ceiling():
    before = pool_hold.ceiling()
    yield
    pool_hold.set_ceiling(before)


class _Wedged:
    """Popen stand-in: communicate/wait time out, kill() is a no-op (git in an uninterruptible read)."""

    returncode = None
    stdin = stdout = stderr = None

    def __init__(self, *a, **kw):
        pass

    def communicate(self, input=None, timeout=None):
        time.sleep(timeout)
        raise subprocess.TimeoutExpired("git", timeout)

    def wait(self, timeout=None):
        time.sleep(timeout if timeout is not None else 3600)
        raise subprocess.TimeoutExpired("git", timeout)

    def kill(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.wait()


def _shrunk(monkeypatch, scale: float) -> float:
    monkeypatch.setattr(server, "STALL_DUMP_SECS", server.STALL_DUMP_SECS * scale)
    monkeypatch.setattr(run_mod, "_CAPPED_REAP_SECS", run_mod._CAPPED_REAP_SECS * scale)
    monkeypatch.setattr(run_mod, "_SPAWN_SCHEDULING_HEADROOM_SECS", 100.0 * scale)
    monkeypatch.setattr(subprocess, "Popen", _Wedged)
    return server.STALL_DUMP_SECS


def test_off_pool_ceiling_is_none() -> None:
    pool_hold.set_ceiling(None)
    assert pool_hold.ceiling() is None


def test_margin_covers_the_capped_reap() -> None:
    assert server._POOL_HOLD_MARGIN_SECS > run_mod._CAPPED_REAP_SECS


def test_worker_init_sets_ceiling_below_stall_dump(monkeypatch: pytest.MonkeyPatch) -> None:
    pool_hold.set_ceiling(None)
    for name in (
        "_prime_posix_worker", "_raise_worker_priority", "_bind_null_std_streams",
        "_bind_worker_stderr_log", "_arm_worker_stack_dump", "_log_priority_boost",
        "_import_hook_chain",
    ):
        monkeypatch.setattr(server, name, lambda *a, **k: True if name == "_prime_posix_worker" else None)

    class _NoThread:
        def __init__(self, *a, **k):
            pass

        def start(self):
            pass

    monkeypatch.setattr(server.threading, "Thread", _NoThread)
    from coordinator_core import win_portability

    monkeypatch.setattr(win_portability, "install_console_less_spawn_default", lambda: None)
    from coordinator_core.warm import residency

    monkeypatch.setattr(residency, "mark_resident", lambda: None)
    server._worker_process_init()
    assert pool_hold.ceiling() == server.STALL_DUMP_SECS - server._POOL_HOLD_MARGIN_SECS
    assert pool_hold.ceiling() < server.STALL_DUMP_SECS


@pytest.mark.deliberate_wall_clock(reason="git sleeps; the ceiling must end it")
def test_absent_wall_cap_is_bounded_by_the_ceiling(monkeypatch: pytest.MonkeyPatch) -> None:
    stall = _shrunk(monkeypatch, 0.02)
    pool_hold.set_ceiling(stall * 0.75)
    t0 = time.monotonic()
    res = run_git(["log"])
    assert res.timed_out
    assert time.monotonic() - t0 < stall


@pytest.mark.deliberate_wall_clock(reason="git sleeps; the cap must end it")
def test_explicit_wall_cap_narrows_below_the_ceiling(monkeypatch: pytest.MonkeyPatch) -> None:
    stall = _shrunk(monkeypatch, 0.02)
    pool_hold.set_ceiling(stall * 0.75)
    t0 = time.monotonic()
    res = run_git(["log"], wall_cap=stall * 0.1)
    assert res.timed_out
    assert time.monotonic() - t0 < stall * 0.5


@pytest.mark.deliberate_wall_clock(reason="git sleeps; the ceiling must end it")
def test_explicit_wall_cap_cannot_widen_past_the_ceiling(monkeypatch: pytest.MonkeyPatch) -> None:
    stall = _shrunk(monkeypatch, 0.02)
    pool_hold.set_ceiling(stall * 0.75)
    t0 = time.monotonic()
    res = run_git(["log"], wall_cap=stall * 50)
    assert res.timed_out
    assert time.monotonic() - t0 < stall


def test_off_pool_no_ceiling_leaves_the_wall_unbounded_by_it(monkeypatch: pytest.MonkeyPatch) -> None:
    pool_hold.set_ceiling(None)
    res = run_git(["--version"])
    assert res.returncode == 0 and not res.timed_out
    assert res.stdout.startswith("git version")


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX pipe-close path")
def test_ceiling_applied_run_still_returns_stdout_on_a_healthy_git() -> None:
    pool_hold.set_ceiling(server.STALL_DUMP_SECS - server._POOL_HOLD_MARGIN_SECS)
    res = run_git(["--version"])
    assert res.returncode == 0 and not res.timed_out
