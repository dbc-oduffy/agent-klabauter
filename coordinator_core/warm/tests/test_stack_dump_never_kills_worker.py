"""Pulling a pool worker's stack never ends the worker.

A real `ProcessPoolExecutor` worker armed by `_worker_process_init` runs an op whose threads recurse
deep under a tiny switch interval, while the server-side `_collect_worker_stacks` pulls its stack
repeatedly. The worker must live, the op must return, and the pulls must reach the op frame.
"""

from __future__ import annotations

import concurrent.futures
import multiprocessing
import os
import sys
import time
import weakref
from pathlib import Path

import pytest

from coordinator_core.warm import server

pytestmark = [
    pytest.mark.cadence,
    pytest.mark.spawns_process,
    pytest.mark.skipif(sys.platform == "win32", reason="POSIX stack-pull transport"),
]

PULLS = 200
THREADS = 4
DEPTH = 400


@pytest.fixture(autouse=True)
def _isolated_pool_registry(monkeypatch) -> None:
    monkeypatch.setattr(server, "_STACK_POOLS", weakref.WeakSet())


def _descend(depth: int) -> int:
    return _descend(depth - 1) + 1 if depth else 0


def _recurse(depth: int, stop_file: str) -> None:
    while not os.path.exists(stop_file):
        for _ in range(50):
            _descend(depth)


def _deep_threaded_stack_op(pid_file: str, stop_file: str) -> str:
    """Module-level so the spawned worker can unpickle it."""
    import threading

    sys.setswitchinterval(1e-5)
    Path(pid_file).write_text(str(os.getpid()))
    threads = [
        threading.Thread(target=_recurse, args=(DEPTH, stop_file), daemon=True) for _ in range(THREADS)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return "op-done"


def _wait_for(path: Path, secs: float = 30.0) -> str:
    deadline = time.monotonic() + secs
    while time.monotonic() < deadline:
        if path.exists() and path.read_text().strip():
            return path.read_text().strip()
        time.sleep(0.05)
    raise AssertionError(f"{path} never appeared")


def test_two_hundred_stack_pulls_leave_the_worker_alive_and_the_op_finishing(tmp_path: Path) -> None:
    stall_dir = tmp_path / "stall-dumps"
    pid_file, stop_file = tmp_path / "pid", tmp_path / "stop"
    pool = concurrent.futures.ProcessPoolExecutor(
        max_workers=1,
        mp_context=multiprocessing.get_context(),
        initializer=server._worker_process_init,
        initargs=(str(tmp_path / "stderr"), str(stall_dir)),
    )
    pulls: list[str] = []
    try:
        future = pool.submit(_deep_threaded_stack_op, str(pid_file), str(stop_file))
        worker_pid = int(_wait_for(pid_file))
        server._register_stack_pool(pool)
        for _ in range(PULLS):
            pulls.append(server._collect_worker_stacks(stall_dir, wait=1.0))
            if future.done():
                break
        alive = (pool._processes or {}).get(worker_pid)
        assert alive is not None and alive.is_alive(), (
            f"worker {worker_pid} ended after {len(pulls)} pulls: exitcode={getattr(alive, 'exitcode', None)}"
        )
        stop_file.write_text("stop")
        assert future.result(timeout=60) == "op-done"
    finally:
        stop_file.write_text("stop")
        pool.shutdown(wait=True, cancel_futures=True)

    assert len(pulls) == PULLS
    for block in pulls:
        assert "could not be delivered" not in block
        assert "never armed" not in block
    assert any("_deep_threaded_stack_op" in block for block in pulls)
