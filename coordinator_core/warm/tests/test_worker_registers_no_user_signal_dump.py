"""An armed pool worker registers no C-level user-signal dumper and survives repeated stack pulls."""

from __future__ import annotations

import concurrent.futures
import multiprocessing
import os
import select
import signal
import sys
import threading
import time
import weakref
from pathlib import Path

import pytest

from coordinator_core.warm import server

pytestmark = [
    pytest.mark.cadence,
    pytest.mark.spawns_process,
    pytest.mark.skipif(sys.platform == "win32", reason="POSIX user-signal transport"),
]

PULLS = 50


@pytest.fixture(autouse=True)
def _isolated_pool_registry(monkeypatch) -> None:
    monkeypatch.setattr(server, "_STACK_POOLS", weakref.WeakSet())


def _unregister_user_signal_dumper() -> bool:
    """Module-level so the spawned worker can unpickle it."""
    import faulthandler

    return faulthandler.unregister(signal.SIGUSR1)


def _park_in_kqueue(pid_file: str, stop_file: str) -> str:
    """Park a worker thread inside `select.kqueue().control` until `stop_file` appears."""
    Path(pid_file).write_text(str(os.getpid()))

    def _park() -> None:
        kq = select.kqueue()
        while not os.path.exists(stop_file):
            kq.control(None, 1, 2.0)

    thread = threading.Thread(target=_park, daemon=True)
    thread.start()
    thread.join()
    return "op-done"


def _pool(tmp_path: Path, stall_dir: Path) -> concurrent.futures.ProcessPoolExecutor:
    return concurrent.futures.ProcessPoolExecutor(
        max_workers=1,
        mp_context=multiprocessing.get_context(),
        initializer=server._worker_process_init,
        initargs=(str(tmp_path / "stderr"), str(stall_dir)),
    )


def test_an_armed_worker_has_no_c_user_signal_dumper_registered(tmp_path: Path) -> None:
    pool = _pool(tmp_path, tmp_path / "stall-dumps")
    try:
        assert pool.submit(_unregister_user_signal_dumper).result(timeout=60) is False
    finally:
        pool.shutdown(wait=True, cancel_futures=True)


@pytest.mark.skipif(not hasattr(select, "kqueue"), reason="no kqueue on this platform")
def test_stack_pulls_leave_a_worker_parked_in_kqueue_control_alive(tmp_path: Path) -> None:
    stall_dir = tmp_path / "stall-dumps"
    pid_file, stop_file = tmp_path / "pid", tmp_path / "stop"
    pool = _pool(tmp_path, stall_dir)
    pulls: list[str] = []
    try:
        future = pool.submit(_park_in_kqueue, str(pid_file), str(stop_file))
        deadline = time.monotonic() + 30
        while not (pid_file.exists() and pid_file.read_text().strip()):
            assert time.monotonic() < deadline, "worker never reported its pid"
            time.sleep(0.05)
        worker_pid = int(pid_file.read_text())
        server._register_stack_pool(pool)
        for _ in range(PULLS):
            pulls.append(server._collect_worker_stacks(stall_dir, wait=1.0))
        proc = (pool._processes or {}).get(worker_pid)
        assert proc is not None and proc.is_alive(), (
            f"worker {worker_pid} ended after {len(pulls)} pulls: exitcode={getattr(proc, 'exitcode', None)}"
        )
        stop_file.write_text("stop")
        assert future.result(timeout=60) == "op-done"
    finally:
        stop_file.write_text("stop")
        pool.shutdown(wait=True, cancel_futures=True)

    assert len(pulls) == PULLS
    assert any("_park" in block for block in pulls)
