"""Server answers an old-derivation (`_engine_stamp`) token with a typed token-skew reply: never silence, never eviction."""

from __future__ import annotations

import json
import os
import socket
import sys
import threading
import time
from pathlib import Path

import pytest

from coordinator_core.warm import breadcrumb, client, election, idle, lifecycle, server, skew
from coordinator_core.warm.tests.test_server_posix import _FakeVersionState, _ctx, _serve_in_background

HEAD = b"sha:head\n"
STAMP = b"sha:stamp\n"

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="AF_UNIX endpoint")


@pytest.fixture(autouse=True)
def _reset_guards():
    lifecycle.reset_shutdown_guard_for_test()
    idle.reset_idle_clock_for_test()
    yield
    lifecycle.reset_shutdown_guard_for_test()
    idle.reset_idle_clock_for_test()


@pytest.fixture()
def root(monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delenv(skew.HANDOVER_TOKEN_ENV, raising=False)
    base = Path(os.environ[breadcrumb.RUNTIME_BASE_ENV])
    core = base / "coordinator_core"
    core.mkdir(parents=True, exist_ok=True)
    (core / "_engine_stamp").write_bytes(STAMP)
    (core / "_engine_source_head").write_bytes(HEAD)
    return base


def _frame(token: str, *, method: str = "ping", request_id: object = "r1") -> bytes:
    return (json.dumps({"jsonrpc": "2.0", "id": request_id, "method": method, "params": {}, "_engine_token": token}) + "\n").encode()


class _Recorder:
    def __init__(self) -> None:
        self.written: list = []
        self.released = 0
        self.closed = 0
        self.drained = 0
        self.exits: list = []
        self.dispatched = 0

    def dispatch(self, msg, **_kw):
        self.dispatched += 1
        return {"jsonrpc": "2.0", "id": msg["id"], "result": {"ok": True}}


def _serve(rec: _Recorder, raw: bytes, *, legacy: str | None, server_token: str, skewed: bool = True, root: Path | None = None) -> None:
    server._serve_line(
        raw,
        write=lambda data: rec.written.append(json.loads(data)),
        version_state=_FakeVersionState(skewed=skewed),
        server_sha="deadbeef",
        close_listener=lambda: setattr(rec, "closed", rec.closed + 1),
        drain=lambda: setattr(rec, "drained", rec.drained + 1),
        release_in_flight=lambda: setattr(rec, "released", rec.released + 1),
        dispatch=rec.dispatch,
        record_exit=lambda reason, detail=None: rec.exits.append(reason),
        engine_root=root,
        legacy_token=legacy,
        server_token=server_token,
    )


def test_legacy_token_gets_typed_token_skew_without_dispatch_or_eviction() -> None:
    legacy = skew.stamp_token(STAMP)
    live = skew.stamp_token(HEAD)
    rec = _Recorder()

    _serve(rec, _frame(legacy), legacy=legacy, server_token=live, skewed=True)

    (reply,) = rec.written
    assert reply["id"] == "r1"
    assert reply["error"]["code"] == client.ENGINE_TOKEN_SKEW == -32011
    assert reply["error"]["data"] == {
        "client_token": legacy,
        "server_token": live,
        "client_derivation": "_engine_stamp",
        "server_derivation": "_engine_source_head",
        "remedy": skew.TOKEN_SKEW_REMEDY,
    }
    assert rec.dispatched == 0
    assert (rec.closed, rec.drained, rec.exits) == (0, 0, [])
    assert rec.released == 1


def test_stop_probe_with_the_legacy_token_still_takes_the_evict_path(monkeypatch: pytest.MonkeyPatch) -> None:
    legacy = skew.stamp_token(STAMP)
    rec = _Recorder()
    evicted: list = []
    monkeypatch.setattr(skew, "evict_on_skew", lambda **kw: evicted.append(kw["client_token"]))

    _serve(rec, _frame(legacy, method=server._STOP_PROBE_METHOD), legacy=legacy, server_token="live", skewed=True)

    assert evicted == [legacy]
    assert rec.exits == [server.telemetry.EXIT_REASON_SKEW]


def test_a_current_token_is_not_answered_with_token_skew() -> None:
    legacy = skew.stamp_token(STAMP)
    live = skew.stamp_token(HEAD)
    rec = _Recorder()

    _serve(rec, _frame(live), legacy=legacy, server_token=live, skewed=False)

    assert rec.dispatched == 1
    assert "error" not in rec.written[0]


def test_a_tokenless_frame_is_still_untrusted_not_token_skew() -> None:
    rec = _Recorder()
    raw = (json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {}}) + "\n").encode()

    _serve(rec, raw, legacy="abc", server_token="live")

    assert rec.written[0]["error"]["code"] != client.ENGINE_TOKEN_SKEW
    assert rec.dispatched == 0


def test_a_genuinely_skewed_current_token_still_evicts(monkeypatch: pytest.MonkeyPatch) -> None:
    rec = _Recorder()
    evicted: list = []
    monkeypatch.setattr(skew, "evict_on_skew", lambda **kw: evicted.append(kw["client_token"]))

    _serve(rec, _frame("other"), legacy=skew.stamp_token(STAMP), server_token="live", skewed=True)

    assert evicted == ["other"]


def test_no_alias_when_there_is_no_distinguishable_legacy_token(root: Path) -> None:
    assert server._bind_token_skew_alias(root, None, "live", "501") is None
    assert server._bind_token_skew_alias(root, "live", "live", "501") is None


@posix_only
def test_alias_endpoint_answers_legacy_dial_with_typed_error_under_deadline_and_server_keeps_serving(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    legacy = skew.legacy_stamp_token(root)
    live = skew.compute_client_token(root)
    assert legacy and legacy != live
    monkeypatch.setattr(server._engine_landing, "tree_moved_since_import", lambda _engine_root: False)
    main_path = election.socket_path(live, engine_clone=root)
    main_socket = election.elect_unix_socket(main_path)
    ctx = _ctx(name=str(main_path), engine_root=root, listen_socket=main_socket, endpoint_path=main_path, boot_token=live, legacy_token=legacy)
    monkeypatch.setattr(
        type(ctx),
        "_pool_dispatch",
        lambda self, msg, *, caller=None, isolated=False: {"jsonrpc": "2.0", "id": msg["id"], "result": {"echo": msg["method"]}},
    )
    ctx._start_worker_pool(pool_size=2)
    _serve_in_background(ctx, main_socket)
    alias = server._bind_token_skew_alias(root, legacy, live, "501")
    assert alias is not None
    ctx.token_skew_alias = alias
    alias_path = election.socket_path(legacy, engine_clone=root)

    def dial(path: Path, token: str) -> tuple[dict, float]:
        started = time.monotonic()
        conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        conn.settimeout(client.READ_DEADLINE_SECS)
        try:
            conn.connect(str(path))
            conn.sendall(_frame(token))
            reply = json.loads(conn.makefile("rb").readline())
        finally:
            conn.close()
        return reply, time.monotonic() - started

    try:
        reply, elapsed = dial(alias_path, legacy)
        assert reply["error"]["code"] == client.ENGINE_TOKEN_SKEW
        assert reply["error"]["data"]["client_derivation"] == "_engine_stamp"
        assert reply["error"]["data"]["server_derivation"] == "_engine_source_head"
        assert reply["error"]["data"]["client_token"] == legacy
        assert reply["error"]["data"]["server_token"] == live
        assert elapsed < 1.5

        again, _ = dial(alias_path, legacy)
        assert again["error"]["code"] == client.ENGINE_TOKEN_SKEW

        served, _ = dial(main_path, live)
        assert served["result"] == {"echo": "ping"}

        legacy_on_main, _ = dial(main_path, legacy)
        assert legacy_on_main["error"]["code"] == client.ENGINE_TOKEN_SKEW
        served_after, _ = dial(main_path, live)
        assert served_after["result"] == {"echo": "ping"}
    finally:
        ctx.token_skew_alias.close()
        main_socket.close()

    assert not alias_path.exists()


@posix_only
def test_alias_is_skipped_when_a_live_server_owns_the_legacy_endpoint(root: Path) -> None:
    legacy = skew.legacy_stamp_token(root)
    live = skew.compute_client_token(root)
    path = election.socket_path(legacy, engine_clone=root)
    owner = election.elect_unix_socket(path)
    try:
        assert server._bind_token_skew_alias(root, legacy, live, "501") is None
        assert path.exists()
    finally:
        owner.close()


@posix_only
def test_alias_reclaims_a_stale_socket_file(root: Path) -> None:
    legacy = skew.legacy_stamp_token(root)
    live = skew.compute_client_token(root)
    path = election.socket_path(legacy, engine_clone=root)
    election.ensure_private_dir(path.parent, base=breadcrumb.runtime_base())
    corpse = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    corpse.bind(str(path))
    corpse.close()
    assert path.exists()

    alias = server._bind_token_skew_alias(root, legacy, live, "501")
    try:
        assert alias is not None
    finally:
        if alias is not None:
            alias.close()
    assert not path.exists()


@posix_only
def test_ctx_shutdown_closes_the_alias(root: Path) -> None:
    legacy = skew.legacy_stamp_token(root)
    live = skew.compute_client_token(root)
    alias = server._bind_token_skew_alias(root, legacy, live, "501")
    assert alias is not None
    ctx = _ctx(engine_root=root, boot_token=live, legacy_token=legacy)
    ctx.token_skew_alias = alias

    ctx._ctx_shutdown()

    assert alias.closed()
    assert not election.socket_path(legacy, engine_clone=root).exists()


def test_boot_legacy_token_is_none_for_an_unstamped_root(tmp_path: Path) -> None:
    assert server._boot_legacy_token(tmp_path) is None


def test_boot_legacy_token_matches_the_stamp_derivation(root: Path) -> None:
    assert server._boot_legacy_token(root) == skew.stamp_token(STAMP)


def test_run_guarded_binds_the_alias_with_the_boot_legacy_token() -> None:
    import inspect

    source = inspect.getsource(server._run_guarded)
    assert "legacy_token=_boot_legacy_token(repo_root)" in source
    assert "_bind_token_skew_alias(" in source


def test_alias_serves_one_frame_per_connection_in_a_thread_safe_way(root: Path) -> None:
    pair_a, pair_b = socket.socketpair()
    reply = server._token_skew_reply_for("live")
    pair_b.sendall(_frame("legacy"))
    worker = threading.Thread(target=server._refuse_token_skew, args=(pair_a, reply), daemon=True)
    worker.start()
    pair_b.settimeout(2)
    answer = json.loads(pair_b.makefile("rb").readline())
    worker.join(2)
    pair_b.close()
    assert answer["error"]["code"] == client.ENGINE_TOKEN_SKEW
    assert answer["error"]["data"]["client_token"] == "legacy"
