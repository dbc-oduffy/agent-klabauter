"""`hang_restart.exit_server` ends the server and its pool tree but spares a headless workflow worker descendant."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import psutil
import pytest

from coordinator_core.warm import hang_restart

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

_WAIT_SECS = 20.0
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

_WORKER_MODULE = "coordinator_core.ops.workflow_fire.headless"
# argv: <worker cwd> <record path>. Prints "<worker pid> <pool pid>" then sleeps: a server whose op launched
# a headless worker (argv `-m <module> --record <path>`) and which owns a multiprocessing child.
_SERVER = (
    "import multiprocessing, os, subprocess, sys, time\n"
    "cwd, record = sys.argv[1], sys.argv[2]\n"
    f"w = subprocess.Popen([sys.executable, '-P', '-m', {_WORKER_MODULE!r}, '--record', record], cwd=cwd, env=dict(os.environ, PYTHONPATH=cwd), creationflags={_NO_WINDOW})\n"
    "p = multiprocessing.get_context('spawn').Process(target=time.sleep, args=(30,))\n"
    "p.start()\n"
    "print(w.pid, p.pid, flush=True)\n"
    "time.sleep(300)\n"
)

# Release the spared process cooperatively once its server is gone.
_WORKER_BODY = (
    "import sys, time\n"
    "from pathlib import Path\n"
    "release = Path(sys.argv[2]).with_suffix('.release')\n"
    "deadline = time.monotonic() + 30\n"
    "while not release.exists() and time.monotonic() < deadline:\n"
    "    time.sleep(0.05)\n"
)


def _fake_worker_package(root: Path) -> Path:
    """A tmp package at the headless worker's module path whose `__main__` run sleeps."""
    pkg = root / "pkg"
    leaf = pkg.joinpath(*_WORKER_MODULE.split("."))
    parts = _WORKER_MODULE.split(".")
    for depth in range(1, len(parts)):
        init = pkg.joinpath(*parts[:depth]) / "__init__.py"
        init.parent.mkdir(parents=True, exist_ok=True)
        init.write_text("", encoding="utf-8")
    leaf.parent.mkdir(parents=True, exist_ok=True)
    leaf.with_suffix(".py").write_text(_WORKER_BODY, encoding="utf-8")
    return pkg


def _alive_after(pids: list[int]) -> list[int]:
    procs = []
    for pid in pids:
        try:
            procs.append(psutil.Process(pid))
        except psutil.NoSuchProcess:
            pass
    _gone, alive = psutil.wait_procs(procs, timeout=_WAIT_SECS)
    return [p.pid for p in alive]


@pytest.mark.parametrize("pool_calls_restart", [False, True])
@pytest.mark.parametrize(
    "record_case",
    [
        "classifier-error", "verified", "pending", "blocked", "oversized",
        "missing", "malformed", "other-fire", "other-executor", "other-pid", "other-command",
        "stale-birth", "reused-during-record-read", "reused-after-classification",
    ],
)
def test_exit_server_reaps_verified_pool_during_headless_lookup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, pool_calls_restart: bool, record_case: str
) -> None:
    import multiprocessing
    from multiprocessing import spawn

    from coordinator_core.warm import pair_stop, pool_hold

    killed: list[int] = []
    exited: list[tuple[int, list[int]]] = []
    owner_verdicts: dict[int, bool] = {}

    @dataclass
    class Process:
        pid: int
        parent_pid: int
        args: list[str]
        readable_parent: bool = True
        live: bool = True

        def children(self, recursive=False):
            assert recursive
            return children

        def name(self):
            return "python"

        def cmdline(self):
            return self.args

        def ppid(self):
            if not self.readable_parent:
                raise psutil.AccessDenied(self.pid)
            return self.parent_pid

        def create_time(self):
            return float(self.pid)

        def is_running(self):
            return self.live

        def kill(self):
            killed.append(self.pid)

    server = Process(100, 0, [])
    worker_argv = spawn.get_command_line(parent_pid=server.pid, pipe_handle=9)
    worker = Process(101, server.pid, worker_argv)
    record = (
        tmp_path / f"spawn_main(parent_pid={server.pid})"
        / "coordinator-sessions" / "workflow-fires" / ("a" * 32 + ".json")
    )
    driver = Process(102, worker.pid, [sys.executable, "-P", "-m", _WORKER_MODULE, "--record", str(record)])
    driver_child = Process(103, driver.pid, worker_argv)
    unreadable = Process(104, server.pid, [
        sys.executable, "-c", "from multiprocessing.resource_tracker import main; main(9)",
    ], readable_parent=False)
    reused = Process(105, server.pid, worker_argv, live=False)
    caller = Process(106, server.pid, [sys.executable, "session.py"])
    worker_child = Process(107, worker.pid, worker_argv)
    bound_worker = Process(108, server.pid, worker_argv, readable_parent=False)
    children = [driver, worker, driver_child, unreadable, reused, caller, worker_child, bound_worker]
    classify = pair_stop.is_pair_role_child
    record.parent.mkdir(parents=True)
    receipt = {"fire_id": record.stem, "executor": "headless", "state": "pending"}
    if record_case != "pending":
        receipt.update(state="running", pid=driver.pid, pid_birth=driver.create_time(), command=driver.cmdline())
    mismatches = {
        "other-fire": ("fire_id", "b" * 32),
        "other-executor": ("executor", "session"),
        "other-pid": ("pid", worker.pid),
        "other-command": ("command", [sys.executable, "different.py"]),
    }
    if record_case in mismatches:
        key, value = mismatches[record_case]
        receipt[key] = value
    if record_case == "stale-birth":
        receipt["pid_birth"] -= 1
    if record_case == "oversized":
        receipt["output"] = "x" * hang_restart._OWNER_RECORD_MAX_BYTES
    if record_case != "missing":
        record.write_text("{" if record_case == "malformed" else json.dumps(receipt), encoding="utf-8")

    entered, release, resumed = threading.Event(), threading.Event(), threading.Event()
    original_open = Path.open

    def open_record(path, *args, **kwargs):
        if path == record and record_case == "reused-during-record-read":
            driver.live = False
        if path == record and record_case == "blocked":
            entered.set()
            try:
                assert release.wait(_WAIT_SECS)
            finally:
                resumed.set()
            raise PermissionError(path)
        return original_open(path, *args, **kwargs)

    def classify_with_error(child, parent_pid):
        if child is driver and record_case == "classifier-error":
            raise RuntimeError("classifier failed for driver")
        pair_role = classify(child, parent_pid)
        if child is worker_child and record_case == "reused-after-classification":
            assert pair_role
            child.live = False
        return pair_role

    verify = hang_restart._verify_headless_records

    def capture_verdicts(candidates):
        owner_verdicts.update(verify(candidates))
        return owner_verdicts

    monkeypatch.setattr(psutil, "Process", lambda pid: server)
    monkeypatch.setattr(pair_stop, "is_pair_role_child", classify_with_error)
    monkeypatch.setattr(hang_restart, "_verify_headless_records", capture_verdicts)
    monkeypatch.setattr(hang_restart.os, "getpid", lambda: worker.pid if pool_calls_restart else caller.pid)
    monkeypatch.setattr(hang_restart.os, "_exit", lambda status: exited.append((status, killed[:])))
    monkeypatch.setattr(hang_restart.os, "kill", lambda pid, sig: killed.append(pid))
    monkeypatch.setattr(Path, "open", open_record)
    monkeypatch.setattr(pool_hold, "pool_hold_secs", 1.0 if pool_calls_restart else None)
    monkeypatch.setattr(multiprocessing, "parent_process", lambda: SimpleNamespace(pid=server.pid))

    try:
        hang_restart.exit_server(server.pid)
        if record_case == "blocked":
            assert entered.wait(_WAIT_SECS) and not resumed.is_set()
    finally:
        release.set()
        if entered.is_set():
            assert resumed.wait(_WAIT_SECS)

    if record_case in {"pending", "blocked", "oversized"}:
        assert owner_verdicts == {}
    else:
        invalid = record_case in {"missing", "malformed", "stale-birth", "reused-during-record-read", *mismatches}
        assert owner_verdicts == {driver.pid: not invalid}

    expected = [server.pid, bound_worker.pid]
    if record_case != "reused-after-classification":
        expected.append(worker_child.pid)
    if not pool_calls_restart:
        expected.append(worker.pid)
    assert sorted(killed) == sorted(expected)
    if pool_calls_restart:
        assert exited == [(0, killed)]
    else:
        assert exited == []


def test_verified_pool_caller_exits_after_snapshot_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    import multiprocessing

    from coordinator_core.warm import pool_hold

    actions = []
    server_pid = 100

    def denied(*, recursive):
        raise psutil.AccessDenied(server_pid)

    root = SimpleNamespace(children=denied, is_running=lambda: True, kill=lambda: actions.append("server"))
    monkeypatch.setattr(psutil, "Process", lambda pid: root)
    monkeypatch.setattr(pool_hold, "pool_hold_secs", 1.0)
    monkeypatch.setattr(multiprocessing, "parent_process", lambda: SimpleNamespace(pid=server_pid))
    monkeypatch.setattr(hang_restart.os, "_exit", lambda status: actions.append(("exit", status)))

    hang_restart.exit_server(server_pid)

    assert actions == ["server", ("exit", 0)]


def test_pair_stop_orphan_scan_reads_parent_pid_only_from_spawn_code() -> None:
    from coordinator_core.warm import pair_stop

    def process(pid, args):
        return SimpleNamespace(info={"pid": pid, "name": "python"}, cmdline=lambda: args)

    worker = process(101, [
        sys.executable, "-X", "utf8", "-c",
        "from multiprocessing.spawn import spawn_main; spawn_main(parent_pid=100, pipe_handle=9)",
        "--multiprocessing-fork",
    ])
    driver = process(102, [
        sys.executable, "-P", "-m", _WORKER_MODULE, "--record", "spawn_main(parent_pid=100)/fire.json",
    ])
    psutil_double = SimpleNamespace(process_iter=lambda _: [worker, driver])

    assert [child.pid for child in pair_stop._pool_children({100}, psutil_module=psutil_double)] == [101]


def test_exit_server_ends_the_server_and_pool_child_but_spares_the_headless_worker(tmp_path: Path) -> None:
    pkg = _fake_worker_package(tmp_path)
    record = tmp_path / "coordinator-sessions" / "workflow-fires" / ("a" * 32 + ".json")
    record.parent.mkdir(parents=True)
    server = subprocess.Popen(
        [sys.executable, "-c", _SERVER, str(pkg), str(record)],
        stdout=subprocess.PIPE,
        text=True,
        creationflags=_NO_WINDOW,
    )
    worker_pid = pool_pid = -1
    try:
        assert server.stdout is not None
        worker_pid, pool_pid = (int(t) for t in server.stdout.readline().split())
        worker = psutil.Process(worker_pid)
        assert "--record" in worker.cmdline() and _WORKER_MODULE in worker.cmdline()
        assert worker.ppid() == server.pid and psutil.Process(pool_pid).ppid() == server.pid
        record.write_text(json.dumps({
            "fire_id": record.stem,
            "executor": "headless",
            "state": "running",
            "pid": worker.pid,
            "pid_birth": worker.create_time(),
            "command": worker.cmdline(),
        }), encoding="utf-8")

        hang_restart.exit_server(server.pid)

        assert _alive_after([server.pid, pool_pid]) == [], "the server and its pool child must end"
        assert psutil.pid_exists(worker_pid) and psutil.Process(worker_pid).status() != psutil.STATUS_ZOMBIE, (
            "a headless workflow worker is not the server's pool: a restart must spare it"
        )
    finally:
        record.with_suffix('.release').touch()
        if pool_pid > 0:
            try:
                psutil.Process(pool_pid).kill()
            except psutil.NoSuchProcess:
                pass
        server.kill()
        server.wait(timeout=_WAIT_SECS)
