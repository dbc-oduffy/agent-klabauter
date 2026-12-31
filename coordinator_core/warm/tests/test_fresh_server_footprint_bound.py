"""A booted, idle warm server stays within a thread ceiling derived from its sizing constants and within a
per-thread CPU budget; the guard standby shares the live guard pool's telemetry drain."""

from __future__ import annotations

import concurrent.futures
import threading
import time

import psutil
import pytest

from coordinator_core.warm import idle, server

_IDLE_WINDOW_SECS = 6.0
_IDLE_CPU_S_60_BOUND = 60.0 * server.WARM_THREAD_CPU_BUDGET_RATIO * 2
_PER_PROCESS_BOOT_CPU_S = 3.0
_SETTLE_POLLS = 40
_SETTLED_CPU_S_PER_POLL = 0.25


class _VersionState:
    server_sha = "deadbeef"


def _thread_cpu() -> dict:
    return {t.id: t.user_time + t.system_time for t in psutil.Process().threads()}


def _tree_cpu() -> float:
    proc = psutil.Process()
    total = sum(proc.cpu_times()[:2])
    for child in proc.children(recursive=True):
        try:
            total += sum(child.cpu_times()[:2])
        except psutil.NoSuchProcess:
            continue
    return total


def _threads_over_budget(before: dict, after: dict, budget: float) -> dict:
    return {tid: after[tid] - cpu for tid, cpu in before.items() if tid in after and after[tid] - cpu > budget}


def _boot_idle_server(tmp_path, monkeypatch):
    block = threading.Event()

    def connect(handle) -> None:
        block.wait()
        raise OSError("released")

    monkeypatch.setattr(server, "_connect_pipe", connect)
    monkeypatch.setattr(server, "_create_pipe_instance", lambda name, sid: 1)
    monkeypatch.setattr(server, "_close_handle", lambda handle: None)
    monkeypatch.setattr(server, "_IDLE_WATCHDOG_POLL_SECS", 0.5)
    # trap: idle time counts from process start; late in a long session the watchdog would end pytest itself.
    monkeypatch.setattr(idle, "_last_invocation_monotonic", time.monotonic())
    ctx = server._ServerContext(name="pipe-footprint", sid="sid", version_state=_VersionState(), engine_root=tmp_path)
    ctx._start_worker_pool()
    ctx._start_pending_listener_pool(1)
    threading.Thread(target=ctx._idle_watchdog_loop, name="idle-watchdog", daemon=True).start()
    ctx.start_boot_prewarm().join(timeout=120)
    return ctx, block


def _stop(ctx, block) -> None:
    ctx._idle_watchdog_stop.set()
    block.set()
    for attr in ("_dispatch_pool", "_guard_pool"):
        pool = getattr(ctx, attr, None)
        if isinstance(pool, concurrent.futures.ProcessPoolExecutor):
            pool.shutdown(wait=False, cancel_futures=True)
    for attr in ("_telemetry_drain_stop", "_guard_telemetry_drain_stop"):
        stop = ctx.__dict__.get(attr)
        if stop is not None:
            stop.set()


def test_the_thread_ceiling_follows_the_sizing_constants(monkeypatch: pytest.MonkeyPatch) -> None:
    base = server.fresh_server_thread_ceiling()
    monkeypatch.setattr(server, "WORKER_POOL_SIZE", server.WORKER_POOL_SIZE + 7)
    assert server.fresh_server_thread_ceiling() == base + 7
    monkeypatch.setattr(server, "_GUARD_LANE_THREADS", server._GUARD_LANE_THREADS + 3)
    assert server.fresh_server_thread_ceiling() == base + 10


def test_a_booted_idle_server_stays_under_the_thread_ceiling_and_cpu_budgets(tmp_path, monkeypatch) -> None:
    tree0 = _tree_cpu()
    earlier = set(threading.enumerate())  # left running by other tests in this process
    ctx, block = _boot_idle_server(tmp_path, monkeypatch)
    try:
        threads = 1 + len(set(threading.enumerate()) - earlier)  # the server's own, and its main thread
        assert threads <= server.fresh_server_thread_ceiling()

        last = _tree_cpu()
        for _ in range(_SETTLE_POLLS):
            time.sleep(1.0)
            now = _tree_cpu()
            if now - last < _SETTLED_CPU_S_PER_POLL:
                break
            last = now
        else:
            pytest.fail("boot CPU of the server tree did not settle")
        procs = 1 + len(psutil.Process().children(recursive=True))
        boot_cpu = _tree_cpu() - tree0
        boot_cpu_bound = procs * _PER_PROCESS_BOOT_CPU_S
        print(f"boot_threads={threads} ceiling={server.fresh_server_thread_ceiling()} procs={procs} boot_cpu_s={boot_cpu:.2f} bound={boot_cpu_bound:.2f}")
        assert boot_cpu <= boot_cpu_bound, f"boot_cpu_s={boot_cpu:.1f} over {procs} processes"

        before_threads = _thread_cpu()
        before_proc = _tree_cpu()
        time.sleep(_IDLE_WINDOW_SECS)
        after_threads = _thread_cpu()
        proc_cpu = _tree_cpu() - before_proc

        budget = _IDLE_WINDOW_SECS * server.WARM_THREAD_CPU_BUDGET_RATIO
        offenders = _threads_over_budget(before_threads, after_threads, budget)
        assert not offenders, f"threads over {budget:.2f} CPU-s in {_IDLE_WINDOW_SECS}s idle: {offenders}"
        idle_cpu_s_60 = proc_cpu / _IDLE_WINDOW_SECS * 60.0
        print(f"idle_cpu_s_60={idle_cpu_s_60:.2f}")
        assert idle_cpu_s_60 <= _IDLE_CPU_S_60_BOUND, f"idle_cpu_s_60={idle_cpu_s_60:.1f} boot_threads={threads}"
    finally:
        _stop(ctx, block)


def test_the_per_thread_ratchet_flags_a_spinning_thread_and_passes_an_idle_one() -> None:
    stop = threading.Event()
    spinner = threading.Thread(target=lambda: [None for _ in iter(stop.is_set, True)], daemon=True)
    idler = threading.Thread(target=stop.wait, daemon=True)
    spinner.start()
    idler.start()
    budget = 1.0 * server.WARM_THREAD_CPU_BUDGET_RATIO
    offenders: dict = {}
    try:
        before = _thread_cpu()
        # A busy box gives the spinner its share late, so the window ends when it went over.
        deadline = time.monotonic() + 60.0
        while not offenders and time.monotonic() < deadline:
            time.sleep(1.0)
            offenders = _threads_over_budget(before, _thread_cpu(), budget)
    finally:
        stop.set()
    assert len(offenders) == 1


def test_a_guard_standby_shares_the_live_guard_telemetry_drain(tmp_path, monkeypatch) -> None:
    started = []
    monkeypatch.setattr(server, "_start_telemetry_drain", lambda q: (started.append(q), threading.Event())[1])
    monkeypatch.setattr(concurrent.futures, "ProcessPoolExecutor", lambda **kw: object())
    monkeypatch.setattr(server, "_register_stack_pool", lambda pool: None)
    ctx = server._ServerContext(name="pipe-standby", sid="sid", version_state=_VersionState(), engine_root=tmp_path)
    monkeypatch.setattr(ctx, "_ensure_dispatch_pool", lambda: None)
    ctx._worker_stderr_dir = tmp_path
    ctx._stall_dir = tmp_path

    ctx._build_guard_pool()
    live_stop = ctx._guard_telemetry_drain_stop
    ctx._build_guard_pool(standby=True)

    assert len(started) == 1
    assert not live_stop.is_set()
    assert "_standby_drain_stop" not in ctx.__dict__


def test_a_guard_standby_with_no_live_drain_runs_its_own(tmp_path, monkeypatch) -> None:
    started = []
    monkeypatch.setattr(server, "_start_telemetry_drain", lambda q: (started.append(q), threading.Event())[1])
    monkeypatch.setattr(concurrent.futures, "ProcessPoolExecutor", lambda **kw: object())
    monkeypatch.setattr(server, "_register_stack_pool", lambda pool: None)
    ctx = server._ServerContext(name="pipe-standby-own", sid="sid", version_state=_VersionState(), engine_root=tmp_path)
    monkeypatch.setattr(ctx, "_ensure_dispatch_pool", lambda: None)
    ctx._worker_stderr_dir = tmp_path
    ctx._stall_dir = tmp_path

    ctx._build_guard_pool(standby=True)

    assert len(started) == 1
    assert "_standby_drain_stop" in ctx.__dict__
