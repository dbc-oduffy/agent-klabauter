"""
coordinator_core.testing.test_suite_mutex — scoped tests for the machine-wide
test-suite mutex (`suite_mutex.py`).

Purpose: exercises the acquire/release round-trip, cross-owner exclusion, both
staleness signals (dead PID and TTL expiry), re-entrancy, non-owner release
safety, and the never-raises contract on `holder()`.

Spec backlink: cross-repo/inbox/2026-07-23-claude-central-em-test-suite-invocation-guards.md § ask 4
Spec backlink: DoE coordinator/docs/wiki/test-environment-discipline.md §5, §6

Negative-spec:
    - Does NOT touch the real machine-wide lock. Every test repoints
      `COORDINATOR_SETTINGS_HOME` at a `tmp_path` via an autouse fixture, so a
      test run can never contend with — or reclaim — a live suite run's lock.
    - Does NOT assert on wall-clock sleep durations from the backoff poll
      (flaky); the blocking path is asserted on its return value only.
"""

from __future__ import annotations

import subprocess
import json
import os
from pathlib import Path

import pytest

from coordinator_core.testing import suite_mutex

pytestmark = [
    pytest.mark.spawns_process,
    pytest.mark.cadence,
]


@pytest.fixture(autouse=True)
def sandboxed_settings_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "settings-home"
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    return home


def _write_meta(pid: int, owner: str, started_at: str, cmd: str = "pytest") -> Path:
    path = suite_mutex.lock_path()
    path.mkdir(parents=True, exist_ok=True)
    (path / "meta.json").write_text(
        json.dumps({"pid": pid, "owner": owner, "started_at": started_at, "cmd": cmd}),
        encoding="utf-8",
    )
    return path


def _iso_ago(seconds: float) -> str:
    """Return an ISO-8601 UTC stamp `seconds` in the past."""
    from datetime import datetime, timedelta, timezone

    stamp = datetime.now(timezone.utc) - timedelta(seconds=seconds)
    return stamp.replace(microsecond=0).isoformat().replace("+00:00", "Z")


_DEAD_PID = 2_000_000_011
_FAKE_STATE: dict = {}
_FAKE_CREATE: dict = {}


@pytest.fixture(autouse=True)
def fake_pid_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    """Liveness and create time come from fakes: `_DEAD_PID` reads dead, every
    other pid reads as the real probe says, and no create time is known unless
    a test sets one (the test process itself post-dates the back-dated locks)."""
    from coordinator_core.ask_spool import record

    real_state = record.pid_state
    _FAKE_STATE.clear()
    _FAKE_CREATE.clear()
    _FAKE_STATE[_DEAD_PID] = False
    monkeypatch.setattr(record, "pid_state", lambda pid: _FAKE_STATE[pid] if pid in _FAKE_STATE else real_state(pid))
    monkeypatch.setattr(record, "pid_create_time", lambda pid: _FAKE_CREATE.get(pid))


def _dead_pid() -> int:
    return _DEAD_PID


def _heartbeat_meta(pid: int, heartbeat_ago: float, started_ago: float = 60.0) -> Path:
    path = _write_meta(pid=pid, owner="hb-session", started_at=_iso_ago(started_ago))
    meta = json.loads((path / "meta.json").read_text(encoding="utf-8"))
    meta["heartbeat_at"] = _iso_ago(heartbeat_ago)
    (path / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    return path


def test_lock_path_is_under_settings_home() -> None:
    path = suite_mutex.lock_path()
    assert path.parent == Path(os.environ["COORDINATOR_SETTINGS_HOME"])
    assert path.name == "test-suite-mutex.lock"
    assert os.environ["COORDINATOR_SETTINGS_HOME"] in str(path)


def test_holder_on_free_lock_returns_none() -> None:
    assert suite_mutex.holder() is None


def test_acquire_release_round_trip() -> None:
    assert suite_mutex.acquire("session-a", "python3 -m pytest") is True

    current = suite_mutex.holder()
    assert current is not None
    assert current["owner"] == "session-a"
    assert current["pid"] == os.getpid()
    assert current["cmd"] == "python3 -m pytest"
    assert current["started_at"].endswith("Z")

    suite_mutex.release("session-a")
    assert suite_mutex.holder() is None
    assert not suite_mutex.lock_path().exists()


def test_second_owner_is_blocked_while_first_holds() -> None:
    assert suite_mutex.acquire("session-a", "pytest") is True
    assert suite_mutex.acquire("session-b", "pytest") is False
    assert suite_mutex.holder()["owner"] == "session-a"


def test_second_owner_blocked_with_timeout_still_returns_false() -> None:
    assert suite_mutex.acquire("session-a", "pytest") is True
    assert suite_mutex.acquire("session-b", "pytest", timeout=0.3) is False
    assert suite_mutex.holder()["owner"] == "session-a"


def test_reentrant_same_owner_is_noop_success() -> None:
    assert suite_mutex.acquire("session-a", "pytest") is True
    assert suite_mutex.acquire("session-a", "pytest") is True
    assert suite_mutex.holder()["owner"] == "session-a"

    suite_mutex.release("session-a")
    assert suite_mutex.holder() is None


def test_same_owner_other_live_process_is_not_admitted() -> None:
    import subprocess
    import sys

    from coordinator_core.win_portability import no_console_creationflags

    sibling = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        **no_console_creationflags(),
    )
    try:
        assert suite_mutex.acquire("session-a", "pytest", pid=sibling.pid) is True
        assert suite_mutex.acquire("session-a", "pytest") is False
        assert suite_mutex.acquire("session-a", "pytest", timeout=0.3) is False
    finally:
        sibling.kill()
        sibling.wait()


def test_same_owner_holder_that_is_an_ancestor_is_admitted() -> None:
    import psutil

    parent = psutil.Process().parent()
    assert parent is not None
    assert suite_mutex.acquire("session-a", "pytest", pid=parent.pid) is True
    assert suite_mutex.acquire("session-a", "pytest") is True


def test_same_owner_ancestry_unreadable_keeps_owner_only_admission(monkeypatch) -> None:
    import psutil

    def _boom(*_a, **_k):
        raise psutil.Error("ancestry unreadable")

    monkeypatch.setattr(psutil, "Process", _boom)
    assert suite_mutex._holder_is_self_or_ancestor(os.getpid() + 1_000_003) is True


def test_stale_by_dead_pid_is_reclaimed() -> None:
    _write_meta(pid=_dead_pid(), owner="crashed-session", started_at=_iso_ago(60))

    assert suite_mutex.holder() is None
    assert not suite_mutex.lock_path().exists()
    assert suite_mutex.acquire("session-b", "pytest") is True
    assert suite_mutex.holder()["owner"] == "session-b"


def test_live_holder_without_heartbeat_is_never_reclaimed_on_age() -> None:
    assert not hasattr(suite_mutex, "LIVE_HOLDER_TTL_SECS")
    _write_meta(pid=os.getpid(), owner="raw-acquirer", started_at=_iso_ago(7 * 60 * 60))

    current = suite_mutex.holder()
    assert current is not None and current["owner"] == "raw-acquirer"


def test_live_pid_past_stale_ttl_with_fresh_heartbeat_is_kept() -> None:
    _heartbeat_meta(os.getpid(), heartbeat_ago=5, started_ago=suite_mutex.STALE_TTL_SECS + 60)

    current = suite_mutex.holder()
    assert current is not None, "a live holder past STALE_TTL was reclaimed mid-run"
    assert current["owner"] == "hb-session"


def test_live_pid_with_stale_heartbeat_is_reclaimed() -> None:
    """An orphaned child (its wrapper dead) still reads alive but stops heartbeating."""
    _heartbeat_meta(os.getpid(), heartbeat_ago=suite_mutex.HEARTBEAT_STALE_SECS + 60)

    assert suite_mutex.holder() is None
    assert not suite_mutex.lock_path().exists()
    assert suite_mutex.acquire("session-b", "pytest") is True


def test_pid_created_after_the_lock_was_taken_is_reclaimed() -> None:
    import time

    pid = 4_242_424
    _FAKE_STATE[pid] = True
    _FAKE_CREATE[pid] = time.time() - 10
    _write_meta(pid=pid, owner="recycled", started_at=_iso_ago(600))

    assert suite_mutex.holder() is None
    assert suite_mutex.acquire("session-b", "pytest") is True


def test_pid_created_before_the_lock_was_taken_is_kept() -> None:
    import time

    pid = 4_242_425
    _FAKE_STATE[pid] = True
    _FAKE_CREATE[pid] = time.time() - 1200
    _write_meta(pid=pid, owner="original", started_at=_iso_ago(600))

    current = suite_mutex.holder()
    assert current is not None and current["owner"] == "original"


def test_unreadable_create_time_does_not_reclaim_a_live_pid() -> None:
    pid = 4_242_426
    _FAKE_STATE[pid] = True
    _write_meta(pid=pid, owner="unknown-age", started_at=_iso_ago(600))

    assert suite_mutex.holder()["owner"] == "unknown-age"


def test_indeterminate_pid_with_stale_heartbeat_is_reclaimed() -> None:
    pid = 4_242_427
    _FAKE_STATE[pid] = None
    _heartbeat_meta(pid, heartbeat_ago=suite_mutex.HEARTBEAT_STALE_SECS + 60)

    assert suite_mutex.holder() is None


def _fake_kernel32(monkeypatch: pytest.MonkeyPatch, exit_code: int, created_filetime: int):
    import ctypes

    from coordinator_core.ask_spool import record

    class _Kernel32:
        def OpenProcess(self, access, inherit, pid):
            return 77

        def GetExitCodeProcess(self, handle, ref):
            ref._obj.value = exit_code
            return 1

        def GetProcessTimes(self, handle, created, exited, kernel, user):
            created._obj.value = created_filetime
            return 1

        def CloseHandle(self, handle):
            return 1

    monkeypatch.setattr(ctypes, "windll", type("W", (), {"kernel32": _Kernel32()})(), raising=False)
    monkeypatch.setattr(ctypes, "WinDLL", lambda *_a, **_k: _Kernel32(), raising=False)
    monkeypatch.setattr(record, "pid_state", record.win_pid_state)
    monkeypatch.setattr(record, "pid_create_time", record.win_pid_create_time)


def test_windows_exit_code_not_still_active_is_reclaimed_by_default_holder(monkeypatch) -> None:
    _fake_kernel32(monkeypatch, exit_code=1, created_filetime=0)
    _write_meta(pid=41712, owner="exited-holder", started_at=_iso_ago(60))

    assert suite_mutex.holder() is None
    assert not suite_mutex.lock_path().exists()


def test_windows_still_active_with_old_create_time_is_kept(monkeypatch) -> None:
    from coordinator_core.ask_spool import record

    long_ago = (1_700_000_000 * 10_000_000) + record._FILETIME_UNIX_EPOCH
    _fake_kernel32(monkeypatch, exit_code=259, created_filetime=long_ago)
    _write_meta(pid=41712, owner="running-holder", started_at=_iso_ago(60))

    assert suite_mutex.holder()["owner"] == "running-holder"


def test_windows_still_active_with_create_time_after_started_at_is_reclaimed(monkeypatch) -> None:
    import time

    from coordinator_core.ask_spool import record

    just_now = int((time.time() - 5) * 10_000_000) + record._FILETIME_UNIX_EPOCH
    _fake_kernel32(monkeypatch, exit_code=259, created_filetime=just_now)
    _write_meta(pid=41712, owner="recycled-holder", started_at=_iso_ago(600))

    assert suite_mutex.holder() is None


def test_touch_heartbeat_stamps_only_the_owners_lock() -> None:
    assert suite_mutex.acquire("session-a", "pytest") is True
    assert "heartbeat_at" not in suite_mutex.holder()

    assert suite_mutex.touch_heartbeat("session-b") is False
    assert suite_mutex.touch_heartbeat("session-a") is True

    current = suite_mutex.holder()
    assert current["heartbeat_at"].endswith("Z")
    assert current["owner"] == "session-a" and current["cmd"] == "pytest"


def _deny_replace(monkeypatch: pytest.MonkeyPatch, denials: int) -> list:
    real = os.replace
    calls: list = []

    def flaky(src, dst):
        calls.append(src)
        if len(calls) <= denials:
            raise PermissionError(13, "Access is denied")
        real(src, dst)

    monkeypatch.setattr(suite_mutex.os, "replace", flaky)
    monkeypatch.setattr(suite_mutex.time, "sleep", lambda _s: None)
    return calls


def test_touch_heartbeat_survives_a_transient_replace_denial(monkeypatch: pytest.MonkeyPatch) -> None:
    assert suite_mutex.acquire("session-a", "pytest") is True
    calls = _deny_replace(monkeypatch, denials=2)

    assert suite_mutex.touch_heartbeat("session-a") is True

    assert len(calls) == 3
    assert suite_mutex.holder()["heartbeat_at"].endswith("Z")


def test_touch_heartbeat_persistent_replace_denial_returns_false_and_leaves_no_tmp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert suite_mutex.acquire("session-a", "pytest") is True
    calls = _deny_replace(monkeypatch, denials=10_000)

    assert suite_mutex.touch_heartbeat("session-a") is False

    assert len(calls) == suite_mutex._REPLACE_ATTEMPTS
    assert "heartbeat_at" not in suite_mutex.holder()
    assert list(suite_mutex.lock_path().glob(".*.tmp")) == []


def test_replace_denial_other_than_permission_is_not_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    assert suite_mutex.acquire("session-a", "pytest") is True
    calls: list = []

    def boom(src, dst):
        calls.append(src)
        raise OSError(5, "io")

    monkeypatch.setattr(suite_mutex.os, "replace", boom)

    assert suite_mutex.touch_heartbeat("session-a") is False
    assert len(calls) == 1


def test_touch_heartbeat_on_a_freed_lock_does_not_recreate_it() -> None:
    assert suite_mutex.touch_heartbeat("session-a") is False
    assert not suite_mutex.lock_path().exists()


def test_held_refreshes_the_heartbeat_until_release(monkeypatch) -> None:
    import threading

    monkeypatch.setattr(suite_mutex, "HEARTBEAT_INTERVAL_SECS", 0.01)
    beats = threading.Semaphore(0)
    real_touch = suite_mutex.touch_heartbeat

    def counting_touch(owner, *, path=None):
        result = real_touch(owner, path=path)
        beats.release()
        return result

    monkeypatch.setattr(suite_mutex, "touch_heartbeat", counting_touch)
    with suite_mutex.held("session-a", "pytest") as acquired:
        assert acquired is True
        for _ in range(3):
            assert beats.acquire(timeout=5)
        assert "heartbeat_at" in suite_mutex.holder()
    assert suite_mutex.holder() is None
    assert not suite_mutex.lock_path().exists()


_SLEEPER = "import time; time.sleep(60)"
_LAUNCHER = (
    "import subprocess, sys, time\n"
    "c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
    "print(c.pid, flush=True)\n"
    "time.sleep(60)\n"
)


def _reap(*procs) -> None:
    for proc in procs:
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()


def _wait_stale_then_acquire(peer: str, deadline_secs: float = 15.0) -> bool:
    import time

    end = time.monotonic() + deadline_secs
    while time.monotonic() < end:
        if suite_mutex.acquire(peer, "pytest"):
            return True
        time.sleep(0.2)
    return False


def _fast_heartbeat(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(suite_mutex, "HEARTBEAT_INTERVAL_SECS", 0.05)
    monkeypatch.setattr(suite_mutex, "HEARTBEAT_STALE_SECS", 1.0)


def test_held_tracking_a_live_child_keeps_the_lock_fresh(monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess
    import sys
    import time

    _fast_heartbeat(monkeypatch)
    child = subprocess.Popen([sys.executable, "-c", _SLEEPER], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        with suite_mutex.held("wrapper", "pytest", track_pid=child.pid) as acquired:
            assert acquired is True
            time.sleep(1.6)
            assert suite_mutex.acquire("peer", "pytest") is False
            assert suite_mutex.holder()["owner"] == "wrapper"
    finally:
        _reap(child)


def test_peer_acquires_after_the_tracked_child_dies_under_a_live_wrapper(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess
    import sys

    _fast_heartbeat(monkeypatch)
    child = subprocess.Popen([sys.executable, "-c", _SLEEPER], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        with suite_mutex.held("wrapper", "pytest", track_pid=child.pid) as acquired:
            assert acquired is True
            child.kill()
            child.wait()
            assert _wait_stale_then_acquire("peer") is True
            assert suite_mutex.holder()["owner"] == "peer"
        assert suite_mutex.holder()["owner"] == "peer"
    finally:
        _reap(child)


def test_peer_acquires_after_the_real_test_dies_under_a_live_launcher(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess
    import sys

    _fast_heartbeat(monkeypatch)
    launcher = subprocess.Popen([sys.executable, "-c", _LAUNCHER], stdout=subprocess.PIPE, text=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        import psutil

        grandchild = psutil.Process(int(launcher.stdout.readline()))
        with suite_mutex.held("wrapper", "pytest", track_pid=launcher.pid) as acquired:
            assert acquired is True
            doomed = grandchild.children(recursive=True) + [grandchild]
            for victim in doomed:
                victim.kill()
            psutil.wait_procs(doomed, timeout=10)
            assert launcher.poll() is None
            assert _wait_stale_then_acquire("peer") is True
    finally:
        _reap(launcher)


_BUSY_ROOT = (
    "import subprocess, sys, time\n"
    "subprocess.run([sys.executable, '-c', 'pass'])\n"
    "print('spawned', flush=True)\n"
    "while True:\n"
    "    sum(i * i for i in range(20000))\n"
)


def test_busy_root_that_dropped_its_last_child_keeps_the_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess
    import sys
    import time

    _fast_heartbeat(monkeypatch)
    root = subprocess.Popen([sys.executable, "-c", _BUSY_ROOT], stdout=subprocess.PIPE, text=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        assert root.stdout.readline().strip() == "spawned"
        with suite_mutex.held("wrapper", "pytest", track_pid=root.pid) as acquired:
            assert acquired is True
            time.sleep(1.6)
            assert suite_mutex.acquire("peer", "pytest") is False
            assert suite_mutex.holder()["owner"] == "wrapper"
    finally:
        _reap(root)


def test_held_without_track_pid_heartbeats_regardless_of_children(monkeypatch: pytest.MonkeyPatch) -> None:
    import time

    _fast_heartbeat(monkeypatch)
    with suite_mutex.held("wrapper", "pytest") as acquired:
        assert acquired is True
        time.sleep(1.6)
        assert suite_mutex.acquire("peer", "pytest") is False


def test_dead_pid_past_stale_ttl_still_expires_at_the_short_ceiling() -> None:
    _write_meta(
        pid=_dead_pid(),
        owner="crashed-session",
        started_at=_iso_ago(suite_mutex.STALE_TTL_SECS + 60),
    )

    assert suite_mutex.holder() is None
    assert suite_mutex.acquire("session-b", "pytest") is True


def test_live_pid_within_ttl_is_not_reclaimed() -> None:
    _write_meta(pid=os.getpid(), owner="running-session", started_at=_iso_ago(60))

    current = suite_mutex.holder()
    assert current is not None
    assert current["owner"] == "running-session"


def test_release_by_non_owner_is_a_noop() -> None:
    assert suite_mutex.acquire("session-a", "pytest") is True

    suite_mutex.release("session-b")

    current = suite_mutex.holder()
    assert current is not None
    assert current["owner"] == "session-a"


def test_release_on_free_lock_is_a_noop() -> None:
    suite_mutex.release("session-a")
    assert suite_mutex.holder() is None


@pytest.mark.parametrize(
    "body",
    [
        "",
        "{",
        "not json at all",
        "[]",
        '{"pid": "not-an-int"}',
        '{"owner": 17}',
    ],
)
def test_holder_never_raises_on_corrupt_metadata(body: str) -> None:
    path = suite_mutex.lock_path()
    path.mkdir(parents=True, exist_ok=True)
    (path / "meta.json").write_text(body, encoding="utf-8")

    result = suite_mutex.holder()
    assert result is None or isinstance(result, dict)


def test_missing_metadata_inside_grace_window_reports_a_holder() -> None:
    suite_mutex.lock_path().mkdir(parents=True, exist_ok=True)

    current = suite_mutex.holder()
    assert current is not None
    assert current["owner"] == "<unknown>"
    assert current["pid"] == 0


def test_missing_metadata_past_grace_window_is_reclaimed(monkeypatch: pytest.MonkeyPatch) -> None:
    suite_mutex.lock_path().mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(suite_mutex, "_META_GRACE_SECS", -1.0)

    assert suite_mutex.holder() is None
    assert not suite_mutex.lock_path().exists()


def test_explicit_pid_is_recorded_instead_of_getpid() -> None:
    runner_pid = os.getpid()
    assert suite_mutex.acquire("session-a", "pytest", pid=runner_pid) is True
    assert suite_mutex.holder()["pid"] == runner_pid


def test_held_context_manager_releases_on_normal_exit() -> None:
    with suite_mutex.held("session-a", "pytest") as acquired:
        assert acquired is True
        assert suite_mutex.holder()["owner"] == "session-a"
    assert suite_mutex.holder() is None


def test_held_context_manager_releases_on_exception() -> None:
    with pytest.raises(RuntimeError):
        with suite_mutex.held("session-a", "pytest") as acquired:
            assert acquired is True
            raise RuntimeError("suite blew up")
    assert suite_mutex.holder() is None


def test_held_yields_false_and_does_not_release_foreign_lock() -> None:
    assert suite_mutex.acquire("session-a", "pytest") is True

    with suite_mutex.held("session-b", "pytest") as acquired:
        assert acquired is False

    current = suite_mutex.holder()
    assert current is not None
    assert current["owner"] == "session-a"


def test_mutex_owner_reads_the_harness_session_var_first(monkeypatch: pytest.MonkeyPatch) -> None:
    # Claude Code sets CLAUDE_CODE_SESSION_ID; CLAUDE_SESSION_ID is unset in practice.
    monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
    monkeypatch.delenv("MUSE_SESSION_ID", raising=False)
    monkeypatch.delenv("COORDINATOR_SESSION_ID", raising=False)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "harness-sid")
    assert suite_mutex.mutex_owner("suite-mutex") == "harness-sid"
    monkeypatch.setenv("CLAUDE_SESSION_ID", "legacy-sid")
    assert suite_mutex.mutex_owner("suite-mutex") == "harness-sid"
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
    assert suite_mutex.mutex_owner("suite-mutex") == "legacy-sid"


def _queue_names() -> list:
    qdir = suite_mutex._queue_dir(suite_mutex.lock_path())
    return sorted(os.listdir(qdir)) if qdir.is_dir() else []


def test_fifo_queued_waiter_beats_immediate_reacquire_by_releaser() -> None:
    import threading
    import time

    assert suite_mutex.acquire("session-a", "pytest") is True
    result: dict = {}
    waiter = threading.Thread(
        target=lambda: result.update(got=suite_mutex.acquire("session-b", "pytest", timeout=10)),
    )
    waiter.start()
    deadline = time.monotonic() + 5
    while not _queue_names() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert _queue_names(), "waiter never took a ticket"

    suite_mutex.release("session-a")
    assert suite_mutex.acquire("session-a", "pytest") is False
    assert suite_mutex.acquire("session-a", "pytest", timeout=0.2) is False
    waiter.join(timeout=10)

    assert result.get("got") is True
    assert suite_mutex.holder()["owner"] == "session-b"
    assert _queue_names() == []


def test_fifo_dead_ticket_is_skipped_and_pruned() -> None:
    dead = suite_mutex.take_ticket("ghost", pid=_dead_pid())
    assert dead is not None
    assert suite_mutex.acquire("session-b", "pytest", timeout=1) is True
    assert _queue_names() == []


def test_fifo_live_ticket_ahead_blocks_nonblocking_acquire() -> None:
    ticket = suite_mutex.take_ticket("session-w")
    assert ticket is not None
    assert suite_mutex.acquire("session-b", "pytest") is False
    assert suite_mutex.holder() is None
    assert _queue_names() == [ticket]


def test_fifo_timed_out_acquire_drops_its_ticket() -> None:
    assert suite_mutex.acquire("session-a", "pytest") is True
    assert suite_mutex.acquire("session-b", "pytest", timeout=0.2) is False
    assert _queue_names() == []


def test_fifo_tickets_are_served_in_arrival_order() -> None:
    first = suite_mutex.take_ticket("session-1")
    second = suite_mutex.take_ticket("session-2")
    assert first is not None and second is not None and first < second
    assert [name for name, _ in suite_mutex._live_tickets(suite_mutex._queue_dir(suite_mutex.lock_path()))] == [
        first,
        second,
    ]


def test_fifo_reentrant_same_owner_never_queues() -> None:
    assert suite_mutex.acquire("session-a", "pytest") is True
    waiting = suite_mutex.take_ticket("session-w")
    assert suite_mutex.acquire("session-a", "pytest", timeout=0.3) is True
    assert _queue_names() == [waiting]


def test_fifo_adoptable_ticket_is_adopted_ahead_of_later_waiters() -> None:
    held = suite_mutex.take_ticket("session-w", adoptable=True, pid=_dead_pid())
    later = suite_mutex.take_ticket("session-x")
    assert held is not None and later is not None
    assert suite_mutex.acquire("session-w", "pytest", timeout=1) is True
    assert suite_mutex.holder()["owner"] == "session-w"
    assert _queue_names() == [later]


def test_fifo_unadopted_ticket_expires_after_the_grace(monkeypatch: pytest.MonkeyPatch) -> None:
    ticket = suite_mutex.take_ticket("session-w", adoptable=True, pid=_dead_pid())
    assert ticket is not None
    assert suite_mutex.acquire("session-b", "pytest") is False

    monkeypatch.setattr(suite_mutex, "_TICKET_ADOPT_GRACE_SECS", 0.0)
    assert suite_mutex.acquire("session-b", "pytest") is True
    assert _queue_names() == []


def test_fifo_adopt_grace_runs_from_handoff_not_ticket_creation() -> None:
    import time

    ticket = suite_mutex.take_ticket("session-w", adoptable=True, pid=_dead_pid())
    assert ticket is not None
    qdir = suite_mutex._queue_dir(suite_mutex.lock_path())
    meta = suite_mutex._read_ticket(qdir, ticket)
    old = "%020d-%d" % (time.time_ns() - 600 * 10**9, os.getpid())
    suite_mutex._write_ticket(qdir, old, dict(meta, handed_at=time.time()), replace=True)
    suite_mutex.drop_ticket(ticket)
    assert suite_mutex.acquire("session-b", "pytest") is False
    assert suite_mutex.acquire("session-w", "pytest") is True


def _read_kind(ticket: str) -> str:
    qdir = suite_mutex._queue_dir(suite_mutex.lock_path())
    return suite_mutex._read_ticket(qdir, ticket)["kind"]


def test_ticket_kind_reads_back_and_defaults_to_broad() -> None:
    scoped = suite_mutex.take_ticket("s1", extra={"kind": "scoped"})
    plain = suite_mutex.take_ticket("s2")
    bogus = suite_mutex.take_ticket("s3", extra={"kind": "weird"})
    assert _read_kind(scoped) == "scoped"
    assert _read_kind(plain) == "broad"
    assert _read_kind(bogus) == "broad"


def test_ticket_extra_cannot_override_identity_and_survives_adoption() -> None:
    held = suite_mutex.take_ticket(
        "session-w", adoptable=True, pid=_dead_pid(), extra={"kind": "unmeasured", "owner": "evil"},
    )
    qdir = suite_mutex._queue_dir(suite_mutex.lock_path())
    assert suite_mutex._read_ticket(qdir, held)["owner"] == "session-w"
    live = suite_mutex._live_tickets(qdir)
    assert suite_mutex._adopt_ticket(qdir, live, "session-w") == held
    assert _read_kind(held) == "unmeasured"


def test_admitted_since_returns_only_newer_records_oldest_first() -> None:
    import time

    path = suite_mutex.lock_path()
    assert suite_mutex.admitted_since(path, 0) == []
    suite_mutex.record_admission(path, owner="a", pid=1, kind="scoped")
    mid = time.time()
    time.sleep(0.01)
    suite_mutex.record_admission(path, owner="b", pid=2, kind="broad", ticket="t")
    suite_mutex.record_admission(path, owner="c", pid=3, kind="bogus")
    assert [r["owner"] for r in suite_mutex.admitted_since(path, 0)] == ["a", "b", "c"]
    newer = suite_mutex.admitted_since(path, mid)
    assert [r["owner"] for r in newer] == ["b", "c"]
    assert newer[0]["kind"] == "broad" and newer[0]["ticket"] == "t" and newer[0]["pid"] == 2
    assert newer[1]["kind"] == "broad"


def test_admitted_records_older_than_the_wait_are_pruned(monkeypatch: pytest.MonkeyPatch) -> None:
    path = suite_mutex.lock_path()
    suite_mutex.record_admission(path, owner="a", pid=1, kind="scoped")
    adir = suite_mutex._admitted_dir(path)
    assert len(os.listdir(adir)) == 1
    monkeypatch.setattr(suite_mutex, "MUTEX_WAIT_SECS", -1.0)
    assert suite_mutex.admitted_since(path, 0) == []
    assert os.listdir(adir) == []


def test_record_admission_never_raises_on_unwritable_dir(tmp_path: Path) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("x")
    suite_mutex.record_admission(blocker / "sub" / "x.lock", owner="a", pid=1, kind="scoped")
    assert suite_mutex.admitted_since(blocker / "sub" / "x.lock", 0) == []


def test_resource_lock_path_is_hashed_under_the_d_dir_and_legacy_is_unchanged() -> None:
    import hashlib

    path = suite_mutex.lock_path("store-a")
    key = hashlib.sha1(b"store-a").hexdigest()[:16]
    assert path == Path(os.environ["COORDINATOR_SETTINGS_HOME"]) / "test-suite-mutex.d" / (key + ".lock")
    assert suite_mutex.lock_path().name == "test-suite-mutex.lock"
    assert suite_mutex.lock_path("store-a") != suite_mutex.lock_path("store-b")


def test_two_different_resources_acquire_together() -> None:
    assert suite_mutex.acquire_resource("store-a", "session-a", "pytest") is True
    assert suite_mutex.acquire_resource("store-b", "session-b", "pytest") is True
    owners = sorted(h["owner"] for h in suite_mutex.holders())
    assert owners == ["session-a", "session-b"]


def test_the_same_resource_excludes() -> None:
    assert suite_mutex.acquire_resource("store-a", "session-a", "pytest") is True
    assert suite_mutex.acquire_resource("store-a", "session-b", "pytest") is False
    suite_mutex.release("session-a", path=suite_mutex.lock_path("store-a"))
    assert suite_mutex.acquire_resource("store-a", "session-b", "pytest") is True


def test_a_live_legacy_holder_is_listed_and_blocks_every_resource() -> None:
    assert suite_mutex.acquire("legacy-owner", "pytest") is True
    listed = suite_mutex.holders()
    assert [(h["owner"], h["legacy"]) for h in listed] == [("legacy-owner", True)]
    assert suite_mutex.acquire_resource("store-a", "session-a", "pytest") is False
    assert suite_mutex.acquire_resource("store-b", "session-b", "pytest", timeout=0.3) is False
    suite_mutex.release("legacy-owner")
    assert suite_mutex.acquire_resource("store-a", "session-a", "pytest") is True


def test_holders_lists_resource_and_legacy_together_and_skips_dead() -> None:
    assert suite_mutex.acquire_resource("store-a", "session-a", "pytest") is True
    _write_meta(os.getpid(), "legacy-owner", _iso_ago(10))
    dead = suite_mutex.lock_path("store-dead")
    dead.mkdir(parents=True)
    (dead / "meta.json").write_text(
        json.dumps({"pid": _DEAD_PID, "owner": "ghost", "started_at": _iso_ago(10), "cmd": "x"}),
        encoding="utf-8",
    )
    listed = suite_mutex.holders()
    assert sorted(h["owner"] for h in listed) == ["legacy-owner", "session-a"]
    assert not dead.exists()


def test_holders_is_empty_when_nothing_is_held() -> None:
    assert suite_mutex.holders() == []


@pytest.mark.parametrize(
    ("cpus", "ram_gib", "expected"),
    [(32, 128, 5), (32, 48, 3), (4, 128, 1), (None, 128, 1), (96, 32, 2)],
)
def test_slot_count_is_min_of_cpu_and_ram_shares_with_floor_one(monkeypatch, cpus, ram_gib, expected) -> None:
    import psutil

    class _Mem:
        total = int(ram_gib * 2**30)

    monkeypatch.setattr(os, "cpu_count", lambda: cpus)
    monkeypatch.setattr(psutil, "virtual_memory", lambda: _Mem())
    assert suite_mutex.slot_count() == expected


def test_a_ticket_keeps_its_worktree_and_reads_none_without_one() -> None:
    for extra in ({"worktree": "/w"}, {}):
        assert suite_mutex.take_ticket("o", extra=extra)
    live = suite_mutex._live_tickets(suite_mutex._queue_dir(suite_mutex.lock_path()))
    assert [meta["worktree"] for _, meta in live] == ["/w", None]


def test_slot_paths_are_legacy_then_numbered_siblings(monkeypatch) -> None:
    monkeypatch.setattr(suite_mutex, "slot_count", lambda: 3)
    paths = suite_mutex.slot_paths()
    assert paths[0] == suite_mutex.lock_path()
    assert [p.name for p in paths[1:]] == ["test-suite-mutex.slot1.lock", "test-suite-mutex.slot2.lock"]


def test_holders_and_legacy_blocker_see_a_holder_on_a_higher_slot(monkeypatch) -> None:
    monkeypatch.setattr(suite_mutex, "slot_count", lambda: 3)
    slot2 = suite_mutex.slot_paths()[2]
    assert suite_mutex.acquire("slot-owner", "pytest", path=slot2) is True
    listed = suite_mutex.holders()
    assert [(h["owner"], h["legacy"], h["slot"]) for h in listed] == [("slot-owner", True, 2)]
    assert suite_mutex.legacy_blocker()["owner"] == "slot-owner"
    assert suite_mutex.legacy_blocker("slot-owner") is None
    assert suite_mutex.acquire_resource("store-a", "other", "pytest") is False
    assert suite_mutex.acquire_resource("store-a", "slot-owner", "pytest") is True


def test_k_holders_are_admitted_and_the_k_plus_first_queues(monkeypatch) -> None:
    monkeypatch.setattr(suite_mutex, "slot_count", lambda: 3)
    for i in range(3):
        slot = suite_mutex.free_slot()
        assert slot is not None
        assert suite_mutex.acquire(f"owner-{i}", "pytest", path=slot) is True
    assert suite_mutex.free_slot() is None
    freed = suite_mutex.slot_paths()[1]
    suite_mutex.release("owner-1", path=freed)
    assert suite_mutex.free_slot() == freed
