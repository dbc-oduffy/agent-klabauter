"""`hang_restart.exit_server` ends the server and its pool tree, never raises, and never kills its caller early."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import psutil
import pytest

from coordinator_core.warm import election, hang_restart, pair_stop

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

_REPO_ROOT = Path(__file__).resolve().parents[3]
_WAIT_SECS = 20.0
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

_START_POOL_CHILD = (
    "p = multiprocessing.get_context('spawn').Process(target=time.sleep, args=(30,))\n"
    "p.start()\n"
)

# argv: none. Prints "<child pid>" then sleeps: a server with one pool-shaped child.
_PARENT_ONE_CHILD = (
    "import multiprocessing, time\n"
    + _START_POOL_CHILD +
    "print(p.pid, flush=True)\n"
    "time.sleep(300)\n"
)

# Prints "<sleeper pid> <worker pid>"; the worker (a descendant of this server) calls exit_server on the server.
_PARENT_WITH_WORKER = (
    "import multiprocessing, os, sys, time\n"
    + _START_POOL_CHILD +
    f"sys.path.insert(0, {str(_REPO_ROOT)!r})\n"
    "worker_src = ('import time\\n'\n"
    "              'from coordinator_core.warm import hang_restart, pool_hold\\n'\n"
    "              'pool_hold.set_ceiling(1.0)\\n'\n"
    "              'time.sleep(0.5)\\n'\n"
    "              f'hang_restart.exit_server({os.getpid()})\\n'\n"
    "              'from pathlib import Path\\n'\n"
    "              f'Path({sys.argv[1]!r}).touch()\\n')\n"
    "w = multiprocessing.get_context('spawn').Process(target=exec, args=(worker_src,))\n"
    "w.start()\n"
    "assert w.pid is not None\n"
    "print(p.pid, w.pid, flush=True)\n"
    "time.sleep(300)\n"
)


_RELEASE_CHILD = (
    "import sys, time\n"
    "from pathlib import Path\n"
    "release = Path(sys.argv[1])\n"
    "deadline = time.monotonic() + 30\n"
    "while not release.exists() and time.monotonic() < deadline:\n"
    "    time.sleep(0.05)\n"
)

# Prints "<pool pid> <session pid>".
_PARENT_POOL_AND_SESSION = (
    "import multiprocessing, subprocess, sys, time\n"
    f"p = multiprocessing.get_context('spawn').Process(target=exec, args=({_RELEASE_CHILD!r},))\n"
    "p.start()\n"
    f"s = subprocess.Popen([sys.executable, '-c', {_RELEASE_CHILD!r}, sys.argv[1]], creationflags={_NO_WINDOW})\n"
    "print(p.pid, s.pid, flush=True)\n"
    "time.sleep(300)\n"
)


def _spawn(src: str, *args: str) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-c", src, *args], stdout=subprocess.PIPE, text=True, creationflags=_NO_WINDOW
    )


def _read_pids(parent: subprocess.Popen) -> list[int]:
    assert parent.stdout is not None
    return [int(token) for token in parent.stdout.readline().split()]


def _procs(pids: list[int]) -> list[psutil.Process]:
    out = []
    for pid in pids:
        try:
            out.append(psutil.Process(pid))
        except psutil.NoSuchProcess:
            pass
    return out


def _assert_all_dead(pids: list[int]) -> None:
    _gone, alive = psutil.wait_procs(_procs(pids), timeout=_WAIT_SECS)
    for proc in alive:
        proc.kill()
    assert alive == [], f"survivors of the killed tree: {[p.pid for p in alive]}"


def test_exit_server_kills_the_server_and_its_pool_child() -> None:
    parent = _spawn(_PARENT_ONE_CHILD)
    try:
        (child_pid,) = _read_pids(parent)
        assert psutil.pid_exists(child_pid) and parent.poll() is None
        hang_restart.exit_server(parent.pid)
        _assert_all_dead([parent.pid, child_pid])
    finally:
        parent.kill()
        parent.wait(timeout=_WAIT_SECS)


def test_a_worker_exiting_its_server_signals_the_tree_before_it_dies(tmp_path: Path) -> None:
    returned = tmp_path / "worker-returned"
    parent = _spawn(_PARENT_WITH_WORKER, str(returned))
    try:
        sleeper_pid, worker_pid = _read_pids(parent)
        _assert_all_dead([parent.pid, sleeper_pid, worker_pid])
        assert not returned.exists()
    finally:
        parent.kill()
        parent.wait(timeout=_WAIT_SECS)


@pytest.mark.parametrize("retire", [False, True])
def test_server_cleanup_ends_the_pool_child_and_spares_a_session_child(retire: bool, tmp_path: Path) -> None:
    release = tmp_path / "release"
    parent = _spawn(_PARENT_POOL_AND_SESSION, str(release))
    children = []
    try:
        pool_pid, session_pid = _read_pids(parent)
        children = psutil.Process(parent.pid).children()
        session = next(child for child in children if child.pid == session_pid)
        if retire:
            birth = psutil.Process(parent.pid).create_time()
            assert election.retire_predecessor(parent.pid, int(birth), grace_secs=0) == election.RETIRE_TERMINATED
        else:
            hang_restart.exit_server(parent.pid)
        _assert_all_dead([parent.pid, pool_pid])
        assert session.is_running() and session.status() != psutil.STATUS_ZOMBIE
    finally:
        release.touch()
        parent.kill()
        parent.wait(timeout=_WAIT_SECS)
        psutil.wait_procs(children, timeout=_WAIT_SECS)


def test_an_unreadable_child_is_spared_not_a_whole_tree_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Unreadable:
        pid = 10**7 + 1
        killed = False

        def is_running(self):
            return True

        def ppid(self):
            raise psutil.AccessDenied(self.pid)

        def kill(self):
            _Unreadable.killed = True

    class _Server:
        def children(self, recursive=True):
            return [_Unreadable()]

    monkeypatch.setattr(psutil, "Process", lambda _pid: _Server())
    monkeypatch.setattr(hang_restart.os, "kill", lambda pid, sig: None)
    hang_restart.exit_server(10**7)
    assert _Unreadable.killed is False


def test_exit_server_on_a_pid_that_is_gone_does_not_raise() -> None:
    parent = _spawn("pass")
    parent.wait(timeout=_WAIT_SECS)
    hang_restart.exit_server(parent.pid)


def test_a_failed_tree_snapshot_still_signals_the_verified_server(monkeypatch: pytest.MonkeyPatch) -> None:
    def denied(*, recursive):
        raise psutil.AccessDenied(42)

    killed = []
    server = SimpleNamespace(children=denied, is_running=lambda: True, kill=lambda: killed.append(42))
    monkeypatch.setattr(psutil, "Process", lambda pid: server)
    hang_restart.exit_server(42)
    assert killed == [42]


def test_restart_spares_an_unverified_root_pid(monkeypatch: pytest.MonkeyPatch) -> None:
    def denied(pid):
        raise psutil.AccessDenied(pid)

    monkeypatch.setattr(psutil, "Process", denied)
    monkeypatch.setattr(hang_restart.os, "kill", lambda *args: pytest.fail(f"bare PID signal: {args}"))
    hang_restart.exit_server(42)


_SPAWN = "from multiprocessing.spawn import spawn_main; spawn_main(parent_pid=42, pipe_handle=9)"
_TRACKER = "from multiprocessing.resource_tracker import main; main(9)"


@pytest.mark.parametrize(("argv", "parent", "expected"), [
    (["spawn_main/python.exe", "session.py", "parent_pid=42"], 42, False),
    (["python", "session.py", _SPAWN, "--multiprocessing-fork"], 42, False),
    (["python", "session.py", "coordinator_core/warm/server.py"], 42, False),
    (["python", "-c", "print('resource_tracker')"], 42, False),
    (["python", "--version", "-c", _SPAWN, "--multiprocessing-fork"], 42, False),
    (["python", "-X", "utf8", "-c", _SPAWN, "--multiprocessing-fork"], 42, True),
    (["python", "-c", _SPAWN, "--multiprocessing-fork"], 43, False),
    (["python", "-c", _SPAWN, "--multiprocessing-fork"], None, True),
    (["python", "-c", _TRACKER], 42, True),
    (["python", "-c", _TRACKER], None, False),
    (["python", "coordinator_core/warm/server.py"], 42, True),
    (["python", "coordinator_core/warm/server.py"], 43, False),
])
def test_pair_role_requires_executed_entry_and_parent_evidence(argv, parent, expected) -> None:
    def ppid():
        if parent is None:
            raise psutil.AccessDenied(43)
        return parent

    child = SimpleNamespace(pid=43, name=lambda: "python", cmdline=lambda: argv, ppid=ppid)
    assert pair_stop.is_pair_role_child(child, 42) is expected


def test_gone_child_cannot_use_unreadable_parent_fallback() -> None:
    def gone():
        raise psutil.NoSuchProcess(43)

    child = SimpleNamespace(pid=43, name=lambda: "python", ppid=gone,
                            cmdline=lambda: ["python", "-c", _SPAWN, "--multiprocessing-fork"])
    assert not pair_stop.is_pair_role_child(child, 42)


@pytest.mark.parametrize("retire", [False, True])
@pytest.mark.parametrize("reused_pid", [42, 43])
def test_cleanup_rechecks_birth_after_classifying_the_tree(monkeypatch, retire, reused_pid) -> None:
    births = {42: 100.0, 43: 101.0}
    signalled = []

    def process(pid, argv, children):
        birth = births[pid]

        def cmdline():
            births[reused_pid] += 1
            return argv

        return SimpleNamespace(
            pid=pid, create_time=lambda: birth, is_running=lambda: births[pid] == birth,
            ppid=lambda: 42, name=lambda: "python", cmdline=cmdline,
            children=lambda *, recursive: children,
            terminate=lambda: signalled.append(pid), kill=lambda: signalled.append(pid),
        )

    child = process(43, ["python", "-c", _SPAWN, "--multiprocessing-fork"], [])
    root = process(42, [], [child])
    monkeypatch.setattr(psutil, "Process", {42: root, 43: child}.__getitem__)
    monkeypatch.setattr(psutil, "wait_procs", lambda *args, **kwargs: ([], []))
    if retire:
        election.retire_predecessor(42, 100, grace_secs=0)
    else:
        hang_restart.exit_server(42)

    assert set(signalled) == ({42} if reused_pid == 43 else set())


@pytest.mark.parametrize("retire", [False, True])
def test_cleanup_follows_only_verified_pool_lineage(monkeypatch, retire) -> None:
    signalled = []

    def process(pid, parent, argv):
        return SimpleNamespace(
            pid=pid, create_time=lambda: float(pid), is_running=lambda: True,
            ppid=lambda: parent, name=lambda: "python", cmdline=lambda: argv,
            terminate=lambda: signalled.append(pid), kill=lambda: signalled.append(pid),
        )

    root = process(42, 1, [])
    worker = process(43, 42, ["python", "-c", _SPAWN, "--multiprocessing-fork"])
    tracker = process(44, 43, ["python", "-c", _TRACKER])
    session = process(45, 43, ["python", "session.py", _SPAWN, "--multiprocessing-fork"])
    session_tracker = process(46, 45, ["python", "-c", _TRACKER])
    root.children = lambda *, recursive: [worker, tracker, session, session_tracker]
    monkeypatch.setattr(psutil, "Process", {42: root}.__getitem__)
    monkeypatch.setattr(psutil, "wait_procs", lambda *args, **kwargs: ([], []))

    if retire:
        assert election.retire_predecessor(42, 42, grace_secs=0) == election.RETIRE_TERMINATED
    else:
        hang_restart.exit_server(42)

    assert signalled == [tracker.pid, worker.pid, root.pid]
