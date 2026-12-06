"""A full stall record names every server thread's OS thread id and carries one stack section per
process-pool worker, pulled from a spawn-start pool (the Windows start method) through the real
`_worker_process_init` and `_write_stall_record`; only the blocked task is a module-level stand-in.
"""

from __future__ import annotations

import concurrent.futures
import multiprocessing
import re
import threading
import time
import weakref
from pathlib import Path

import pytest

from coordinator_core.warm import server

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

_THREAD_HEADER = re.compile(r"^(?:Current thread|Thread) 0x[0-9a-f]+ native_id=(\S+) name=.* \(most recent call first\):$")


@pytest.fixture(autouse=True)
def _isolated_pool_registry(monkeypatch) -> None:
    monkeypatch.setattr(server, "_STACK_POOLS", weakref.WeakSet())


def _blocked_in_stand_in_op(pid_file: str, stop_file: str) -> None:
    """Module-level so the spawned worker can unpickle it."""
    import os

    Path(pid_file).write_text(str(os.getpid()))
    while not Path(stop_file).exists():
        time.sleep(0.05)


def _wait_for(path: Path, secs: float = 60.0) -> str:
    deadline = time.monotonic() + secs
    while time.monotonic() < deadline:
        if path.exists() and path.read_text().strip():
            return path.read_text().strip()
        time.sleep(0.05)
    raise AssertionError(f"{path} never appeared")


def _thread_headers(text: str) -> list[str]:
    return [ln for ln in text.splitlines() if ln.endswith("(most recent call first):")]


def test_every_thread_header_carries_the_os_thread_id() -> None:
    stop = threading.Event()
    hot = threading.Thread(target=stop.wait, name="hot-idle-watchdog-stand-in", daemon=True)
    hot.start()
    try:
        while hot.native_id is None:
            time.sleep(0.01)
        headers = _thread_headers(server._render_all_thread_stacks())
    finally:
        stop.set()
    assert headers
    for header in headers:
        match = _THREAD_HEADER.match(header)
        assert match is not None, header
        assert match.group(1).isdigit(), header
    assert any(f"native_id={hot.native_id} name=hot-idle-watchdog-stand-in " in h for h in headers)


def test_stall_record_has_native_ids_and_a_stack_section_per_pool_worker(tmp_path: Path) -> None:
    stall_dir = tmp_path / "stall-dumps"
    stop_file = tmp_path / "stop"
    pid_files = [tmp_path / "pid-0", tmp_path / "pid-1"]
    pool = concurrent.futures.ProcessPoolExecutor(
        max_workers=2,
        mp_context=multiprocessing.get_context("spawn"),
        initializer=server._worker_process_init,
        initargs=(str(tmp_path / "stderr"), str(stall_dir)),
    )
    try:
        for pid_file in pid_files:
            pool.submit(_blocked_in_stand_in_op, str(pid_file), str(stop_file))
        worker_pids = [int(_wait_for(p)) for p in pid_files]
        assert len(set(worker_pids)) == 2
        server._register_stack_pool(pool)
        time.sleep(0.5)  # a spawn worker arms its dump after the task starts printing its pid

        record = server._write_stall_record(stall_dir, None, key="native-ids", full=True, sample_box=False)

        assert record is not None
        text = record.read_text(encoding="utf-8")
        server_part, _, pool_part = text.partition("--- pool workers ---")
        assert pool_part, "dump has no pool workers block"
        server_headers = _thread_headers(server_part)
        assert server_headers and all(_THREAD_HEADER.match(h) for h in server_headers)
        for pid in worker_pids:
            marker = f"worker-pid: {pid}\n"
            assert pool_part.count(marker) == 1, pool_part
            section = pool_part.split(marker, 1)[1].split("worker-pid: ", 1)[0]
            assert "_blocked_in_stand_in_op" in section, section
            assert "no answer within" not in section
            assert any(_THREAD_HEADER.match(h) for h in _thread_headers(section)), section
    finally:
        stop_file.write_text("stop")
        pool.shutdown(wait=True, cancel_futures=True)


def test_stub_record_stays_free_of_thread_stacks(tmp_path: Path) -> None:
    record = server._write_stall_record(tmp_path / "stall-dumps", None, key="stub", full=False, sample_box=False)
    assert record is not None
    text = record.read_text(encoding="utf-8")
    assert "native_id=" not in text
    assert "--- pool workers ---" not in text
