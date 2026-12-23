"""`warm_guard.evaluate` (hook-prefixed, classified MUTATING) is served on the guard lane with every dispatch worker held."""

from __future__ import annotations

import concurrent.futures
import json
import threading
import time
from pathlib import Path

import pytest

from coordinator_core.authz.classification import OpClass, classify
from coordinator_core import _engine_landing
from coordinator_core.warm import hook_http, server, telemetry

_GUARD_OP = hook_http.DEFAULT_OP_NAME
_HOLD_OP = "dispatch.ask_stage"
_HOLD_SECS = 2.0
_BAR_SECS = 0.5


def _frame(method: str, request_id: int) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "method": method, "params": {}, "_engine_token": "client-token"}


class _VersionState:
    server_sha = "deadbeef"

    def is_skewed(self, client_token: str) -> bool:
        return False

    def is_token_skewed(self, client_token: str) -> bool:
        return self.is_skewed(client_token)


class _FakeIO:
    def __init__(self, frame: dict) -> None:
        self._lines = [(json.dumps(frame) + "\n").encode("utf-8")]
        self.written: list = []

    def readline(self) -> bytes:
        return self._lines.pop(0) if self._lines else b""

    def write(self, data: bytes) -> None:
        self.written.append(data)

    def flush(self) -> None:
        pass

    def close(self) -> None:
        pass


def _wait(predicate, secs: float) -> bool:
    deadline = time.monotonic() + secs
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def _settle(ctx, release) -> None:
    release.set()
    _wait(lambda: ctx._busy_workers() == 0 and ctx.drain_outstanding() == 0, 5.0)
    ctx._dispatch_pool.shutdown(wait=True, cancel_futures=True)
    telemetry._REQUESTS.clear()


def _saturated_ctx(tmp_path, monkeypatch, release):
    def _body(msg, caller):
        if msg.get("method") == _HOLD_OP and msg["id"] < server.WORKER_POOL_SIZE:
            release.wait(_HOLD_SECS)
        return {"jsonrpc": "2.0", "id": msg.get("id"), "result": {"ok": 1}}

    monkeypatch.setattr(server, "_pool_dispatch_worker_body", _body)
    monkeypatch.setattr(_engine_landing, "_import_identity", None)
    monkeypatch.setattr(telemetry, "flush_requests", lambda *_a, **_k: None)
    telemetry._REQUESTS.clear()
    ctx = server._ServerContext(
        name="pipe-warm-guard", sid="sid-warm-guard", version_state=_VersionState(), engine_root=tmp_path
    )
    ctx._claim_dir = tmp_path / "claims"
    ctx._claim_dir.mkdir()
    ctx._dispatch_pool = concurrent.futures.ThreadPoolExecutor(
        max_workers=server.WORKER_POOL_SIZE + server._LIGHT_RESERVE_WORKERS
    )
    # The first call of a process pays its imports, which alone can miss the bar on a busy box; a warm server has them.
    ctx._serve_queued(_FakeIO(_frame(_GUARD_OP, 999)), (time.time(), 0), lane="worker")
    telemetry._REQUESTS.clear()
    ctx._start_worker_pool(pool_size=server.WORKER_POOL_SIZE)
    for i in range(server.WORKER_POOL_SIZE):
        ctx._enqueue_connection(_FakeIO(_frame(_HOLD_OP, i)), admitted=False)
    assert _wait(lambda: ctx._busy_workers() == server.WORKER_POOL_SIZE, 5.0)
    return ctx


def test_warm_guard_evaluate_is_still_classified_mutating() -> None:
    assert classify(_GUARD_OP) == OpClass.MUTATING
    assert server._is_light_mutating(_GUARD_OP)


def test_warm_guard_evaluate_is_served_on_guard_lane_with_every_worker_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = threading.Event()
    ctx = _saturated_ctx(tmp_path, monkeypatch, release)
    guard_io = _FakeIO(_frame(_GUARD_OP, 1000))
    try:
        ctx._enqueue_connection(guard_io, admitted=False)
        assert _wait(lambda: bool(guard_io.written), _BAR_SECS)
        assert _wait(lambda: any(r.get("op") == _GUARD_OP for r in telemetry.request_samples()), 2.0), (
            telemetry.request_samples()
        )
        row = [r for r in telemetry.request_samples() if r.get("op") == _GUARD_OP][-1]
        assert row["lane"] == "guard", row
        assert row["end_ts"] - row["enqueue_ts"] <= _BAR_SECS, row
    finally:
        _settle(ctx, release)


def test_non_guard_op_under_the_same_saturation_still_waits_for_a_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = threading.Event()
    ctx = _saturated_ctx(tmp_path, monkeypatch, release)
    heavy_io = _FakeIO(_frame(_HOLD_OP, 2000))
    try:
        ctx._enqueue_connection(heavy_io, admitted=False)
        assert not _wait(lambda: bool(heavy_io.written), 0.3)
        release.set()
        assert _wait(lambda: bool(heavy_io.written), 5.0)
    finally:
        _settle(ctx, release)
