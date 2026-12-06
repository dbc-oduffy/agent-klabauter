"""A POSIX hook-lane pool worker keeps its inherited nice; a heavy worker still drops to background."""

from __future__ import annotations

import pytest

from coordinator_core.warm import polite_io, server


@pytest.fixture
def lowered(monkeypatch: pytest.MonkeyPatch) -> list:
    calls: list = []
    monkeypatch.setattr(polite_io, "lower_own_priority", lambda: calls.append(1) or {})
    monkeypatch.setattr(server, "_prime_posix_worker", lambda: False)
    return calls


def test_posix_hook_lane_worker_is_not_dropped(lowered: list, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server.sys, "platform", "darwin")
    server._drop_worker_priority(hook_lane=True)
    assert lowered == []


def test_posix_heavy_worker_is_still_dropped(lowered: list, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server.sys, "platform", "darwin")
    server._drop_worker_priority(hook_lane=False)
    assert lowered == [1]


def test_windows_hook_lane_worker_is_still_dropped(lowered: list, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server.sys, "platform", "win32")
    server._drop_worker_priority(hook_lane=True)
    assert lowered == [1]


def test_guard_pool_initargs_mark_the_hook_lane(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    import threading

    captured: dict = {}

    class _Pool:
        def __init__(self, **kwargs) -> None:
            captured.update(kwargs)

    ctx = server._ServerContext.__new__(server._ServerContext)
    ctx._worker_stderr_dir = tmp_path
    ctx._stall_dir = tmp_path
    ctx._guard_pool_lock = threading.Lock()
    monkeypatch.setattr(ctx, "_ensure_dispatch_pool", lambda: None, raising=False)
    monkeypatch.setattr(server.concurrent.futures, "ProcessPoolExecutor", _Pool)
    monkeypatch.setattr(server, "_start_telemetry_drain", lambda q: threading.Event())
    monkeypatch.setattr(server, "_register_stack_pool", lambda p: None)
    ctx._build_guard_pool()
    assert captured["initializer"] is server._worker_process_init
    assert captured["initargs"][4] is True
