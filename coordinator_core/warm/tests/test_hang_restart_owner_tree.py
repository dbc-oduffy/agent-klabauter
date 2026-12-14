"""Exercise watchdog cleanup against separate pool and durable driver branches."""

import json
import os
import subprocess
import sys
from pathlib import Path

import psutil
import pytest

from coordinator_core.warm import hang_restart


@pytest.mark.parametrize("record_state", ["verified", "missing", "stale_pid", "stale_birth"])
def test_exit_server_reaps_pool_tree_and_preserves_durable_driver(monkeypatch, tmp_path, record_state):
    source = Path(hang_restart.__file__).resolve()
    expected = Path(__file__).absolute().parents[1] / "hang_restart.py"
    assert source == expected.resolve(), f"watchdog source: {source}, expected: {expected}"
    print(f"watchdog source: {source}")

    processes = {}
    reaped = []

    class Process:
        def __init__(self, pid, parent_pid, birth, argv):
            self.pid = pid
            self.parent_pid = parent_pid
            self.birth = birth
            self.argv = argv
            processes[pid] = self

        @property
        def identity(self):
            return self.pid, self.birth

        def children(self, recursive=False):
            direct = [proc for proc in processes.values() if proc.ppid() == self.pid and proc.is_running()]
            if not recursive:
                return direct
            return direct + [child for proc in direct for child in proc.children(recursive=True)]

        def ppid(self):
            return self.parent_pid

        def parent(self):
            return processes.get(self.parent_pid)

        def create_time(self):
            return self.birth

        def name(self):
            return Path(self.argv[0]).name

        def cmdline(self):
            return self.argv[:]

        def is_running(self):
            return self.identity not in reaped

        def kill(self):
            reaped.append(self.identity)

    server = Process(41000, 0, 100.0, [sys.executable, "coordinator_core/warm/server.py"])
    worker = Process(41001, server.pid, 101.0, [
        sys.executable, "-c", f"from multiprocessing.spawn import spawn_main; spawn_main(parent_pid={server.pid})",
        "--multiprocessing-fork",
    ])
    worker_child = Process(41002, worker.pid, 102.0, [
        sys.executable, "-c", "from multiprocessing.resource_tracker import main; main(42)",
    ])
    fire_id = "a" * 32
    record = tmp_path / "coordinator-sessions" / "workflow-fires" / f"{fire_id}.json"
    driver = Process(41003, worker.pid, 103.0, [
        sys.executable, "-P", "-m", "coordinator_core.ops.workflow_fire.headless", "--record", str(record),
    ])
    driver_child = Process(41004, driver.pid, 104.0, worker_child.cmdline())
    session = Process(41005, worker.pid, 105.0, [sys.executable, "session.py"])
    if record_state != "missing":
        record.parent.mkdir(parents=True)
        record.write_text(json.dumps({
            "fire_id": fire_id,
            "executor": "headless",
            "state": "running",
            "pid": driver.pid - (record_state == "stale_pid"),
            "pid_birth": driver.create_time() - (record_state == "stale_birth"),
            "command": driver.cmdline(),
        }), encoding="utf-8")

    class RestartExit(BaseException):
        pass

    def exit_double(status):
        assert status == 0
        server.kill()
        raise RestartExit

    def forbid_real_operation(*args, **kwargs):
        pytest.fail(f"unexpected process spawn or OS signal: {args!r}, {kwargs!r}")

    with monkeypatch.context() as patch:
        patch.setattr(psutil, "Process", lambda pid=server.pid: processes[pid])
        patch.setattr(os, "getpid", lambda: server.pid)
        patch.setattr(os, "kill", forbid_real_operation)
        patch.setattr(os, "_exit", exit_double)
        patch.setattr(os, "system", forbid_real_operation)
        patch.setattr(subprocess, "Popen", forbid_real_operation)
        if hasattr(os, "killpg"):
            patch.setattr(os, "killpg", forbid_real_operation)
        with pytest.raises(RestartExit):
            hang_restart.exit_server(server.pid)

    expected_reaps = {server.identity, worker.identity, worker_child.identity}
    assert expected_reaps <= set(reaped), f"reaped: {reaped}"
    durable_kills = [proc.identity for proc in (driver, driver_child) if not proc.is_running()]
    assert durable_kills == [], f"unclassified driver identities killed: {durable_kills}; reaped: {reaped}"
    assert session.is_running(), f"unclassified process killed: {reaped}"
    assert sorted(reaped) == sorted(expected_reaps), f"unexpected or duplicate reaps: {reaped}"
