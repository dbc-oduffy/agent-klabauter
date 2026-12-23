"""Every worker pool starts its workers by `spawn`, whatever the platform's default start method is."""

from __future__ import annotations

import multiprocessing
import threading

import pytest

from coordinator_core.warm import server

_OTHER = [m for m in multiprocessing.get_all_start_methods() if m != "spawn"]


@pytest.mark.skipif(not _OTHER, reason="this platform can only spawn")
@pytest.mark.parametrize("default", _OTHER)
def test_no_pool_follows_the_platform_default(tmp_path, monkeypatch, default):
    real = multiprocessing.get_context
    monkeypatch.setattr(server.multiprocessing, "get_context", lambda method=None: real(method or default))
    monkeypatch.setattr(server.breadcrumb, "svc_dir", lambda _root: tmp_path / "svc")
    ctx = server._ServerContext.__new__(server._ServerContext)
    ctx.engine_root = tmp_path
    ctx._dispatch_pool = ctx._guard_pool = ctx._long_op_pool = None
    ctx._dispatch_pool_lock = threading.Lock()
    ctx._guard_pool_lock = threading.Lock()
    ctx._long_op_pool_lock = threading.Lock()
    pools = [ctx._ensure_dispatch_pool(), ctx._ensure_guard_pool(), ctx._ensure_long_op_pool()]
    try:
        assert [p._mp_context.get_start_method() for p in pools] == ["spawn"] * 3
    finally:
        for pool in pools:
            pool.shutdown(wait=False)
