"""Tests for `coordinator_core.warm.front_door` -- the fixed-port election,
platform-correct exclusivity, and foreign-holder detection (AC3, AC4, AC4a).

Spec backlink: docs/plans/2026-08-25-the-bash-guard-stops-paying-for-a-process.md
§ C2. Mirrors `coordinator_core.warm.tests.test_supervisor`'s own conventions:
`tmp_path` as `engine_root`, `skew.write_engine_stamp` to make a tree pass
`is_engine_root`, and an injectable `opener`/`probe_opener` seam for the
health-probe discrimination rather than standing up real HTTP servers for
every branch.

AC11 discipline: the one test that runs a real thread-backed HTTP server
records any exception the handler thread raises and asserts on the record,
so a racing failure inside the thread cannot be buried the way
`PytestUnhandledThreadExceptionWarning` buries an unasserted one.
"""

from __future__ import annotations

import errno as errno_module
import json
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, List

import pytest

from coordinator_core.warm import breadcrumb, front_door, skew, supervisor

pytestmark = pytest.mark.complete

pytestmark_win = pytest.mark.skipif(sys.platform != "win32", reason="SO_EXCLUSIVEADDRUSE is Windows-only")


def _stamped(tmp_path: Path) -> Path:
    skew.write_engine_stamp(tmp_path, "sha-front-door-test")
    return tmp_path


# ---------------------------------------------------------------------------
# door_protocol_version / door_health_payload / is_own_door_health_payload
# ---------------------------------------------------------------------------


def test_door_protocol_version_is_the_module_constant() -> None:
    assert front_door.door_protocol_version() == front_door.DOOR_PROTOCOL_VERSION
    assert isinstance(front_door.door_protocol_version(), int)


def test_door_health_payload_carries_the_version_under_the_named_key() -> None:
    payload = front_door.door_health_payload()
    assert payload[front_door.DOOR_PROTOCOL_VERSION_KEY] == front_door.door_protocol_version()


def test_is_own_door_health_payload_true_for_the_real_shape() -> None:
    assert front_door.is_own_door_health_payload(front_door.door_health_payload()) is True


def test_is_own_door_health_payload_true_for_a_different_int_version() -> None:
    # A successor generation with a bumped version must still be recognized
    # as an existing front door -- see the function's own docstring.
    assert front_door.is_own_door_health_payload({front_door.DOOR_PROTOCOL_VERSION_KEY: 999}) is True


@pytest.mark.parametrize(
    "payload",
    [
        None,
        [],
        "a string",
        {},
        {front_door.DOOR_PROTOCOL_VERSION_KEY: "not-an-int"},
        {front_door.DOOR_PROTOCOL_VERSION_KEY: None},
        {"some_other_key": 1},
    ],
)
def test_is_own_door_health_payload_false_for_unrecognized_shapes(payload) -> None:
    assert front_door.is_own_door_health_payload(payload) is False


# ---------------------------------------------------------------------------
# probe_existing_holder -- injectable-opener branches
# ---------------------------------------------------------------------------


def test_probe_existing_holder_returns_payload_when_recognized() -> None:
    body = json.dumps(front_door.door_health_payload()).encode("utf-8")

    class _Resp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *exc) -> bool:
            return False

        def read(self) -> bytes:
            return body

    result = front_door.probe_existing_holder(1, opener=lambda url, timeout: _Resp())
    assert result == front_door.door_health_payload()


def test_probe_existing_holder_none_on_non_2xx_status() -> None:
    class _Resp:
        status = 500

        def __enter__(self):
            return self

        def __exit__(self, *exc) -> bool:
            return False

        def read(self):
            return b"{}"

    assert front_door.probe_existing_holder(1, opener=lambda url, timeout: _Resp()) is None


def test_probe_existing_holder_none_on_malformed_json() -> None:
    class _Resp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *exc) -> bool:
            return False

        def read(self):
            return b"not json{{{"

    assert front_door.probe_existing_holder(1, opener=lambda url, timeout: _Resp()) is None


def test_probe_existing_holder_none_on_body_missing_marker() -> None:
    class _Resp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *exc) -> bool:
            return False

        def read(self):
            return b'{"unrelated": true}'

    assert front_door.probe_existing_holder(1, opener=lambda url, timeout: _Resp()) is None


def test_probe_existing_holder_none_on_opener_exception() -> None:
    def _raise(url, timeout):
        raise OSError("boom")

    assert front_door.probe_existing_holder(1, opener=_raise) is None


def test_probe_existing_holder_none_on_connection_refused_real_socket() -> None:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    assert front_door.probe_existing_holder(port, timeout=0.5) is None


class _DoorHealthHandler(BaseHTTPRequestHandler):
    """A minimal real HTTP server answering exactly the shape
    `front_door.door_health_payload()` publishes -- exercises
    `probe_existing_holder` end to end against a real socket, not only an
    injected opener."""

    def log_message(self, format, *args):  # noqa: A002
        pass

    def do_GET(self) -> None:  # noqa: N802
        from coordinator_core.warm.supervisor import HEALTH_PATH

        if self.path == HEALTH_PATH:
            body = json.dumps(front_door.door_health_payload()).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()


def test_probe_existing_holder_true_against_a_real_door_health_server() -> None:
    errors: List[BaseException] = []
    httpd = HTTPServer(("127.0.0.1", 0), _DoorHealthHandler)
    port = httpd.server_address[1]

    def _serve() -> None:
        try:
            httpd.serve_forever(poll_interval=0.05)
        except BaseException as exc:  # noqa: BLE001 -- AC11: record, never bury
            errors.append(exc)

    thread = threading.Thread(target=_serve, daemon=True)
    thread.start()
    try:
        result = front_door.probe_existing_holder(port, timeout=2.0)
        assert result == front_door.door_health_payload()
    finally:
        httpd.shutdown()
        thread.join(timeout=5)
    assert errors == []


# ---------------------------------------------------------------------------
# elect_front_door -- UnstampedRootYield gate
# ---------------------------------------------------------------------------


def test_elect_front_door_yields_on_unstamped_root_before_touching_a_socket(tmp_path: Path) -> None:
    with pytest.raises(front_door.UnstampedRootYield) as excinfo:
        front_door.elect_front_door(engine_root=tmp_path, port=0)
    assert excinfo.value.engine_root == tmp_path

    # Prove no socket was left bound/leaked by the yield: a fresh bind to an
    # OS-assigned port must succeed cleanly (the yield never allocated one).
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.bind(("127.0.0.1", 0))
    finally:
        probe.close()


def test_elect_front_door_yield_gate_fires_before_any_bind_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _raise(*a, **kw):
        raise AssertionError("bind attempted despite an unstamped root")

    monkeypatch.setattr(front_door.socket, "socket", _raise)
    with pytest.raises(front_door.UnstampedRootYield):
        front_door.elect_front_door(engine_root=tmp_path, port=0)


# ---------------------------------------------------------------------------
# elect_front_door -- winning the bind
# ---------------------------------------------------------------------------


def test_elect_front_door_wins_and_returns_a_bound_listening_socket(tmp_path: Path) -> None:
    root = _stamped(tmp_path)
    sock = front_door.elect_front_door(engine_root=root, port=0)
    try:
        assert sock.getsockname()[0] == front_door.bind_host()
        assert sock.getsockname()[1] != 0
        # `listen()` was called -- a connect attempt must succeed, not refuse.
        client = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            client.settimeout(2.0)
            client.connect(sock.getsockname())
        finally:
            client.close()
    finally:
        sock.close()


@pytestmark_win
def test_elect_front_door_sets_so_exclusiveaddruse_on_windows(tmp_path: Path) -> None:
    root = _stamped(tmp_path)
    sock = front_door.elect_front_door(engine_root=root, port=0)
    try:
        value = sock.getsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE)
        assert value != 0
    finally:
        sock.close()


def test_elect_front_door_sets_so_reuseaddr_on_posix_only(tmp_path: Path) -> None:
    root = _stamped(tmp_path)
    sock = front_door.elect_front_door(engine_root=root, port=0)
    try:
        value = sock.getsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR)
        assert (value == 0) if sys.platform == "win32" else (value != 0)
    finally:
        sock.close()


def test_a_new_door_takes_the_port_at_once_after_the_old_one_closed_its_connections(tmp_path: Path) -> None:
    root = _stamped(tmp_path)
    old = front_door.elect_front_door(engine_root=root, port=0)
    port = old.getsockname()[1]
    client = socket.create_connection((front_door.bind_host(), port), timeout=2.0)
    served, _ = old.accept()
    served.close()
    assert client.recv(1) == b""
    client.close()
    old.close()
    new = front_door.elect_front_door(engine_root=root, port=port, probe_timeout=0.5)
    try:
        assert new.getsockname()[1] == port
        with pytest.raises(front_door.ForeignHolderError):
            front_door.elect_front_door(engine_root=root, port=port, probe_timeout=0.2)
    finally:
        new.close()


@pytest.mark.skipif(sys.platform == "win32", reason="Windows binds 127.0.0.1 beside a listener on 0.0.0.0")
def test_a_wildcard_listener_is_still_a_foreign_holder(tmp_path: Path) -> None:
    root = _stamped(tmp_path)
    holder = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    holder.bind(("0.0.0.0", 0))
    holder.listen(8)
    try:
        with pytest.raises(front_door.ForeignHolderError):
            front_door.elect_front_door(engine_root=root, port=holder.getsockname()[1], probe_timeout=0.2)
    finally:
        holder.close()


# ---------------------------------------------------------------------------
# elect_front_door -- EADDRINUSE discrimination (AC4, absorbing AC16)
# ---------------------------------------------------------------------------


def test_elect_front_door_loses_to_a_recognized_holder(tmp_path: Path) -> None:
    root = _stamped(tmp_path)
    winner = front_door.elect_front_door(engine_root=root, port=0)
    port = winner.getsockname()[1]
    try:
        with pytest.raises(front_door.ElectionLost) as excinfo:
            front_door.elect_front_door(
                engine_root=root,
                port=port,
                probe_opener=lambda url, timeout: _fake_resp(front_door.door_health_payload()),
            )
        assert excinfo.value.port == port
    finally:
        winner.close()


def test_elect_front_door_reports_a_foreign_holder_distinctly(tmp_path: Path) -> None:
    root = _stamped(tmp_path)
    winner = front_door.elect_front_door(engine_root=root, port=0)
    port = winner.getsockname()[1]
    try:
        with pytest.raises(front_door.ForeignHolderError) as excinfo:
            front_door.elect_front_door(
                engine_root=root,
                port=port,
                probe_opener=lambda url, timeout: _fake_resp({"unrelated": True}),
            )
        assert excinfo.value.port == port
    finally:
        winner.close()


def test_elect_front_door_reports_a_foreign_holder_when_probe_gets_no_answer(tmp_path: Path) -> None:
    root = _stamped(tmp_path)
    winner = front_door.elect_front_door(engine_root=root, port=0)
    port = winner.getsockname()[1]

    def _raise(url, timeout):
        raise OSError("connection refused")

    try:
        with pytest.raises(front_door.ForeignHolderError):
            front_door.elect_front_door(engine_root=root, port=port, probe_opener=_raise)
    finally:
        winner.close()


def test_election_lost_and_foreign_holder_are_distinct_exception_types() -> None:
    # AC4: "never a silent no-listener and never mistaken for a lost election" --
    # pinned structurally: neither is a subclass of the other.
    assert not issubclass(front_door.ForeignHolderError, front_door.ElectionLost)
    assert not issubclass(front_door.ElectionLost, front_door.ForeignHolderError)
    assert issubclass(front_door.ElectionLost, front_door.FrontDoorError)
    assert issubclass(front_door.ForeignHolderError, front_door.FrontDoorError)
    assert issubclass(front_door.UnstampedRootYield, front_door.FrontDoorError)


def test_elect_front_door_reraises_unrelated_bind_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _stamped(tmp_path)

    class _Sock:
        def setsockopt(self, *a, **kw):
            pass

        def bind(self, addr):
            raise OSError(errno_module.EACCES, "permission denied")

        def close(self):
            pass

    monkeypatch.setattr(front_door.socket, "socket", lambda *a, **kw: _Sock())
    with pytest.raises(OSError) as excinfo:
        front_door.elect_front_door(engine_root=root, port=1)
    assert excinfo.value.errno == errno_module.EACCES


def _fake_resp(payload: dict):
    body = json.dumps(payload).encode("utf-8")

    class _Resp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *exc) -> bool:
            return False

        def read(self) -> bytes:
            return body

    return _Resp()


# ---------------------------------------------------------------------------
# _is_addr_in_use
# ---------------------------------------------------------------------------


def test_is_addr_in_use_true_on_posix_errno() -> None:
    exc = OSError(errno_module.EADDRINUSE, "address in use")
    assert front_door._is_addr_in_use(exc) is True


def test_is_addr_in_use_true_on_windows_winerror() -> None:
    exc = OSError()
    exc.winerror = 10048  # type: ignore[attr-defined]
    assert front_door._is_addr_in_use(exc) is True


def test_is_addr_in_use_false_on_unrelated_error() -> None:
    exc = OSError(errno_module.EACCES, "permission denied")
    assert front_door._is_addr_in_use(exc) is False


# ---------------------------------------------------------------------------
# FIXED_PORT
# ---------------------------------------------------------------------------


def test_fixed_port_is_a_stable_named_integer() -> None:
    # Must agree with DoE's own forwarder (coordinator/hooks/http_hook_forwarder.py
    # FIXED_PORT) -- see module docstring. Pinned as a regression guard: changing
    # this value silently is a cross-repo breaking change, not a local refactor.
    assert front_door.FIXED_PORT == 47623


# ---------------------------------------------------------------------------
# C3 -- discovery_path / write_discovery / read_discovery / unlink_discovery
#
# Mirrors `test_supervisor.py`'s own conventions for the sibling `supervisor`
# module's discovery record, adapted for this module's own filename and its
# extra `door_protocol_version` field (AC4a).
# ---------------------------------------------------------------------------


def test_discovery_path_lives_under_svc_dir_distinct_from_supervisors(tmp_path: Path) -> None:
    from coordinator_core.warm import breadcrumb, supervisor

    path = front_door.discovery_path(tmp_path)
    assert path.parent == breadcrumb.svc_dir(tmp_path)
    assert path.name == front_door.DISCOVERY_FILENAME
    assert path != supervisor.discovery_path(tmp_path)


def test_read_discovery_missing_returns_none_front_door(tmp_path: Path) -> None:
    assert front_door.read_discovery(tmp_path) is None


def test_write_then_read_roundtrips_front_door(tmp_path: Path) -> None:
    front_door.write_discovery(
        port=8934, pid=4242, stable_pid_start_epoch=1234567890, engine_sha="deadbeef", engine_root=tmp_path
    )
    record = front_door.read_discovery(tmp_path)
    assert record is not None
    assert record["port"] == 8934
    assert record["pid"] == 4242
    assert record["stable_pid_start_epoch"] == 1234567890
    assert record["engine_sha"] == "deadbeef"
    assert record["health_path"] == front_door.HEALTH_PATH
    assert record[front_door.DOOR_PROTOCOL_VERSION_KEY] == front_door.door_protocol_version()
    assert isinstance(record["started_at"], str)

    on_disk = json.loads(front_door.discovery_path(tmp_path).read_text(encoding="utf-8"))
    assert on_disk == record


def test_read_discovery_corrupt_json_returns_none_front_door(tmp_path: Path) -> None:
    path = front_door.discovery_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("not json{{{", encoding="utf-8")
    assert front_door.read_discovery(tmp_path) is None


def test_read_discovery_non_object_json_returns_none_front_door(tmp_path: Path) -> None:
    path = front_door.discovery_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("[1, 2, 3]", encoding="utf-8")
    assert front_door.read_discovery(tmp_path) is None


def test_unlink_discovery_removes_file_front_door(tmp_path: Path) -> None:
    front_door.write_discovery(
        port=1, pid=1, stable_pid_start_epoch=1, engine_sha=None, engine_root=tmp_path
    )
    assert front_door.discovery_path(tmp_path).exists()
    front_door.unlink_discovery(tmp_path)
    assert not front_door.discovery_path(tmp_path).exists()


def test_unlink_discovery_missing_is_a_noop_front_door(tmp_path: Path) -> None:
    front_door.unlink_discovery(tmp_path)  # must not raise


# ---------------------------------------------------------------------------
# C3 -- discovery_is_live (AC13: a stale record from a dead front door reads
# dead via stable_pid_alive)
# ---------------------------------------------------------------------------


def test_discovery_is_live_true_when_pid_alive_front_door(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(front_door, "stable_pid_alive", lambda pid, stored_start_epoch="": True)
    assert front_door.discovery_is_live({"pid": 999, "stable_pid_start_epoch": 111}) is True


def test_discovery_is_live_false_when_pid_dead_front_door(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(front_door, "stable_pid_alive", lambda pid, stored_start_epoch="": False)
    assert front_door.discovery_is_live({"pid": 999, "stable_pid_start_epoch": 111}) is False


def test_discovery_is_live_false_on_missing_pid_front_door() -> None:
    assert front_door.discovery_is_live({}) is False


def test_discovery_is_live_false_on_stable_pid_alive_exception_front_door(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _raise(pid, stored_start_epoch: str = ""):
        raise RuntimeError("psutil is not installed")

    monkeypatch.setattr(front_door, "stable_pid_alive", _raise)
    assert front_door.discovery_is_live({"pid": 999, "stable_pid_start_epoch": 111}) is False


# ---------------------------------------------------------------------------
# C3 -- should_spawn
# ---------------------------------------------------------------------------


def test_should_spawn_true_when_no_discovery_front_door(tmp_path: Path) -> None:
    assert front_door.should_spawn(tmp_path) is True


def _write_started_at_front_door(tmp_path: Path, *, pid: int, stable_epoch: int, started_at: str) -> None:
    path = front_door.discovery_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "port": 1,
        "pid": pid,
        "stable_pid_start_epoch": stable_epoch,
        "engine_sha": "x",
        "started_at": started_at,
        "health_path": front_door.HEALTH_PATH,
        front_door.DOOR_PROTOCOL_VERSION_KEY: front_door.door_protocol_version(),
    }
    path.write_text(json.dumps(record), encoding="utf-8")


def test_should_spawn_false_when_young_and_alive_front_door(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 2_000_000_000.0
    started_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 0.5))
    _write_started_at_front_door(tmp_path, pid=999, stable_epoch=111, started_at=started_at)
    monkeypatch.setattr(breadcrumb, "stable_pid_alive", lambda pid, stored_start_epoch="": True)
    assert front_door.should_spawn(tmp_path, now=now) is False


def test_should_spawn_true_when_young_but_dead_front_door(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 2_000_000_000.0
    started_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 0.5))
    _write_started_at_front_door(tmp_path, pid=999, stable_epoch=111, started_at=started_at)
    monkeypatch.setattr(front_door, "stable_pid_alive", lambda pid, stored_start_epoch="": False)
    assert front_door.should_spawn(tmp_path, now=now) is True


def test_should_spawn_true_when_debounce_window_elapsed_front_door(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 2_000_000_000.0
    started_at = time.strftime(
        "%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - front_door.SPAWN_DEBOUNCE_SECS - 1)
    )
    _write_started_at_front_door(tmp_path, pid=999, stable_epoch=111, started_at=started_at)
    monkeypatch.setattr(front_door, "stable_pid_alive", lambda pid, stored_start_epoch="": True)
    assert front_door.should_spawn(tmp_path, now=now) is True


# ---------------------------------------------------------------------------
# C3 -- listener_url
# ---------------------------------------------------------------------------


def test_listener_url_builds_from_record_port() -> None:
    url = front_door.listener_url({"port": 8934})
    assert url == f"http://{front_door.bind_host()}:8934"


def test_listener_url_none_on_malformed_port() -> None:
    assert front_door.listener_url({"port": "not-an-int"}) is None
    assert front_door.listener_url({}) is None


# ---------------------------------------------------------------------------
# C3 -- ensure_front_door -- the narrow, generation-aware, fail-open entry
# point (AC4a, AC10)
# ---------------------------------------------------------------------------


def test_ensure_front_door_returns_url_when_live_and_recognized(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _stamped(tmp_path)
    front_door.write_discovery(
        port=8934, pid=999, stable_pid_start_epoch=111, engine_sha="x", engine_root=root
    )
    monkeypatch.setattr(front_door, "discovery_is_live", lambda record: True)
    monkeypatch.setattr(
        front_door,
        "probe_existing_holder",
        lambda port, timeout=front_door.PROBE_TIMEOUT_SECS, opener=None: front_door.door_health_payload(),
    )
    spawned = []
    monkeypatch.setattr(front_door, "spawn_detached", lambda *a, **kw: spawned.append(a) or True)

    assert front_door.ensure_front_door(root) == f"http://{front_door.bind_host()}:8934"
    assert spawned == []


def test_ensure_front_door_spawns_and_returns_none_when_no_discovery(
    tmp_path: Path,
) -> None:
    root = _stamped(tmp_path)
    spawned = []
    with _patched(front_door, "spawn_detached", lambda *a, **kw: spawned.append(a) or True):
        assert front_door.ensure_front_door(root) is None
    assert len(spawned) == 1


def test_ensure_front_door_spawns_when_discovery_is_dead(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _stamped(tmp_path)
    front_door.write_discovery(
        port=8934, pid=999, stable_pid_start_epoch=111, engine_sha="x", engine_root=root
    )
    monkeypatch.setattr(front_door, "discovery_is_live", lambda record: False)
    spawned = []
    monkeypatch.setattr(front_door, "spawn_detached", lambda *a, **kw: spawned.append(a) or True)

    assert front_door.ensure_front_door(root) is None
    assert len(spawned) == 1


def test_ensure_front_door_none_and_no_spawn_when_recent_boot_already_vouched_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _stamped(tmp_path)
    front_door.write_discovery(
        port=8934, pid=999, stable_pid_start_epoch=111, engine_sha="x", engine_root=root
    )
    # Alive but not (yet) confirmed by the health probe -- young enough that
    # `should_spawn` must not fire a second spawn.
    monkeypatch.setattr(breadcrumb, "stable_pid_alive", lambda pid, stored_start_epoch="": True)
    monkeypatch.setattr(front_door, "discovery_is_live", lambda record: True)
    monkeypatch.setattr(
        front_door,
        "probe_existing_holder",
        lambda port, timeout=front_door.PROBE_TIMEOUT_SECS, opener=None: None,
    )
    monkeypatch.setattr(breadcrumb, "stable_pid_alive", lambda pid, stored_start_epoch="": True)
    spawned = []
    monkeypatch.setattr(front_door, "spawn_detached", lambda *a, **kw: spawned.append(a) or True)

    assert front_door.ensure_front_door(root) is None
    assert spawned == []


def test_ensure_front_door_falls_through_to_spawn_branch_on_lower_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A record naming a LOWER door_protocol_version than this call's own is
    # not treated as live -- generation-aware, AC4a. It falls through to the
    # should_spawn branch exactly as a dead record would (which, since the
    # record IS live and young, still debounces the actual spawn -- the
    # version check and the spawn debounce are independent, exactly as
    # `supervisor`'s own should_spawn debounce is independent of what made a
    # record "unusable" to its caller).
    root = _stamped(tmp_path)
    front_door.write_discovery(
        port=8934, pid=999, stable_pid_start_epoch=111, engine_sha="x", engine_root=root
    )
    record = front_door.read_discovery(root)
    record[front_door.DOOR_PROTOCOL_VERSION_KEY] = front_door.door_protocol_version() - 1
    front_door.discovery_path(root).write_text(json.dumps(record), encoding="utf-8")

    monkeypatch.setattr(breadcrumb, "stable_pid_alive", lambda pid, stored_start_epoch="": True)
    monkeypatch.setattr(front_door, "discovery_is_live", lambda rec: True)
    probed = []
    monkeypatch.setattr(
        front_door,
        "probe_existing_holder",
        lambda *a, **kw: probed.append(a) or front_door.door_health_payload(),
    )
    monkeypatch.setattr(breadcrumb, "stable_pid_alive", lambda pid, stored_start_epoch="": True)
    spawned = []
    monkeypatch.setattr(front_door, "spawn_detached", lambda *a, **kw: spawned.append(a) or True)

    assert front_door.ensure_front_door(root) is None
    assert probed == []  # never even reached the probe -- lower generation short-circuits first
    assert spawned == []  # a live, young record still debounces the spawn regardless of version


def test_ensure_front_door_refuses_an_unstamped_root_before_touching_anything(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _raise(*a, **kw):
        raise AssertionError("gate did not fire before this primitive")

    monkeypatch.setattr(front_door, "read_discovery", _raise)
    monkeypatch.setattr(front_door, "should_spawn", _raise)
    spawned = []
    monkeypatch.setattr(front_door, "spawn_detached", lambda *a, **kw: spawned.append(a) or True)

    assert front_door.ensure_front_door(tmp_path) is None
    assert spawned == []


def test_ensure_front_door_never_raises_even_if_a_primitive_blows_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _stamped(tmp_path)

    def _raise(*a, **kw):
        raise RuntimeError("boom")

    monkeypatch.setattr(front_door, "read_discovery", _raise)
    assert front_door.ensure_front_door(root) is None


class _patched:
    """Minimal `monkeypatch.setattr` scoped to a `with` block, for a test
    that has no `monkeypatch` fixture parameter of its own."""

    def __init__(self, target: Any, name: str, value: Any) -> None:
        self._target = target
        self._name = name
        self._value = value
        self._missing = object()

    def __enter__(self) -> None:
        self._orig = getattr(self._target, self._name, self._missing)
        setattr(self._target, self._name, self._value)

    def __exit__(self, *exc: Any) -> None:
        if self._orig is self._missing:
            delattr(self._target, self._name)
        else:
            setattr(self._target, self._name, self._orig)


# ---------------------------------------------------------------------------
# C3 -- main() -- election loss / unstamped yield are quiet no-ops, never a
# crash; a real win publishes discovery and answers /health
# ---------------------------------------------------------------------------


def test_main_exits_zero_and_untouched_when_election_lost_front_door(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _stamped(tmp_path)
    monkeypatch.setattr(front_door, "current_engine_clone", lambda: root)

    def _lose(*, engine_root):
        raise front_door.ElectionLost(front_door.FIXED_PORT)

    monkeypatch.setattr(front_door, "elect_front_door", _lose)
    written = []
    monkeypatch.setattr(front_door, "write_discovery", lambda **kw: written.append(kw))

    assert front_door.main() == 0
    assert written == []
    assert front_door.read_discovery(root) is None


def test_main_exits_zero_and_untouched_when_root_unstamped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(front_door, "current_engine_clone", lambda: tmp_path)

    def _yield(*, engine_root):
        raise front_door.UnstampedRootYield(engine_root)

    monkeypatch.setattr(front_door, "elect_front_door", _yield)
    written = []
    monkeypatch.setattr(front_door, "write_discovery", lambda **kw: written.append(kw))

    assert front_door.main() == 0
    assert written == []


def test_main_returns_nonzero_and_surfaces_a_foreign_holder_loudly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _stamped(tmp_path)
    monkeypatch.setattr(front_door, "current_engine_clone", lambda: root)

    def _foreign(*, engine_root):
        raise front_door.ForeignHolderError(front_door.FIXED_PORT, detail="squatter")

    monkeypatch.setattr(front_door, "elect_front_door", _foreign)
    monkeypatch.setattr(front_door, "ELECTION_RETRY_SECS", 0.0)
    written = []
    monkeypatch.setattr(front_door, "write_discovery", lambda **kw: written.append(kw))

    assert front_door.main() == 1
    assert written == []
    assert "squatter" in (root / "state" / "housekeeping-failures.log").read_text(encoding="utf-8")


def test_a_new_door_waits_for_a_port_the_old_door_just_gave_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _stamped(tmp_path)
    old = socket.socket()
    old.bind(("127.0.0.1", 0))
    old.listen()
    port = old.getsockname()[1]
    real_elect = front_door.elect_front_door
    asked = []

    def _elect(*, engine_root):
        asked.append(1)
        if len(asked) == 2:
            old.close()
        return real_elect(engine_root=engine_root, port=port, probe_timeout=0.2)

    monkeypatch.setattr(front_door, "elect_front_door", _elect)
    monkeypatch.setattr(front_door, "ELECTION_RETRY_INTERVAL_SECS", 0.01)

    sock = front_door._elect_with_retry(root)
    try:
        assert sock.getsockname()[1] == port
        assert len(asked) == 2
    finally:
        sock.close()


def test_main_wins_serves_health_and_tears_down_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End-to-end: `main()` adopts a real (ephemeral-port) elected socket,
    publishes discovery, and answers a real `GET <HEALTH_PATH>`. Teardown is
    driven directly through `ctx.close_listener()` (NOT `ctx.stop()` --
    `stop()`'s default `exit_fn` is the real `os._exit`, which would kill
    this test process; `_FrontDoorContext.stop`'s wiring into `lifecycle.
    begin_shutdown` is exercised separately, with an injected `exit_fn`, in
    `test_front_door_context_stop_wires_lifecycle_begin_shutdown` below).
    `main`'s own `finally: ctx.ctx_shutdown()` is what unlinks discovery once
    `serve_forever()` returns from the `close_listener()` call (AC13's
    teardown half)."""
    root = _stamped(tmp_path)
    monkeypatch.setattr(front_door, "current_engine_clone", lambda: root)

    real_elect = front_door.elect_front_door
    monkeypatch.setattr(
        front_door, "elect_front_door", lambda *, engine_root: real_elect(engine_root=engine_root, port=0)
    )
    monkeypatch.setattr(front_door.skew, "compute_client_token", lambda root: "sha-main-e2e")

    errors: List[BaseException] = []
    ctx_holder: List[front_door._FrontDoorContext] = []
    real_ctx_cls = front_door._FrontDoorContext

    class _CapturingContext(real_ctx_cls):
        def __init__(self, *a, **kw) -> None:
            super().__init__(*a, **kw)
            ctx_holder.append(self)

    monkeypatch.setattr(front_door, "_FrontDoorContext", _CapturingContext)

    def _run() -> None:
        try:
            front_door.main()
        except BaseException as exc:  # noqa: BLE001 -- AC11: record, never bury
            errors.append(exc)

    thread = threading.Thread(target=_run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 5.0
        while not ctx_holder and time.monotonic() < deadline:
            time.sleep(0.02)
        assert ctx_holder, "main() never constructed its server context"
        ctx = ctx_holder[0]

        while ctx.httpd.server_address[1] == 0 and time.monotonic() < deadline:
            time.sleep(0.01)
        port = ctx.httpd.server_address[1]

        # Discovery must be published before the server answers -- poll for it.
        record = None
        while record is None and time.monotonic() < deadline:
            record = front_door.read_discovery(root)
            if record is None:
                time.sleep(0.02)
        assert record is not None
        assert record["port"] == port
        assert record[front_door.DOOR_PROTOCOL_VERSION_KEY] == front_door.door_protocol_version()

        import urllib.request

        with urllib.request.urlopen(
            f"http://{front_door.bind_host()}:{port}{front_door.HEALTH_PATH}", timeout=2.0
        ) as resp:
            assert 200 <= resp.status < 300
            body = json.loads(resp.read().decode("utf-8"))
        assert body == front_door.door_health_payload()

        ctx.close_listener()
        thread.join(timeout=5)
        assert not thread.is_alive()
        assert front_door.read_discovery(root) is None
    finally:
        if thread.is_alive():
            ctx = ctx_holder[0] if ctx_holder else None
            if ctx is not None:
                ctx.close_listener()
            thread.join(timeout=5)
    assert errors == []


# ---------------------------------------------------------------------------
# C6 -- floor_violation / _assert_floor_once (AC8)
# ---------------------------------------------------------------------------


def test_floor_violation_none_when_marker_present(tmp_path: Path) -> None:
    probe = tmp_path / front_door.FLOOR_PROBE_RELATIVE_PATH
    probe.parent.mkdir(parents=True, exist_ok=True)
    probe.write_text(f"def {front_door.FLOOR_PROBE_MARKER}(): pass\n", encoding="utf-8")
    assert front_door.floor_violation(tmp_path) is None


def test_floor_violation_message_when_marker_absent(tmp_path: Path) -> None:
    probe = tmp_path / front_door.FLOOR_PROBE_RELATIVE_PATH
    probe.parent.mkdir(parents=True, exist_ok=True)
    probe.write_text("# an older, pre-fix front_door.py\n", encoding="utf-8")
    message = front_door.floor_violation(tmp_path)
    assert message is not None
    assert front_door.FLOOR_PROBE_MARKER in message


def test_floor_violation_message_when_probe_file_missing(tmp_path: Path) -> None:
    message = front_door.floor_violation(tmp_path)
    assert message is not None
    assert str(tmp_path) in message


def test_floor_violation_message_not_keyed_on_a_commit_sha(tmp_path: Path) -> None:
    # AC8's own revision: the discriminant must never be a agent-klabauter commit id
    # -- confirmed structurally by asserting the message never mentions a
    # sha-shaped literal that this test would have had to invent.
    message = front_door.floor_violation(tmp_path)
    assert message is not None
    assert "dcf4f83a1" not in message


def test_assert_floor_once_prints_and_announces_once(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    front_door._reset_boot_assertions_for_test()
    try:
        front_door._assert_floor_once(tmp_path)
        first = capsys.readouterr().err
        assert "front-door" in first
        assert str(tmp_path) in first

        front_door._assert_floor_once(tmp_path)
        second = capsys.readouterr().err
        assert second == ""
    finally:
        front_door._reset_boot_assertions_for_test()


def test_assert_floor_once_silent_when_marker_present(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    probe = tmp_path / front_door.FLOOR_PROBE_RELATIVE_PATH
    probe.parent.mkdir(parents=True, exist_ok=True)
    probe.write_text(f"def {front_door.FLOOR_PROBE_MARKER}(): pass\n", encoding="utf-8")
    front_door._reset_boot_assertions_for_test()
    try:
        front_door._assert_floor_once(tmp_path)
        assert capsys.readouterr().err == ""
    finally:
        front_door._reset_boot_assertions_for_test()


def test_assert_floor_once_never_raises_on_unexpected_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _raise(engine_root):
        raise RuntimeError("boom")

    monkeypatch.setattr(front_door, "floor_violation", _raise)
    front_door._reset_boot_assertions_for_test()
    try:
        front_door._assert_floor_once(tmp_path)  # must not raise
    finally:
        front_door._reset_boot_assertions_for_test()


# ---------------------------------------------------------------------------
# C6 -- http_hook_allowed_env_vars_violation / _assert_http_hook_allowed_env_vars_once (AC7)
# ---------------------------------------------------------------------------


def test_http_hook_allowed_env_vars_violation_none_when_settings_absent(tmp_path: Path) -> None:
    missing = tmp_path / "settings.json"
    assert front_door.http_hook_allowed_env_vars_violation(missing) is None


def test_http_hook_allowed_env_vars_violation_none_when_malformed_json(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    path.write_text("not json{{{", encoding="utf-8")
    assert front_door.http_hook_allowed_env_vars_violation(path) is None


def test_http_hook_allowed_env_vars_violation_none_when_not_an_object(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    path.write_text("[1, 2, 3]", encoding="utf-8")
    assert front_door.http_hook_allowed_env_vars_violation(path) is None


def test_http_hook_allowed_env_vars_violation_none_when_key_absent(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"unrelated": True}), encoding="utf-8")
    assert front_door.http_hook_allowed_env_vars_violation(path) is None


def test_http_hook_allowed_env_vars_violation_none_when_our_key_included(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    path.write_text(
        json.dumps(
            {front_door.HTTP_HOOK_ALLOWED_ENV_VARS_SETTINGS_KEY: [front_door.HTTP_HOOK_ENV_VAR_KEY, "OTHER"]}
        ),
        encoding="utf-8",
    )
    assert front_door.http_hook_allowed_env_vars_violation(path) is None


def test_http_hook_allowed_env_vars_violation_present_when_key_omitted(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    path.write_text(
        json.dumps({front_door.HTTP_HOOK_ALLOWED_ENV_VARS_SETTINGS_KEY: ["SOME_OTHER_VAR"]}),
        encoding="utf-8",
    )
    message = front_door.http_hook_allowed_env_vars_violation(path)
    assert message is not None
    assert front_door.HTTP_HOOK_ENV_VAR_KEY in message


def test_http_hook_allowed_env_vars_violation_present_when_value_not_a_list(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    path.write_text(
        json.dumps({front_door.HTTP_HOOK_ALLOWED_ENV_VARS_SETTINGS_KEY: "not-a-list"}),
        encoding="utf-8",
    )
    message = front_door.http_hook_allowed_env_vars_violation(path)
    assert message is not None


def test_assert_http_hook_allowed_env_vars_once_prints_and_announces_once(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    path = tmp_path / "settings.json"
    path.write_text(
        json.dumps({front_door.HTTP_HOOK_ALLOWED_ENV_VARS_SETTINGS_KEY: ["SOME_OTHER_VAR"]}),
        encoding="utf-8",
    )
    front_door._reset_boot_assertions_for_test()
    try:
        front_door._assert_http_hook_allowed_env_vars_once(path)
        first = capsys.readouterr().err
        assert "front-door" in first
        assert front_door.HTTP_HOOK_ENV_VAR_KEY in first

        front_door._assert_http_hook_allowed_env_vars_once(path)
        second = capsys.readouterr().err
        assert second == ""
    finally:
        front_door._reset_boot_assertions_for_test()


def test_assert_http_hook_allowed_env_vars_once_silent_when_absent(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    missing = tmp_path / "settings.json"
    front_door._reset_boot_assertions_for_test()
    try:
        front_door._assert_http_hook_allowed_env_vars_once(missing)
        assert capsys.readouterr().err == ""
    finally:
        front_door._reset_boot_assertions_for_test()


def test_assert_http_hook_allowed_env_vars_once_never_raises_on_unexpected_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _raise(settings_path=None):
        raise RuntimeError("boom")

    monkeypatch.setattr(front_door, "http_hook_allowed_env_vars_violation", _raise)
    front_door._reset_boot_assertions_for_test()
    try:
        front_door._assert_http_hook_allowed_env_vars_once(tmp_path)  # must not raise
    finally:
        front_door._reset_boot_assertions_for_test()


# ---------------------------------------------------------------------------
# C6 -- ensure_front_door wires both boot advisories without changing its
# own return-value contract (AC3, AC7, AC8, AC10)
# ---------------------------------------------------------------------------


def test_ensure_front_door_runs_both_boot_advisories_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _stamped(tmp_path)
    calls = []
    monkeypatch.setattr(front_door, "_assert_floor_once", lambda r: calls.append(("floor", r)))
    monkeypatch.setattr(
        front_door, "_assert_http_hook_allowed_env_vars_once", lambda p: calls.append(("env", p))
    )
    spawned = []
    monkeypatch.setattr(front_door, "spawn_detached", lambda *a, **kw: spawned.append(a) or True)

    front_door.ensure_front_door(root)

    assert ("floor", root) in calls
    assert any(name == "env" for name, _ in calls)


def test_ensure_front_door_return_value_unaffected_by_a_floor_violation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A floor violation is a loud advisory, never a functional gate --
    # `ensure_front_door` keeps answering its own contract (URL or None)
    # exactly as it would with no boot advisories at all (AC10).
    root = _stamped(tmp_path)
    front_door.write_discovery(
        port=8934, pid=999, stable_pid_start_epoch=111, engine_sha="x", engine_root=root
    )
    monkeypatch.setattr(front_door, "discovery_is_live", lambda record: True)
    monkeypatch.setattr(
        front_door,
        "probe_existing_holder",
        lambda port, timeout=front_door.PROBE_TIMEOUT_SECS, opener=None: front_door.door_health_payload(),
    )
    front_door._reset_boot_assertions_for_test()
    try:
        assert front_door.ensure_front_door(root) == f"http://{front_door.bind_host()}:8934"
    finally:
        front_door._reset_boot_assertions_for_test()


def test_front_door_context_stop_wires_lifecycle_begin_shutdown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`_FrontDoorContext.stop()` calls `lifecycle.begin_shutdown` with this
    context's own `close_listener`/`in_flight`/`ctx_shutdown` -- asserted via
    a monkeypatched `lifecycle.begin_shutdown` so this test never reaches the
    real `os._exit` `begin_shutdown`'s own default `exit_fn` calls."""
    root = _stamped(tmp_path)
    ctx = front_door._FrontDoorContext(httpd=None, engine_root=root)

    calls = []
    monkeypatch.setattr(front_door.lifecycle, "begin_shutdown", lambda **kw: calls.append(kw) or True)

    ctx.stop()

    assert len(calls) == 1
    assert calls[0]["close_listener"] == ctx.close_listener
    assert calls[0]["in_flight_count"] is ctx.in_flight
    assert calls[0]["ctx_shutdown"] == ctx.ctx_shutdown


# ---------------------------------------------------------------------------
# C7 -- AC1/AC2: zero-process and brightline measurement against the
# ASSEMBLED path (a real elected socket, adopted into `main()`'s threading
# HTTP server, fired at over a real loopback connection -- the same shape
# `test_main_wins_serves_health_and_tears_down_cleanly` stands up).
#
# AC1's own baseline (a live PreToolUse Bash fire against a real listener:
# zero spawns, `route: warm_server`) was already measured externally by a
# peer against the live harness -- see the plan's AC1 row. This is NOT that
# measurement re-run (this repo has no `/hook/<op>` routing yet; C4/C5 are
# blocked -- see plan body). What IS measurable here, against the code that
# exists in THIS repo, is the front door's own added cost: the election,
# the resident server, and one real loopback round trip through it. That is
# the "assembled path" this chunk depends on C6 to have finished.
#
# MEASURED AS PROCESS COUNT AND PROCESS TIME, NEVER WALL CLOCK (CLAUDE.md
# § Load norm: "wall clock measures peer load, not this path"):
#   - process count: `coordinator_core.telemetry.spawn_counter.spawn_count()`
#     delta around the whole election+serve+fire window -- the module-level
#     counter at the ONE sanctioned spawn chokepoint (`git.run.run_git`).
#     `elect_front_door`/`main`'s own server loop calls no subprocess API at
#     all, so a delta of exactly zero is the true expectation here, not an
#     approximation.
#   - process time: `time.process_time()` -- CPU time charged to THIS
#     process (client thread issuing the request AND the server thread
#     answering it both run inside this one test process), never
#     `time.monotonic()`/wall-clock, which would fold in scheduler and
#     network-stack wait time that has nothing to do with the front door's
#     own added cost.
#
# LOAD STATE, RECORDED HONESTLY (AC2's own wording: "Recorded with n and the
# load state"): this is a single pytest process with no concurrent peer
# sessions contending for the box -- it cannot measure "under load" in the
# fleet sense CLAUDE.md § Load norm describes, and does not claim to. `n`
# (the repeat count) and every sampled process-time delta are asserted on
# directly below, not merely printed, so a regression trips the suite rather
# than requiring a human to read stderr.
# ---------------------------------------------------------------------------

#: DR-344's own hard number (CLAUDE.md § The brightline) -- 500ms
#: end-to-end, under load. This measurement runs with NO peer load at all
#: (see section docstring above), so a healthy CPU-time delta here must sit
#: far under this figure with room to spare, not merely under it -- see
#: `_BRIGHTLINE_MARGIN_FACTOR` below for how that margin is asserted.
_BRIGHTLINE_MS = 500.0

#: This test's own CPU-time samples are taken with zero peer load, so a
#: sample anywhere near the raw 500ms figure would itself be a red flag
#: (the loopback hop this measures is architecturally a few milliseconds,
#: not hundreds) -- assert against a fraction of the brightline, not the
#: full budget, so a real regression is caught long before it could ever
#: threaten the brightline under real fleet load.
_BRIGHTLINE_MARGIN_FACTOR = 0.1


def test_zero_process_creation_across_election_and_a_real_fire(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC1: electing the front door, serving it, and firing one real GET
    <HEALTH_PATH> through a real loopback connection creates ZERO
    subprocesses -- asserted as a `spawn_counter.spawn_count()` delta of
    exactly 0, not an approximation. This is the code path's OWN zero-
    process property (the whole premise of choosing this transport over
    `door.exe`, module docstring) measured directly against what this repo
    actually runs, not asserted from the transport's documentation."""
    from coordinator_core.telemetry import spawn_counter

    root = _stamped(tmp_path)
    monkeypatch.setattr(front_door.skew, "compute_client_token", lambda r: "sha-c7-zero-process")

    sock = front_door.elect_front_door(engine_root=root, port=0)
    from http.server import ThreadingHTTPServer

    class _NotYetBound:
        pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _NotYetBound, bind_and_activate=False)
    httpd.socket.close()
    httpd.socket = sock
    httpd.server_address = sock.getsockname()
    ctx = front_door._FrontDoorContext(httpd=httpd, engine_root=root)
    httpd.RequestHandlerClass = front_door._make_handler(ctx)
    port = httpd.server_address[1]

    errors: List[BaseException] = []

    def _serve() -> None:
        try:
            httpd.serve_forever(poll_interval=0.02)
        except BaseException as exc:  # noqa: BLE001 -- AC11: record, never bury
            errors.append(exc)

    thread = threading.Thread(target=_serve, daemon=True)
    thread.start()
    try:
        import urllib.request

        before = spawn_counter.spawn_count()
        with urllib.request.urlopen(
            f"http://{front_door.bind_host()}:{port}{front_door.HEALTH_PATH}", timeout=2.0
        ) as resp:
            assert 200 <= resp.status < 300
            resp.read()
        after = spawn_counter.spawn_count()

        assert after - before == 0
    finally:
        httpd.shutdown()
        thread.join(timeout=5)
    assert errors == []


def test_brightline_process_time_for_the_added_loopback_hop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC2: the front door's own added cost -- one real loopback round trip
    through the elected, served socket -- stays far under DR-344's 500ms
    brightline, measured as PROCESS TIME (`time.process_time()`), never wall
    clock (CLAUDE.md § Load norm). Recorded with `n` samples (asserted, not
    merely printed) and this measurement's own load state (module-section
    docstring above: no peer load -- not a claim of a fleet-load figure).

    MEASURED IN AGGREGATE, NOT PER SAMPLE. `time.process_time()` advances in
    scheduler ticks -- 15.625ms on Windows (64Hz) -- so timing ONE
    sub-millisecond hop against it reads 0.0000ms for nearly every sample and
    exactly one tick for whichever straddles a boundary. The original form of
    this test did `max()` over 20 such samples and therefore asserted on the
    QUANTUM rather than on this hop; measured 2026-08-26 at median 0.0000ms,
    worst 15.6250ms, which is the tick to four decimal places. Summing across
    enough hops that the total dwarfs one tick is what makes the per-hop
    figure real."""
    import urllib.request

    root = _stamped(tmp_path)
    monkeypatch.setattr(front_door.skew, "compute_client_token", lambda r: "sha-c7-brightline")

    sock = front_door.elect_front_door(engine_root=root, port=0)
    from http.server import ThreadingHTTPServer

    class _NotYetBound:
        pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _NotYetBound, bind_and_activate=False)
    httpd.socket.close()
    httpd.socket = sock
    httpd.server_address = sock.getsockname()
    ctx = front_door._FrontDoorContext(httpd=httpd, engine_root=root)
    httpd.RequestHandlerClass = front_door._make_handler(ctx)
    port = httpd.server_address[1]

    errors: List[BaseException] = []

    def _serve() -> None:
        try:
            httpd.serve_forever(poll_interval=0.02)
        except BaseException as exc:  # noqa: BLE001 -- AC11: record, never bury
            errors.append(exc)

    thread = threading.Thread(target=_serve, daemon=True)
    thread.start()
    try:
        n = 200
        url = f"http://{front_door.bind_host()}:{port}{front_door.HEALTH_PATH}"
        for _ in range(5):
            with urllib.request.urlopen(url, timeout=2.0) as resp:
                resp.read()
        start = time.process_time()
        for _ in range(n):
            with urllib.request.urlopen(url, timeout=2.0) as resp:
                assert 200 <= resp.status < 300
                resp.read()
        total_ms = (time.process_time() - start) * 1000.0

        budget_ms = _BRIGHTLINE_MS * _BRIGHTLINE_MARGIN_FACTOR
        per_hop_ms = total_ms / n
        assert total_ms < budget_ms * n, (
            f"front-door loopback hop process-time {per_hop_ms:.4f}ms per hop "
            f"({total_ms:.2f}ms total, n={n}) exceeds this test's "
            f"{_BRIGHTLINE_MARGIN_FACTOR:.0%} margin of the DR-344 brightline "
            f"({_BRIGHTLINE_MS}ms)"
        )
        assert total_ms > 0.0, (
            f"process time did not advance across n={n} hops -- below this "
            "platform's clock tick, so the measurement carries no information"
        )
    finally:
        httpd.shutdown()
        thread.join(timeout=5)
    assert errors == []


# ---------------------------------------------------------------------------
# C7 -- AC11 fleet-wide: every thread-driven test in C2-C7 RECORDS any
# exception its thread raises and ASSERTS on the record. Verified here, not
# assumed, because the failure mode is invisible by construction -- a
# racing reader's `NameError` inside a thread is buried by pytest as an
# unasserted `PytestUnhandledThreadExceptionWarning` while the surrounding
# test still reports green (this chunk's own body). A meta-test over this
# module's own source, since C4/C5 (the only other thread-driving surfaces
# named in the plan, `front_door_routing.py`) are blocked pending PM
# re-authorisation and carry no test file yet to audit.
# ---------------------------------------------------------------------------


def test_every_thread_driven_test_in_this_module_records_and_asserts_on_errors() -> None:
    """AC11: for every `def test_...` in THIS file whose body starts a
    `threading.Thread`, the same function body must also (a) bind a name
    that looks like an exception-recording list (contains `errors`) and
    (b) `assert` on that name -- the AC11 shape every such test above
    already follows (`errors: List[BaseException] = []`, appended to inside
    the thread target, asserted `== []` at the end). A test that starts a
    thread but never asserts on a recorded-exceptions list is exactly the
    invisible failure mode this AC exists to close, so this test fails
    loudly on ANY future thread-driven test added to this file without that
    shape, rather than trusting convention."""
    import ast

    source = Path(__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)

    offenders: List[str] = []
    audited: List[str] = []

    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef):
            continue
        if not node.name.startswith("test_"):
            continue
        if node.name == "test_every_thread_driven_test_in_this_module_records_and_asserts_on_errors":
            continue  # this test itself starts no thread

        body_source = ast.get_source_segment(source, node) or ""
        if "threading.Thread(" not in body_source:
            continue

        audited.append(node.name)

        names_bound_in_body = {
            target.id
            for n in ast.walk(node)
            if isinstance(n, ast.Assign) or isinstance(n, ast.AnnAssign)
            for target in (n.targets if isinstance(n, ast.Assign) else [n.target])
            if isinstance(target, ast.Name)
        }
        has_errors_list = any("errors" in name for name in names_bound_in_body)

        asserts_on_errors = any(
            isinstance(n, ast.Assert)
            and any(
                isinstance(sub, ast.Name) and "errors" in sub.id for sub in ast.walk(n.test)
            )
            for n in ast.walk(node)
        )

        if not (has_errors_list and asserts_on_errors):
            offenders.append(node.name)

    # This module itself must actually exercise the shape being audited --
    # an empty audit would make this test vacuously green.
    assert audited, "no threading.Thread-driving test found to audit -- meta-test itself is dead"
    assert offenders == [], (
        f"thread-driving test(s) with no recorded-and-asserted errors list "
        f"(AC11): {offenders!r} -- see this test's own docstring"
    )


# ---------------------------------------------------------------------------
# C9 (AC18/AC19) -- supervisor.py's skew-only watchdog thread self-evicts a
# listener whose engine_token a publish has rotated past, closing the "held
# until something contacts it" window instead of paying it per republish.
# Exercised in THIS file (per the chunk's declared writes:) reusing the real
# loopback-server harness this module already builds for C7's own supervisor-
# shaped assembled-path tests above, rather than duplicating that harness in
# test_supervisor.py.
# ---------------------------------------------------------------------------


def _supervisor_ctx(root: Path) -> "supervisor._ServerContext":
    version_state = skew.ServerVersionState(root)
    return supervisor._ServerContext(httpd=None, engine_root=root, version_state=version_state)


def test_server_context_token_is_stale_false_when_token_matches(tmp_path: Path) -> None:
    ctx = _supervisor_ctx(_stamped(tmp_path))
    assert ctx._token_is_stale() is False


def test_server_context_token_is_stale_true_when_token_diverges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = _supervisor_ctx(_stamped(tmp_path))
    monkeypatch.setattr(supervisor.skew, "compute_client_token", lambda r: "a-different-token")
    assert ctx._token_is_stale() is True


def test_server_context_token_is_stale_false_when_engine_token_is_none(tmp_path: Path) -> None:
    ctx = _supervisor_ctx(_stamped(tmp_path))
    ctx.engine_token = None
    assert ctx._token_is_stale() is False


def test_server_context_token_is_stale_false_on_compute_client_token_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = _supervisor_ctx(_stamped(tmp_path))

    def _raise(_root):
        raise RuntimeError("stat failed mid-publish")

    monkeypatch.setattr(supervisor.skew, "compute_client_token", _raise)
    assert ctx._token_is_stale() is False


def test_supervisor_context_stop_wires_lifecycle_begin_shutdown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`supervisor._ServerContext.stop()` calls `lifecycle.begin_shutdown` with
    this context's own `close_listener`/`in_flight`/`ctx_shutdown` -- asserted
    via a monkeypatched `lifecycle.begin_shutdown` so this test never reaches
    the real `os._exit` `begin_shutdown`'s own default `exit_fn` calls. Mirrors
    `test_front_door_context_stop_wires_lifecycle_begin_shutdown` above."""
    ctx = _supervisor_ctx(_stamped(tmp_path))

    calls = []
    monkeypatch.setattr(supervisor.lifecycle, "begin_shutdown", lambda **kw: calls.append(kw) or True)

    ctx.stop()

    assert len(calls) == 1
    assert calls[0]["close_listener"] == ctx.close_listener
    assert calls[0]["in_flight_count"] is ctx.in_flight
    assert calls[0]["ctx_shutdown"] == ctx.ctx_shutdown


def test_skew_watchdog_tick_stops_when_stale(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = _supervisor_ctx(_stamped(tmp_path))
    stopped = []
    monkeypatch.setattr(ctx, "_token_is_stale", lambda: True)
    monkeypatch.setattr(ctx, "stop", lambda: stopped.append(True))
    ctx._skew_watchdog_tick()
    assert stopped == [True]


def test_skew_watchdog_tick_noop_when_not_stale(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = _supervisor_ctx(_stamped(tmp_path))
    stopped = []
    monkeypatch.setattr(ctx, "_token_is_stale", lambda: False)
    monkeypatch.setattr(ctx, "stop", lambda: stopped.append(True))
    ctx._skew_watchdog_tick()
    assert stopped == []


def test_skew_watchdog_tick_pins_axis_1_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Axis 2 is request-driven (DR-315 section 4): the watchdog tick never
    consults `version_state`, so a source-stale state cannot stop it."""
    ctx = _supervisor_ctx(_stamped(tmp_path))
    stopped = []

    class _Boom:
        def __getattr__(self, name):
            raise AssertionError(f"watchdog tick touched version_state.{name}")

    monkeypatch.setattr(ctx, "_token_is_stale", lambda: False)
    monkeypatch.setattr(ctx, "version_state", _Boom())
    monkeypatch.setattr(ctx, "stop", lambda: stopped.append(True))
    ctx._skew_watchdog_tick()
    assert stopped == []


def test_ctx_shutdown_sets_the_skew_watchdog_stop_event(tmp_path: Path) -> None:
    """`ctx_shutdown` sets `_skew_watchdog_stop` as its own first action --
    the identical wiring `warm.server._ServerContext._ctx_shutdown` uses for
    its idle watchdog -- so a poll already in flight ends on the NEXT wait
    rather than outliving the shutdown it lost the single-shot race to."""
    ctx = _supervisor_ctx(_stamped(tmp_path))
    assert not ctx._skew_watchdog_stop.is_set()
    ctx.ctx_shutdown()
    assert ctx._skew_watchdog_stop.is_set()


def test_skew_watchdog_loop_ends_promptly_once_stop_event_is_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = _supervisor_ctx(_stamped(tmp_path))
    monkeypatch.setattr(supervisor, "_SKEW_WATCHDOG_POLL_SECS", 0.01)

    errors: List[BaseException] = []
    ticks: List[bool] = []
    monkeypatch.setattr(ctx, "_skew_watchdog_tick", lambda: ticks.append(True))

    def _run() -> None:
        try:
            ctx._skew_watchdog_loop()
        except BaseException as exc:  # noqa: BLE001 -- AC11: record, never bury
            errors.append(exc)

    thread = threading.Thread(target=_run, daemon=True)
    thread.start()
    time.sleep(0.05)
    ctx._skew_watchdog_stop.set()
    thread.join(timeout=2.0)

    assert not thread.is_alive()
    assert ticks
    assert errors == []


def test_skew_watchdog_self_evicts_a_republished_listener_without_a_caller_ever_contacting_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC18/AC19 end-to-end: a real bound listener, no `/hook` or `/health`
    traffic of any kind, and a publish (`skew.write_engine_stamp` rewriting
    the stamp this listener's `engine_token` was computed from) -- the
    watchdog thread alone must reach `lifecycle.begin_shutdown` within a
    bounded number of short polls. Regression for the measured-live
    7h04m-stale, health-green-throughout gap this chunk closes (module
    docstring). `lifecycle.begin_shutdown` is monkeypatched so this test
    never reaches the real `os._exit` -- see the `stop()` wiring test above
    for why that patch is required rather than optional here."""
    from http.server import ThreadingHTTPServer

    root = _stamped(tmp_path)
    ctx = _supervisor_ctx(root)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), supervisor._make_handler(ctx))
    ctx.httpd = httpd
    monkeypatch.setattr(supervisor, "_SKEW_WATCHDOG_POLL_SECS", 0.02)

    calls = []
    monkeypatch.setattr(supervisor.lifecycle, "begin_shutdown", lambda **kw: calls.append(kw) or True)

    errors: List[BaseException] = []

    def _serve() -> None:
        try:
            httpd.serve_forever(poll_interval=0.02)
        except BaseException as exc:  # noqa: BLE001 -- AC11: record, never bury
            errors.append(exc)

    serve_thread = threading.Thread(target=_serve, daemon=True)
    serve_thread.start()
    watchdog_thread = threading.Thread(target=ctx._skew_watchdog_loop, daemon=True)
    watchdog_thread.start()
    try:
        # THE PUBLISH: rewrite the stamp this listener's `engine_token` was
        # self-stamped from at construction (`_compute_engine_token`) -- no
        # request is ever sent to this listener, mirroring the measured
        # incident's "GET /health returning 200 ok throughout" (no /hook
        # traffic either) -- only the watchdog's own poll can notice.
        skew.write_engine_stamp(root, "sha-after-republish")

        deadline = time.monotonic() + 2.0
        while not calls and time.monotonic() < deadline:
            time.sleep(0.02)

        assert calls, "skew watchdog did not self-evict the republished listener in time"
        assert calls[0]["close_listener"] == ctx.close_listener
    finally:
        ctx._skew_watchdog_stop.set()
        try:
            httpd.shutdown()
        except Exception:
            pass
        serve_thread.join(timeout=5)
        watchdog_thread.join(timeout=2)
    assert errors == []


# ---------------------------------------------------------------------------
# The dial counter -- AN-UNDIALED-HOOK-IS-NOT-A-PASSING-GUARD
# ---------------------------------------------------------------------------
#
# THE SMELL THIS SECTION IS WRITTEN AGAINST. DoE's forwarder had five passing
# tests and had never once forwarded a request: all five asserted a deny, and
# deny was the only reachable outcome, so the suite could not tell "working"
# from "never ran". A counter suite that only ever asserts zero has exactly
# that shape. So `test_a_real_request_moves_the_counter_zero_to_one` is the
# load-bearing test here, and the zero-reading tests are only trustworthy
# BECAUSE it exists: a zero means something only once the instrument has been
# observed to move.


def _dial_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point `breadcrumb.svc_dir` at a tmp dir so the counter never writes
    into the operator's real runtime base -- see this module's registration
    in `test_warm_suite_does_not_litter_the_real_runtime_base.py`."""
    svc = tmp_path / "svc"
    svc.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(front_door.breadcrumb, "svc_dir", lambda root=None: svc)
    return svc


def test_absent_counter_file_is_not_zero(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The whole discrimination: a door that never started must NOT read as a
    door that was never dialled. `read_dial_counter` returns None, and None is
    not `{"received": 0}`."""
    _dial_env(tmp_path, monkeypatch)
    assert front_door.read_dial_counter(None) is None


def test_boot_flush_publishes_an_explicit_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A booted-but-never-dialled door reads as an explicit zero stamped with
    `boot_at`/`boot_id` -- the reading that was silence before this existed."""
    _dial_env(tmp_path, monkeypatch)
    counter = front_door.DialCounter(engine_root=None)
    assert counter.flush() is True

    record = front_door.read_dial_counter(None)
    assert record is not None
    assert record["events"] == {}
    assert record["last_received_at"] is None
    assert record["boot_id"] == counter.boot_id
    assert record["boot_at"]
    assert record["schema"] == front_door.DIAL_COUNTER_SCHEMA


def test_a_real_request_moves_the_counter_zero_to_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """REQUIREMENT 7 -- prove the success path before trusting the zero.

    A real loopback GET through a real elected, served socket must move
    `received` 0 -> 1 and land on disk. Without this arm, every zero above is
    the assertion of an instrument nobody has ever seen work.
    """
    svc = _dial_env(tmp_path, monkeypatch)
    root = _stamped(tmp_path)
    monkeypatch.setattr(front_door.skew, "compute_client_token", lambda r: "sha-dial-probe")

    sock = front_door.elect_front_door(engine_root=root, port=0)
    from http.server import ThreadingHTTPServer

    class _NotYetBound:
        pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _NotYetBound, bind_and_activate=False)
    httpd.socket.close()
    httpd.socket = sock
    httpd.server_address = sock.getsockname()
    ctx = front_door._FrontDoorContext(httpd=httpd, engine_root=None)
    httpd.RequestHandlerClass = front_door._make_handler(ctx)
    port = httpd.server_address[1]

    ctx.dials.flush()
    before = front_door.read_dial_counter(None)
    assert before is not None and before["events"] == {}

    errors: List[BaseException] = []

    def _serve() -> None:
        try:
            httpd.serve_forever(poll_interval=0.02)
        except BaseException as exc:  # noqa: BLE001 -- AC11: record, never bury
            errors.append(exc)

    thread = threading.Thread(target=_serve, daemon=True)
    thread.start()
    try:
        import urllib.request

        req = urllib.request.Request(
            f"http://{front_door.bind_host()}:{port}{front_door.HEALTH_PATH}",
            headers={front_door.HOOK_EVENT_HEADER: "PreToolUse"},
        )
        with urllib.request.urlopen(req, timeout=2.0) as resp:
            assert 200 <= resp.status < 300
            resp.read()
    finally:
        httpd.shutdown()
        thread.join(timeout=5)
    assert errors == []

    after = front_door.read_dial_counter(None)
    assert after is not None
    assert after["events"]["PreToolUse"]["received"] == 1, (
        "the counter did not move on a real request -- a zero from this "
        "instrument would be meaningless"
    )
    assert after["last_received_at"]
    assert after["tail"][-1]["event"] == "PreToolUse"
    assert after["boot_id"] == before["boot_id"]
    assert (svc / front_door.DIAL_COUNTER_FILENAME).exists()


def test_an_unlabelled_arrival_is_never_filed_under_a_real_event(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An arrival with no `HOOK_EVENT_HEADER` must land in the reserved
    `UNLABELLED_EVENT` bucket, NOT under a plausible event name and NOT under
    its request path.

    `coordinator-content-repo-a9` hit the severe form of this on their forwarder -- an
    unparsable body defaulting to "PreToolUse" -- where the arrived-but-
    unlabelled population disappears into the exact bucket being interrogated.
    An earlier revision here had the weaker form: a path-inferred key shared a
    namespace with header-supplied ones and nothing marked which was which.
    A nonzero `PreToolUse` must mean the harness SAID `PreToolUse`.
    """
    _dial_env(tmp_path, monkeypatch)
    root = _stamped(tmp_path)
    monkeypatch.setattr(front_door.skew, "compute_client_token", lambda r: "sha-unlabelled")

    sock = front_door.elect_front_door(engine_root=root, port=0)
    from http.server import ThreadingHTTPServer

    class _NotYetBound:
        pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _NotYetBound, bind_and_activate=False)
    httpd.socket.close()
    httpd.socket = sock
    httpd.server_address = sock.getsockname()
    ctx = front_door._FrontDoorContext(httpd=httpd, engine_root=None)
    httpd.RequestHandlerClass = front_door._make_handler(ctx)
    port = httpd.server_address[1]
    ctx.dials.flush()

    errors: List[BaseException] = []

    def _serve() -> None:
        try:
            httpd.serve_forever(poll_interval=0.02)
        except BaseException as exc:  # noqa: BLE001 -- AC11: record, never bury
            errors.append(exc)

    thread = threading.Thread(target=_serve, daemon=True)
    thread.start()
    try:
        import urllib.request

        # No HOOK_EVENT_HEADER at all -- the unlabelled arrival.
        with urllib.request.urlopen(
            f"http://{front_door.bind_host()}:{port}{front_door.HEALTH_PATH}", timeout=2.0
        ) as resp:
            resp.read()
    finally:
        httpd.shutdown()
        thread.join(timeout=5)
    assert errors == []

    # trap: the handler thread writes the counter after the client has its answer.
    deadline = time.monotonic() + 5.0
    record = front_door.read_dial_counter(None)
    while (record is None or front_door.UNLABELLED_EVENT not in record["events"]) and time.monotonic() < deadline:
        time.sleep(0.02)
        record = front_door.read_dial_counter(None)
    assert record is not None
    events = record["events"]
    assert front_door.UNLABELLED_EVENT in events
    assert events[front_door.UNLABELLED_EVENT]["received"] == 1
    assert "PreToolUse" not in events, "an unlabelled arrival was filed as a real event"
    assert front_door.HEALTH_PATH not in events, "the path must not become an event key"
    # The arrival is still fully visible -- counted, and tailed with its path.
    assert record["tail"][-1]["path"] == front_door.HEALTH_PATH


def test_counts_are_per_event_never_global(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`PreToolUse` inert while `SessionStart` carries traffic must NOT read
    as "traffic exists" -- the failure a single global integer would hide."""
    _dial_env(tmp_path, monkeypatch)
    counter = front_door.DialCounter(engine_root=None)
    counter.record(event="SessionStart", path="/hook/session")
    counter.record(event="SessionStart", path="/hook/session")
    counter.flush()

    record = front_door.read_dial_counter(None)
    assert record is not None
    assert record["events"]["SessionStart"]["received"] == 2
    assert "PreToolUse" not in record["events"]


def test_received_and_dispatched_are_separate_diagnoses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """"Dialled but we rejected the shape" must be distinguishable from
    "never dialled" -- only a pre-validation `received` separates them."""
    _dial_env(tmp_path, monkeypatch)
    counter = front_door.DialCounter(engine_root=None)
    counter.record(event="PreToolUse", path="/hook/bash")
    counter.flush()

    record = front_door.read_dial_counter(None)
    assert record is not None
    slot = record["events"]["PreToolUse"]
    assert slot["received"] == 1
    assert slot["dispatched"] == 0


def test_boot_id_makes_a_restart_not_a_decrement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Counts are monotonic WITHIN a lifetime; a comparing caller compares
    `(boot_id, count)` pairs, so a fresh door's lower count is legible as a
    restart rather than as a lost increment."""
    _dial_env(tmp_path, monkeypatch)
    first = front_door.DialCounter(engine_root=None)
    first.record(event="PreToolUse", path="/hook/bash")
    first.flush()
    before = front_door.read_dial_counter(None)

    second = front_door.DialCounter(engine_root=None)
    second.flush()
    after = front_door.read_dial_counter(None)

    assert before is not None and after is not None
    assert after["boot_id"] != before["boot_id"]
    assert after["events"] == {}
    assert before["events"]["PreToolUse"]["received"] == 1


def test_tail_is_bounded_and_names_which_variation_dialled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The tail is what tells a caller varying one registration field at a
    time WHICH variation dialled, and it must not grow without bound."""
    _dial_env(tmp_path, monkeypatch)
    counter = front_door.DialCounter(engine_root=None)
    for i in range(front_door.DIAL_TAIL_MAX + 5):
        counter.record(event="PreToolUse", path=f"/hook/variant-{i}")
    counter.flush()

    record = front_door.read_dial_counter(None)
    assert record is not None
    assert len(record["tail"]) == front_door.DIAL_TAIL_MAX
    assert record["tail"][-1]["path"] == f"/hook/variant-{front_door.DIAL_TAIL_MAX + 4}"
    assert record["events"]["PreToolUse"]["received"] == front_door.DIAL_TAIL_MAX + 5


def test_the_counter_never_raises_into_the_request_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An instrument that can break the thing it measures is worse than no
    instrument: a flush that cannot write must not propagate."""
    _dial_env(tmp_path, monkeypatch)
    counter = front_door.DialCounter(engine_root=None)

    def _boom(*a: Any, **kw: Any) -> None:
        raise OSError("disk gone")

    monkeypatch.setattr(front_door, "_replace_with_retry", _boom)
    counter.record(event="PreToolUse", path="/hook/bash")
    assert counter.flush() is False
    assert counter.events["PreToolUse"]["received"] == 1


def test_there_is_no_http_read_surface_for_the_counter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """NEGATIVE SPEC, asserted rather than documented: a read that is itself a
    request cannot answer "did anything request", so the counter must be
    readable ONLY off disk. Guards against a well-meaning `GET /dials` being
    added later.

    Asserted behaviourally against a live door rather than by grepping the
    source: an earlier revision of this test grepped for the literal and
    failed on this module's own explanatory comment, which is a test that
    fails when the documentation is good. What matters is that no route
    serves it, so that is what is probed.
    """
    _dial_env(tmp_path, monkeypatch)
    root = _stamped(tmp_path)
    monkeypatch.setattr(front_door.skew, "compute_client_token", lambda r: "sha-no-read-surface")

    sock = front_door.elect_front_door(engine_root=root, port=0)
    from http.server import ThreadingHTTPServer

    class _NotYetBound:
        pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _NotYetBound, bind_and_activate=False)
    httpd.socket.close()
    httpd.socket = sock
    httpd.server_address = sock.getsockname()
    ctx = front_door._FrontDoorContext(httpd=httpd, engine_root=None)
    httpd.RequestHandlerClass = front_door._make_handler(ctx)
    port = httpd.server_address[1]

    errors: List[BaseException] = []

    def _serve() -> None:
        try:
            httpd.serve_forever(poll_interval=0.02)
        except BaseException as exc:  # noqa: BLE001 -- AC11: record, never bury
            errors.append(exc)

    thread = threading.Thread(target=_serve, daemon=True)
    thread.start()
    try:
        import urllib.error
        import urllib.request

        for probe in ("/dials", "/dial", "/counter", "/metrics"):
            try:
                urllib.request.urlopen(
                    f"http://{front_door.bind_host()}:{port}{probe}", timeout=2.0
                )
            except urllib.error.HTTPError as exc:
                assert exc.code == 404, f"{probe} is served -- the counter must not have a route"
            else:  # pragma: no cover -- a served probe is the failure
                raise AssertionError(f"{probe} returned 2xx; the counter must be file-only")
    finally:
        httpd.shutdown()
        thread.join(timeout=5)
    assert errors == []
    assert callable(front_door.read_dial_counter)
