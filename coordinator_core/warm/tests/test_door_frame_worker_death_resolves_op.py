"""A `--repo` door frame resolves to its op, so a worker death under a COMPUTE_ONLY op retries."""

from __future__ import annotations

import os
import signal
import threading

import pytest

from coordinator_core.warm import breadcrumb, server
from coordinator_core.warm.client import WARM_DISPATCH_INDETERMINATE

pytestmark = pytest.mark.complete

_COMPUTE_OP = "plan.prep_gate"
_MUTATING_OP = "dispatch.ask_stage"


def _door_frame(argv: list) -> dict:
    return {
        "jsonrpc": "2.0",
        "id": 21,
        "method": "invoke.from_argv",
        "params": {"argv": argv, "cwd": "/repo"},
        "_engine_token": "client-token",
    }


def _exiting_worker(msg, caller) -> None:
    os._exit(7)


def _segv_worker(msg, caller) -> None:
    os.kill(os.getpid(), signal.SIGSEGV)


def _real_pool_ctx(tmp_path, monkeypatch):
    monkeypatch.setenv(breadcrumb.RUNTIME_BASE_ENV, str(tmp_path / "runtime"))
    ctx = server._ServerContext.__new__(server._ServerContext)
    ctx._pool_outstanding = server.InFlightCounter()
    ctx._dispatch_pool = None
    ctx._dispatch_pool_lock = threading.Lock()
    ctx.engine_root = tmp_path / "engine"
    return ctx


def _dispatch(ctx, frame: dict) -> dict:
    try:
        return ctx._pool_dispatch(frame)
    finally:
        pool = ctx._dispatch_pool
        if pool is not None:
            pool.shutdown(wait=False, cancel_futures=True)


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        ([_COMPUTE_OP, "{}"], _COMPUTE_OP),
        (["--repo", "/repo", _COMPUTE_OP, "{}"], _COMPUTE_OP),
        (["--params-file", "/p.json", "--repo", "/repo", _COMPUTE_OP], _COMPUTE_OP),
        (["--verbose", _COMPUTE_OP], _COMPUTE_OP),
    ],
)
def test_effective_method_skips_door_flags(argv: list, expected: str) -> None:
    assert server._effective_method(_door_frame(argv)) == expected


def test_effective_method_without_a_positional_stays_the_wrapper() -> None:
    assert server._effective_method(_door_frame(["--repo", "/repo"])) == "invoke.from_argv"


@pytest.mark.skipif(os.name == "nt", reason="signal exit codes are POSIX")
@pytest.mark.parametrize("worker", [_exiting_worker, _segv_worker])
def test_compute_only_door_frame_with_repo_flag_is_not_indeterminate(
    worker, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(server, "_pool_dispatch_worker", worker)
    monkeypatch.setattr(server, "_run_dispatch", lambda *a, **k: {"jsonrpc": "2.0", "id": 21, "result": "retried"})
    ctx = _real_pool_ctx(tmp_path, monkeypatch)
    out = _dispatch(ctx, _door_frame(["--repo", "/repo", _COMPUTE_OP, "{}"]))
    assert "error" not in out or out["error"].get("code") != WARM_DISPATCH_INDETERMINATE


@pytest.mark.skipif(os.name == "nt", reason="signal exit codes are POSIX")
def test_mutating_door_frame_with_repo_flag_still_gets_the_envelope_naming_the_op(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(server, "_pool_dispatch_worker", _segv_worker)
    calls: list = []
    monkeypatch.setattr(server, "_run_dispatch", lambda *a, **k: calls.append(1) or {})
    ctx = _real_pool_ctx(tmp_path, monkeypatch)
    out = _dispatch(ctx, _door_frame(["--repo", "/repo", _MUTATING_OP, "{}"]))
    assert out["error"]["code"] == WARM_DISPATCH_INDETERMINATE
    assert out["error"]["data"]["diagnosis"]["op"] == _MUTATING_OP
    assert f"op={_MUTATING_OP!r}" in out["error"]["message"]
    assert calls == []
