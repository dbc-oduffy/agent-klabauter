"""The long-op pool rebuilds on a dead forkserver and names the socket path when it cannot recover.

A real forkserver-backed long-op process pool serves one op, the forkserver's `pymp-*` socket dir is
removed, and the next op on the same server object must still run exactly once.
"""

from __future__ import annotations

import concurrent.futures
import json
import multiprocessing
import os
import shutil
import threading
import time
from pathlib import Path

import pytest

from coordinator_core import _engine_landing
from coordinator_core.warm import dispatch_ack, forkserver_health, server, telemetry

pytestmark = [
    pytest.mark.spawns_process,
    pytest.mark.skipif(
        "forkserver" not in multiprocessing.get_all_start_methods(), reason="forkserver start method is POSIX-only"
    ),
]

_REVERIFY = "review.reverify"


class _VersionState:
    server_sha = "deadbeef"

    def is_skewed(self, client_token: str) -> bool:
        return False

    def is_token_skewed(self, client_token: str) -> bool:
        return False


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


def _answer_and_count(msg, caller, dispatch_key=None, claim_dir=None, stall_secs: float = 10.0):
    """Module-level so a forkserver worker can unpickle it; appends one line per run to the file named in params."""
    params = msg.get("params") or {}
    with open(params["ran_file"], "a", encoding="utf-8") as handle:
        handle.write(f"{params['tag']}\n")
    return {"jsonrpc": "2.0", "id": msg.get("id"), "result": {"ok": params["tag"]}}


def _serve(ctx, params: dict, request_id: int) -> dict:
    frame = {"jsonrpc": "2.0", "id": request_id, "method": _REVERIFY, "params": params, "_engine_token": "t"}
    io_obj = _FakeIO(frame)
    server._handle_connection(
        io_obj,
        version_state=_VersionState(),
        server_sha="x",
        close_listener=lambda: None,
        drain=lambda: None,
        in_flight=server.InFlightCounter(),
        dispatch=ctx._pool_dispatch,
    )
    return json.loads(io_obj.written[0])


def _new_long_pool(ctx) -> concurrent.futures.ProcessPoolExecutor:
    return concurrent.futures.ProcessPoolExecutor(
        max_workers=1,
        mp_context=multiprocessing.get_context("forkserver"),
        initializer=server._worker_process_init,
        initargs=(str(ctx._worker_stderr_dir),),
    )


@pytest.fixture
def forkserver_ctx(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A `_ServerContext` over a thread-backed dispatch pool and a real forkserver-backed long-op pool."""
    monkeypatch.setattr(_engine_landing, "_import_identity", None, raising=False)
    monkeypatch.setattr(server, "_ack_store", dispatch_ack.AckStore(boot_ns=0))
    monkeypatch.setattr(telemetry, "flush_requests", lambda *_a, **_k: None)
    monkeypatch.setattr(server, "_pool_dispatch_worker", _answer_and_count)
    ctx = server._ServerContext(name="pipe-fs", sid="sid-fs", version_state=_VersionState(), engine_root=tmp_path)
    ctx._claim_dir = tmp_path / "claims"
    ctx._claim_dir.mkdir()
    ctx._worker_stderr_dir = tmp_path / "pool-worker-stderr"
    ctx._stall_dir = tmp_path / "stall"
    dispatch_pool = concurrent.futures.ThreadPoolExecutor(max_workers=4)
    ctx._dispatch_pool = dispatch_pool
    ctx._build_long_op_pool = lambda: _new_long_pool(ctx)
    ctx._long_op_pool = _new_long_pool(ctx)
    ran_file = tmp_path / "ran.txt"
    try:
        yield ctx, ran_file
    finally:
        pool = ctx._long_op_pool
        if pool is not None:
            pool.shutdown(wait=False, cancel_futures=True)
            for proc in list((getattr(pool, "_processes", None) or {}).values()):
                try:
                    proc.kill()
                except Exception:  # noqa: BLE001 -- an already-dead worker is the goal
                    pass
        dispatch_pool.shutdown(wait=True, cancel_futures=True)
        forkserver_health.reset_forkserver()


def _ran(ran_file: Path) -> list:
    return ran_file.read_text(encoding="utf-8").split() if ran_file.exists() else []


def _first_op_starts_the_forkserver(ctx, ran_file: Path) -> str:
    reply = _serve(ctx, {"ran_file": str(ran_file), "tag": "first"}, 1)
    assert reply["result"]["ok"] == "first", reply
    path = forkserver_health.forkserver_socket_path()
    assert path is not None and os.path.exists(path)
    return path


def test_the_next_long_op_succeeds_on_the_same_server_after_the_forkserver_dir_is_removed(forkserver_ctx, capfd) -> None:
    ctx, ran_file = forkserver_ctx
    old_path = _first_op_starts_the_forkserver(ctx, ran_file)
    old_pool = ctx._long_op_pool
    shutil.rmtree(os.path.dirname(old_path))
    assert forkserver_health.forkserver_dead()

    reply = _serve(ctx, {"ran_file": str(ran_file), "tag": "second"}, 2)

    assert reply["result"]["ok"] == "second", reply
    new_path = forkserver_health.forkserver_socket_path()
    assert new_path != old_path and os.path.exists(new_path)
    assert ctx._long_op_pool is not old_pool
    assert _ran(ran_file) == ["first", "second"]
    assert f"forkserver socket {old_path} missing; long-op pool rebuilt" in capfd.readouterr().err


def test_a_connect_time_failure_at_submit_rebuilds_once_and_the_op_body_runs_exactly_once(
    forkserver_ctx, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, ran_file = forkserver_ctx
    old_path = _first_op_starts_the_forkserver(ctx, ran_file)
    shutil.rmtree(os.path.dirname(old_path))
    ctx._long_op_pool.shutdown(wait=True)
    ctx._long_op_pool = _new_long_pool(ctx)
    monkeypatch.setattr(forkserver_health, "forkserver_dead", lambda: False)

    reply = _serve(ctx, {"ran_file": str(ran_file), "tag": "second"}, 2)

    assert reply["result"]["ok"] == "second", reply
    assert _ran(ran_file) == ["first", "second"]
    assert os.path.exists(forkserver_health.forkserver_socket_path())


def test_when_the_rebuild_cannot_help_the_error_names_the_missing_socket_path(
    forkserver_ctx, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, ran_file = forkserver_ctx
    old_path = _first_op_starts_the_forkserver(ctx, ran_file)
    shutil.rmtree(os.path.dirname(old_path))
    monkeypatch.setattr(forkserver_health, "reset_forkserver", lambda: None)

    reply = _serve(ctx, {"ran_file": str(ran_file), "tag": "second"}, 2)

    assert "error" in reply, reply
    assert old_path in json.dumps(reply["error"]), reply
    assert _ran(ran_file) == ["first"]


def test_a_neighbour_failed_by_a_broken_pool_does_not_deadlock_the_retirement() -> None:
    pool = concurrent.futures.ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context("spawn"))
    future = pool.submit(time.sleep, 60)
    deadline = time.monotonic() + 30
    while not future.running() and time.monotonic() < deadline:
        time.sleep(0.02)
    server._reap_after_neighbours(pool, None, [future])
    for proc in list(pool._processes.values()):
        proc.kill()
    assert future.exception(timeout=30) is not None

    closer = threading.Thread(target=pool.shutdown, kwargs={"wait": False}, daemon=True)
    closer.start()
    closer.join(timeout=20)

    assert not closer.is_alive(), "the pool's shutdown lock is still held by its manager thread"


def test_a_live_forkserver_is_never_rebuilt(forkserver_ctx) -> None:
    ctx, ran_file = forkserver_ctx
    _first_op_starts_the_forkserver(ctx, ran_file)
    pool = ctx._long_op_pool

    reply = _serve(ctx, {"ran_file": str(ran_file), "tag": "second"}, 2)

    assert reply["result"]["ok"] == "second", reply
    assert ctx._long_op_pool is pool
