"""proc_read: bounded in-process reads and the detached spawn, against a never-exiting fake lsof."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time

import pytest

from coordinator_core import proc_read

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="posix process groups")


@pytest.fixture
def fake_lsof(tmp_path, monkeypatch):
    """A PATH `lsof` whose grandchild holds stdout forever, like a child stuck in kernel wait."""
    pidfile = tmp_path / "lsof.pids"
    script = tmp_path / "lsof"
    script.write_text(
        "#!/bin/sh\n"
        f'echo $$ >> "{pidfile}"\n'
        "sleep 600 &\n"
        "exec sleep 600\n"
    )
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    yield script
    if pidfile.exists():
        for line in pidfile.read_text().split():
            try:
                os.killpg(int(line), signal.SIGKILL)
            except (OSError, ValueError):
                pass


def test_stuck_lsof_subprocess_run_blocks_past_timeout(fake_lsof, monkeypatch):
    # CPython's POSIX run() kills then wait()s; a userland fake cannot ignore SIGKILL, so the
    # U-state child is modelled by a wait() that never sees the child exit.
    never_exits = threading.Event()
    monkeypatch.setattr(subprocess.Popen, "wait", lambda self, timeout=None: never_exits.wait())
    done = threading.Event()

    def call():
        try:
            subprocess.run(["lsof"], capture_output=True, timeout=1, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except subprocess.TimeoutExpired:
            pass
        done.set()

    threading.Thread(target=call, daemon=True).start()
    try:
        assert not done.wait(3), "subprocess.run returned despite a child that never exits"
    finally:
        never_exits.set()


@pytest.mark.deliberate_wall_clock(reason="the child hangs; the budget must end the wait")
def test_spawn_abandoned_returns_none_within_budget(fake_lsof):
    started = time.monotonic()
    assert proc_read.spawn_abandoned(["lsof"], 1) is None
    assert time.monotonic() - started < 2


def test_spawn_abandoned_returns_stdout_on_success():
    assert proc_read.spawn_abandoned(["echo", "hi"], 5) == "hi\n"


def test_spawn_abandoned_missing_binary_returns_none():
    assert proc_read.spawn_abandoned(["definitely-not-a-binary-xyz"], 1) is None


def test_open_files_reads_own_process(tmp_path):
    held = tmp_path / "held.txt"
    with held.open("w"):
        result = proc_read.open_files([os.getpid()])
    entry = result[os.getpid()]
    assert os.path.realpath(entry["cwd"]) == os.path.realpath(os.getcwd())
    assert os.path.realpath(held) in {os.path.realpath(n) for n in entry["names"]}


def test_open_files_skips_vanished_pid():
    assert proc_read.open_files([2**22 + 12345]) == {}


def test_cwds_includes_self():
    assert os.getpid() in proc_read.cwds()


def test_holders_finds_other_process_and_excludes_self(tmp_path):
    held = tmp_path / "held.txt"
    held.write_text("x")
    child = subprocess.Popen(
        [sys.executable, "-c", f"import time; f=open({str(held)!r}); print('ready', flush=True); time.sleep(30)"],
        stdout=subprocess.PIPE,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        assert child.stdout.readline().strip() == b"ready"
        with held.open():
            pids = proc_read.holders(str(held), 20)
        assert child.pid in pids
        assert os.getpid() not in pids
    finally:
        child.kill()
        child.wait()


@pytest.mark.deliberate_wall_clock(reason="a read stands still; the deadline must end it")
def test_holders_stops_at_deadline():
    started = time.monotonic()
    proc_read.holders("/nonexistent/path", 0.0)
    assert time.monotonic() - started < 2


def _drain_flight():
    thread = proc_read._last_thread
    if thread is not None:
        thread.join(2)


@pytest.mark.deliberate_wall_clock(reason="the read is blocked; the deadline must end it")
@pytest.mark.parametrize("which", ["open_files", "cwds", "holders"])
def test_blocked_readers_raise_within_deadline(which):
    block = threading.Event()
    calls = {
        "open_files": lambda: proc_read.open_files([1], deadline_s=0.3, reader=lambda p: block.wait() or {}),
        "cwds": lambda: proc_read.cwds(deadline_s=0.3, reader=lambda: block.wait() or {}),
        "holders": lambda: proc_read.holders("/x", deadline_s=0.3, reader=lambda p, s: block.wait() or []),
    }
    try:
        started = time.monotonic()
        with pytest.raises(proc_read.ProcReadUnavailable, match="timed out"):
            calls[which]()
        assert time.monotonic() - started < 2
    finally:
        block.set()
        _drain_flight()


@pytest.mark.deliberate_wall_clock(reason="the first read is stuck; the second call must not wait for it")
def test_second_call_while_prior_read_stuck_raises_at_once_without_new_thread():
    block = threading.Event()
    try:
        with pytest.raises(proc_read.ProcReadUnavailable, match="timed out"):
            proc_read.cwds(deadline_s=0.2, reader=lambda: block.wait() or {})
        threads_before = threading.active_count()
        started = time.monotonic()
        with pytest.raises(proc_read.ProcReadUnavailable, match="prior read still stuck"):
            proc_read.cwds(deadline_s=5, reader=lambda: {})
        assert time.monotonic() - started < 0.05
        assert threading.active_count() == threads_before
    finally:
        block.set()
        _drain_flight()
    assert proc_read.cwds(reader=lambda: {1: "/"}) == {1: "/"}


def test_walks_skip_other_users_processes(monkeypatch):
    class _Uids:
        def __init__(self, real):
            self.real = real

    class _Proc:
        def __init__(self, pid, real):
            self.pid = pid
            self.info = {"uids": _Uids(real)}

        def cwd(self):
            return f"/cwd{self.pid}"

        def open_files(self):
            return []

    mine = os.getuid()
    procs = [_Proc(101, mine), _Proc(102, mine + 1)]
    monkeypatch.setattr(proc_read.psutil, "process_iter", lambda attrs=None: iter(procs))
    assert proc_read.cwds() == {101: "/cwd101"}


def test_reader_error_becomes_unavailable():
    def boom(pids):
        raise RuntimeError("kaput")

    with pytest.raises(proc_read.ProcReadUnavailable, match="kaput"):
        proc_read.open_files([1], reader=boom)


def test_missing_psutil_raises_unavailable(monkeypatch):
    monkeypatch.setattr(proc_read, "psutil", None)
    with pytest.raises(proc_read.ProcReadUnavailable):
        proc_read.open_files([1])
    with pytest.raises(proc_read.ProcReadUnavailable):
        proc_read.cwds()
    with pytest.raises(proc_read.ProcReadUnavailable):
        proc_read.holders("/x")
