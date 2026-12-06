"""A pool worker killed by a fatal signal leaves its faulthandler dump and current op under
`<stall_dir>/worker-crashes`, whether the death is read by the dispatch diagnosis or only seen by the
pool rebuild's prune.

Drives the real `_worker_process_init` in a real `ProcessPoolExecutor` worker; only the op the worker
dies in is a module-level stand-in the spawned worker can import.
"""

from __future__ import annotations

import concurrent.futures
import multiprocessing
import os
import signal
import time
from pathlib import Path

import pytest

from coordinator_core.warm import server

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

_METHOD = "test.crash_op"


def _segv_mid_op(msg: dict) -> None:
    """Module-level so the spawned worker can unpickle it."""
    server._record_current_op(msg)
    os.kill(os.getpid(), signal.SIGSEGV)
    time.sleep(30)


def _clean_op(msg: dict) -> int:
    server._record_current_op(msg)
    return os.getpid()


def _pool(tmp_path: Path) -> concurrent.futures.ProcessPoolExecutor:
    return concurrent.futures.ProcessPoolExecutor(
        max_workers=1,
        mp_context=multiprocessing.get_context(),
        initializer=server._worker_process_init,
        initargs=(str(tmp_path / "stderr"), str(tmp_path / "stall-dumps")),
    )


def _kill_worker(pool: concurrent.futures.ProcessPoolExecutor) -> None:
    future = pool.submit(_segv_mid_op, {"method": _METHOD})
    with pytest.raises(concurrent.futures.process.BrokenProcessPool):
        future.result(timeout=60)


def _records(tmp_path: Path) -> list[Path]:
    return sorted((tmp_path / "stall-dumps" / "worker-crashes").glob("*.log"))


def test_dispatch_diagnosis_retains_the_dump_and_the_op(tmp_path: Path) -> None:
    pool = _pool(tmp_path)
    try:
        _kill_worker(pool)
        diag = server._dead_worker_diagnosis(pool, str(tmp_path / "stderr"), tmp_path / "stall-dumps")
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    pid = diag["worker_pid"]
    (record,) = _records(tmp_path)
    assert diag["crash_record"] == str(record)
    assert record.name.startswith(f"{pid}-")
    text = record.read_text(encoding="utf-8")
    assert "Fatal Python error" in text
    assert f"op: {_METHOD}" in text
    assert not (tmp_path / "stderr" / f"{pid}.log").exists()


def test_a_death_only_the_rebuild_sees_is_still_retained(tmp_path: Path) -> None:
    pool = _pool(tmp_path)
    try:
        _kill_worker(pool)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    server._prune_worker_stderr_logs(tmp_path / "stderr")

    (record,) = _records(tmp_path)
    text = record.read_text(encoding="utf-8")
    assert "Fatal Python error" in text
    assert f"op: {_METHOD}" in text
    assert not list((tmp_path / "stderr").glob("*.log"))


def test_a_clean_log_is_deleted_not_retained(tmp_path: Path) -> None:
    pool = _pool(tmp_path)
    try:
        pid = pool.submit(_clean_op, {"method": _METHOD}).result(timeout=60)
    finally:
        pool.shutdown(wait=True)

    log = tmp_path / "stderr" / f"{pid}.log"
    assert log.exists() and f"op: {_METHOD}" in log.read_text(encoding="utf-8")
    server._prune_worker_stderr_logs(tmp_path / "stderr")

    assert not log.exists()
    assert _records(tmp_path) == []


def test_a_nonzero_exit_without_a_fatal_dump_is_retained_and_a_zero_exit_is_not(tmp_path: Path) -> None:
    stderr_dir, stall_dir = tmp_path / "stderr", tmp_path / "stall-dumps"
    stderr_dir.mkdir()
    (stderr_dir / "11.log").write_text("op: x 1\nboom\n")
    (stderr_dir / "12.log").write_text("op: x 1\n")

    tail, record = server._consume_worker_stderr(stderr_dir, 11, stall_dir, 7)
    assert "boom" in tail and record is not None and record.parent.name == "worker-crashes"
    _, none = server._consume_worker_stderr(stderr_dir, 12, stall_dir, 0)
    assert none is None
    assert not list(stderr_dir.glob("*.log"))
    assert len(_records(tmp_path)) == 1


def test_only_the_newest_crash_records_are_kept(tmp_path: Path) -> None:
    stderr_dir, stall_dir = tmp_path / "stderr", tmp_path / "stall-dumps"
    stderr_dir.mkdir()
    total = server.WORKER_CRASH_KEEP + 5
    for pid in range(1, total + 1):
        log = stderr_dir / f"{pid}.log"
        log.write_text("Fatal Python error: Segmentation fault\n")
        server._consume_worker_stderr(stderr_dir, pid, stall_dir, -11)
        crash = stall_dir / "worker-crashes"
        for f in crash.glob(f"{pid}-*.log"):
            os.utime(f, (1_000_000 + pid, 1_000_000 + pid))

    kept = _records(tmp_path)
    assert len(kept) == server.WORKER_CRASH_KEEP
    assert not [r for r in kept if int(r.name.split("-")[0]) <= 5]


def test_the_pool_dispatch_worker_records_its_op_before_the_body_runs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log = tmp_path / "w.log"
    seen: list[str] = []
    with open(log, "w", buffering=1, encoding="utf-8") as fh:
        monkeypatch.setattr(server, "_WORKER_STDERR_FILE", fh)
        monkeypatch.setattr(server, "_import_op_module", lambda *a, **k: True)
        monkeypatch.setattr(server, "_arm_stall_dump", lambda *a, **k: (lambda: None))
        monkeypatch.setattr(server, "_journal_landed", lambda *a, **k: None)
        monkeypatch.setattr(
            server, "_pool_dispatch_worker_body", lambda msg, caller: seen.append(log.read_text(encoding="utf-8")) or {}
        )
        server._pool_dispatch_worker({"method": _METHOD, "params": {}}, None, None, None)

    assert seen and f"op: {_METHOD} " in seen[0]
