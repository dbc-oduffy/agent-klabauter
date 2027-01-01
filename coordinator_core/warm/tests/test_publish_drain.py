
from __future__ import annotations

import json
import os
import socket
import sys
import threading
from pathlib import Path

import pytest

from coordinator_core.warm import breadcrumb, election, idle, lifecycle, server

posix_only = pytest.mark.skipif(
    sys.platform == "win32",
    reason="needs a POSIX kernel: the server's AF_UNIX bind/accept path does not exist on Windows",
)


@pytest.fixture(autouse=True)
def _reset_shutdown_guard():
    lifecycle.reset_shutdown_guard_for_test()
    idle.reset_idle_clock_for_test()
    yield
    lifecycle.reset_shutdown_guard_for_test()
    idle.reset_idle_clock_for_test()


@pytest.fixture()
def short_tmp_path():
    base = Path(os.environ[breadcrumb.RUNTIME_BASE_ENV])
    stamp = base / "coordinator_core" / "_engine_stamp"
    stamp.parent.mkdir(parents=True, exist_ok=True)
    stamp.write_text("test-engine-stamp\n", encoding="utf-8")
    (stamp.parent / "_engine_source_head").write_text("test-engine-stamp\n", encoding="utf-8")
    return base


class _FakeVersionState:
    server_sha = "deadbeef"

    def is_skewed(self, client_token: str) -> bool:
        return False

    def is_token_skewed(self, client_token: str) -> bool:
        return self.is_skewed(client_token)


class _FakeListener:
    def __init__(self, results):
        self._results = list(results)
        self.accept_calls = 0

    def accept(self):
        self.accept_calls += 1
        if not self._results:
            raise OSError("listener closed")
        return self._results.pop(0), "peer"


class _FakeConn:
    def close(self):
        pass


def _ctx(**kwargs):
    kwargs.setdefault("name", "/run/u/coordinator/warm/hash/tok.sock")
    kwargs.setdefault("sid", "501")
    kwargs.setdefault("version_state", _FakeVersionState())
    return server._ServerContext(**kwargs)


def test_acceptor_refuses_and_keeps_accepting_after_close_listener(monkeypatch) -> None:
    """A draining acceptor answers every late connection itself and keeps
    going. The old shape closed one and returned, so past
    ACCEPTOR_POOL_SIZE late callers nothing accepted and the rest waited
    in the backlog until exit. Refusals are never enqueued or counted in
    flight, or traffic would extend the drain."""
    refused = []
    monkeypatch.setattr(
        server, "_refuse_while_draining", lambda conn, *, server_sha: refused.append(conn)
    )
    ctx = _ctx()
    ctx.close_listener()
    late = [_FakeConn(), _FakeConn(), _FakeConn()]
    listener = _FakeListener(late)

    ctx._acceptor_loop(listener)

    assert refused == late
    assert listener.accept_calls == len(late) + 1
    assert ctx._queue.qsize() == 0
    assert ctx.in_flight() == 0


def test_a_connection_accepted_as_the_listener_closes_is_counted_before_the_drain(
    monkeypatch,
) -> None:
    """The window between the acceptor's listening check and its enqueue:
    if `close_listener` lands there and the connection is not yet counted,
    the drain reads zero, the server exits, and the request is stranded.
    Admission and the count are one step, so the drain must see it."""
    ctx = _ctx()
    seen = []

    def _wrap(conn):
        ctx.close_listener()
        seen.append(ctx.drain_outstanding())
        return "io"

    monkeypatch.setattr(server, "_wrap_socket", _wrap)

    ctx._acceptor_loop(_FakeListener([_FakeConn()]))

    assert seen == [1]
    assert ctx._queue.get_nowait() == "io"


def test_a_pool_task_outliving_its_connection_still_holds_the_drain(monkeypatch) -> None:
    """The connection thread gives up at `_POOL_RESULT_DEADLINE_SECS` and
    releases its slot, but the worker process is still running the op.
    The drain must wait for the op to settle, not only for the connection:
    exiting kills the worker mid-op via its parent watchdog."""
    import concurrent.futures

    running = concurrent.futures.Future()
    assert running.set_running_or_notify_cancel()

    class _Pool:
        def submit(self, fn, *args):
            return running

    ctx = _ctx()
    monkeypatch.setattr(ctx, "_ensure_dispatch_pool", lambda: _Pool())
    monkeypatch.setattr(server, "_POOL_RESULT_DEADLINE_SECS", 0.01)

    # `ping` is a light op that runs in the guard pool; a heavy read-only op exercises the dispatch pool.
    response = ctx._pool_dispatch({"jsonrpc": "2.0", "id": 1, "method": "records.query", "params": {}})

    assert "error" in response
    assert ctx.in_flight() == 0
    assert ctx.drain_outstanding() == 1
    running.set_result({"jsonrpc": "2.0", "id": 1, "result": "late"})
    assert ctx.drain_outstanding() == 0


def test_every_shutdown_trigger_drains_on_drain_outstanding(monkeypatch) -> None:
    seen = {}
    monkeypatch.setattr(
        lifecycle, "drain_and_exit", lambda **kw: seen.setdefault("skew", kw["in_flight_count"])
    )
    monkeypatch.setattr(
        idle, "demote_if_idle", lambda **kw: seen.setdefault("idle", kw["in_flight_count"])
    )
    monkeypatch.setattr(server.push_cadence, "on_idle_tick", lambda **kw: None)
    monkeypatch.setattr(server.telemetry, "record_worker_pool_depth", lambda **kw: None)
    ctx = _ctx()

    ctx._drain()
    ctx._idle_tick()

    assert seen == {"skew": ctx.drain_outstanding, "idle": ctx.drain_outstanding}


@posix_only
def test_a_skew_eviction_does_not_kill_in_flight_or_late_requests(short_tmp_path, monkeypatch) -> None:
    """A publish, end to end on a real unix socket: one request is
    mid-dispatch when a post-publish request evicts the server on skew.
    The in-flight request must get its REAL answer before the server exits,
    and callers arriving during the drain -- more of them than there are
    acceptor threads -- must each get a prompt ENGINE_SKEW rather than
    waiting in the kernel backlog for the exit.

    The production skew drain runs with only the exit and the context
    teardown faked, so the drain predicate and ordering are the real ones.
    """
    monkeypatch.setenv(breadcrumb.RUNTIME_BASE_ENV, str(short_tmp_path))
    # trap: a temp engine_root reads as a swapped tree, which evicts before dispatch.
    monkeypatch.setattr(server._engine_landing, "tree_moved_since_import", lambda root: False)
    path = short_tmp_path / "svc" / "tok.sock"
    listen_socket = election.elect_unix_socket(path)

    class _PublishedUnder(_FakeVersionState):
        def is_skewed(self, client_token: str) -> bool:
            return client_token == "post-publish"

        def is_token_skewed(self, client_token: str) -> bool:
            return self.is_skewed(client_token)

    release = threading.Event()
    exited = threading.Event()
    dispatch_entered = threading.Event()
    listener_closed = threading.Event()
    answered_before_exit = []

    ctx = _ctx(
        name=str(path),
        engine_root=short_tmp_path,
        listen_socket=listen_socket,
        endpoint_path=path,
        version_state=_PublishedUnder(),
    )

    def _dispatch(self, msg, *, caller=None, isolated=False):
        dispatch_entered.set()
        release.wait(30)
        return {"jsonrpc": "2.0", "id": msg["id"], "result": "served"}

    def _exit(code):
        answered_before_exit.append(ctx.drain_outstanding() == 0)
        exited.set()

    real_close_listener = ctx.close_listener

    def _close_listener():
        real_close_listener()
        listener_closed.set()

    monkeypatch.setattr(ctx, "close_listener", _close_listener)
    monkeypatch.setattr(type(ctx), "_pool_dispatch", _dispatch)
    real_drain_and_exit = lifecycle.drain_and_exit
    monkeypatch.setattr(
        lifecycle,
        "drain_and_exit",
        lambda **kw: real_drain_and_exit(**{**kw, "ctx_shutdown": lambda: None, "exit_fn": _exit}),
    )
    ctx._start_worker_pool(pool_size=2)
    threading.Thread(
        target=lambda: ctx._start_acceptor_pool(listen_socket, pool_size=1), daemon=True
    ).start()

    def _send(token, request_id):
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        client.settimeout(30)
        client.connect(str(path))
        frame = {"jsonrpc": "2.0", "id": request_id, "method": "records.query", "params": {}, "_engine_token": token}
        client.sendall((json.dumps(frame) + "\n").encode("utf-8"))
        return client

    def _read(client):
        try:
            return json.loads(client.makefile("rb").readline())
        finally:
            client.close()

    try:
        in_flight = _send("pre-publish", "in-flight")
        assert dispatch_entered.wait(30), "the in-flight request never reached dispatch"

        evicting = _read(_send("post-publish", "evicting"))
        assert listener_closed.wait(30), "the eviction never closed the listener"
        late = [_read(_send("post-publish", f"late-{i}")) for i in range(3)]

        assert not exited.is_set(), "the server exited with a request still in flight"
        release.set()
        in_flight_response = _read(in_flight)
        assert exited.wait(30)
    finally:
        release.set()
        listen_socket.close()

    assert evicting["error"]["code"] == server.skew.ENGINE_SKEW
    assert [r["error"]["code"] for r in late] == [server.skew.ENGINE_SKEW] * 3
    assert [r["id"] for r in late] == ["late-0", "late-1", "late-2"]
    assert in_flight_response == {"jsonrpc": "2.0", "id": "in-flight", "result": "served"}
    assert answered_before_exit == [True]


class _StopVersionState(_FakeVersionState):
    def is_skewed(self, client_token: str) -> bool:
        return client_token != "current"

    def is_token_skewed(self, client_token: str) -> bool:
        return self.is_skewed(client_token)


def _serve_in_swap_window(monkeypatch, method: str, token: str):
    monkeypatch.setattr(server._engine_landing, "swap_in_progress", lambda root: True)
    written, events = [], []
    server._serve_line(
        (json.dumps({"jsonrpc": "2.0", "id": "x", "method": method, "params": {}, "_engine_token": token}) + "\n").encode(),
        write=written.append,
        version_state=_StopVersionState(),
        server_sha="deadbeef",
        close_listener=lambda: events.append("close"),
        drain=lambda: events.append("drain"),
        release_in_flight=lambda: events.append("release"),
        record_exit=lambda reason, detail=None: events.append("exit-record"),
        engine_root=Path("."),
    )
    return written, events


def test_stop_ask_inside_a_swap_window_evicts_and_drains(monkeypatch) -> None:
    written, events = _serve_in_swap_window(monkeypatch, "engine.stop_probe", "warm-engine-stop-requested-0000")
    assert len(written) == 1
    assert "close" in events and "drain" in events and "exit-record" in events


def test_other_traffic_inside_a_swap_window_is_still_refused_without_eviction(monkeypatch) -> None:
    written, events = _serve_in_swap_window(monkeypatch, "ping", "post-publish")
    assert len(written) == 1
    assert json.loads(written[0])["error"]["code"] == server.skew.ENGINE_SKEW
    assert events == ["release"]
