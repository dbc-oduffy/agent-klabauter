"""Connect-level misses of the external-session bridge: stale-bridge vs service-absent, decided from the election record."""
import importlib.util
import json
import os
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

BRIDGE = Path(__file__).resolve().parents[1] / "coordinator-external-session.py"
FUTURE = "2999-01-01T00:00:00Z"
PAST = "2000-01-01T00:00:00Z"
OTHER_TOKEN = "0123456789abcdef"


@pytest.fixture
def engine(tmp_path, monkeypatch):
    root = tmp_path / "engine"
    (root / "coordinator_core").mkdir(parents=True)
    (root / "coordinator_core" / "_engine_stamp").write_bytes(b"test-stamp\n")
    (root / "coordinator_core" / "_engine_source_head").write_bytes(b"sha:feedface\n")
    from coordinator_core.warm import skew
    # external-constraint: Unix socket paths include the runtime base and must fit sockaddr_un.
    with tempfile.TemporaryDirectory(dir=tmp_path if os.name == "nt" else "/tmp") as base:
        monkeypatch.setenv("COORDINATOR_WARM_RUNTIME_BASE", base)
        yield root, skew.compute_client_token(root)


@pytest.fixture
def bridge():
    spec = importlib.util.spec_from_file_location("coordinator_external_session_bridge_cs", BRIDGE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _record(root, token, started_at):
    from coordinator_core.warm import breadcrumb, election
    if sys.platform == "win32":
        endpoint = election.pipe_name(token, engine_clone=root, user_sid=election.current_user_sid())
    else:
        endpoint = str(election.socket_path(token, engine_clone=root))
    breadcrumb.write_breadcrumb(pipe=endpoint, pid=os.getpid(), stable_pid_start_epoch=1, engine_sha="x",
                                started_at=started_at, engine_root=root)
    return endpoint


def _miss(bridge, root):
    started = time.monotonic()
    result = bridge._dial(root, {"jsonrpc": "2.0", "id": 1, "method": bridge.OP, "params": {}})
    return result, time.monotonic() - started


def test_newer_generation_with_own_endpoint_missing_is_stale_bridge(engine, bridge):
    root, token = engine
    _record(root, OTHER_TOKEN, FUTURE)
    result, elapsed = _miss(bridge, root)
    assert isinstance(result, bridge.Classified)
    text = bridge._degrade_text(result)
    assert text.startswith(f"token-skew (stale-bridge): bridge {token}(_engine_source_head) vs server {OTHER_TOKEN}(")
    assert f"remedy: {bridge.TOKEN_SKEW_REMEDY}" in text
    assert elapsed < bridge.DEADLINE_SECS


def test_service_absent_with_no_record_is_not_stale_bridge(engine, bridge):
    root, _ = engine
    result, elapsed = _miss(bridge, root)
    text = bridge._degrade_text(result)
    assert text.startswith("service-absent: no warm engine endpoint at ")
    assert "token-skew" not in text
    assert elapsed < bridge.DEADLINE_SECS


def test_record_not_newer_than_the_bridge_is_service_absent(engine, bridge):
    root, _ = engine
    _record(root, OTHER_TOKEN, PAST)
    result, _ = _miss(bridge, root)
    assert bridge._degrade_text(result).startswith("service-absent: ")


def test_record_naming_the_bridge_generation_is_service_absent(engine, bridge):
    root, token = engine
    _record(root, token, FUTURE)
    result, _ = _miss(bridge, root)
    assert bridge._degrade_text(result).startswith("service-absent: ")


def test_unparseable_record_is_service_absent(engine, bridge):
    root, _ = engine
    path = Path(os.environ["COORDINATOR_WARM_RUNTIME_BASE"])
    from coordinator_core.warm import breadcrumb
    crumb = breadcrumb.breadcrumb_path(root)
    crumb.parent.mkdir(parents=True, exist_ok=True)
    crumb.write_text(json.dumps({"pipe": "not-a-token.sock", "started_at": FUTURE}), encoding="utf-8")
    assert path in crumb.parents
    result, _ = _miss(bridge, root)
    assert bridge._degrade_text(result).startswith("service-absent: ")


def test_new_bridge_new_server_succeeds_and_sends_one_frame(engine, bridge):
    root, token = engine
    endpoint = _record(root, token, FUTURE)
    if sys.platform == "win32":
        pytest.skip("pipe server covered by the bridge suite's FakeServer")
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    Path(endpoint).parent.mkdir(parents=True, exist_ok=True)
    listener.bind(endpoint)
    listener.listen(1)
    frames = []

    def serve():
        conn, _ = listener.accept()
        stream = conn.makefile("rwb")
        frames.append(stream.readline())
        stream.write(json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"output": {"ok": 1}}}).encode() + b"\n")
        stream.flush()
        conn.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        result, elapsed = _miss(bridge, root)
    finally:
        thread.join(5)
        listener.close()
    assert result["result"]["output"] == {"ok": 1}
    assert len(frames) == 1 and elapsed < bridge.DEADLINE_SECS


@pytest.mark.skipif(sys.platform == "win32", reason="unix-socket listener")
def test_draining_old_listener_is_not_classified_stale_and_is_not_replayed(engine, bridge):
    root, token = engine
    _record(root, OTHER_TOKEN, FUTURE)
    endpoint = bridge._endpoint(root, token)
    Path(endpoint).parent.mkdir(parents=True, exist_ok=True)
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(endpoint)
    listener.listen(2)
    accepted = []

    def serve():
        try:
            while True:
                conn, _ = listener.accept()
                accepted.append(conn.makefile("rb").readline())
                conn.close()
        except OSError:
            return

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        result, elapsed = _miss(bridge, root)
    finally:
        listener.close()
        thread.join(5)
    assert isinstance(result, Exception) and not isinstance(result, bridge.Classified)
    assert "stale-bridge" not in bridge._degrade_text(result)
    assert len(accepted) == 1 and elapsed < bridge.DEADLINE_SECS


@pytest.mark.skipif(sys.platform == "win32", reason="unix-socket listener")
def test_slow_handler_on_matching_generation_is_late_response(engine, bridge):
    root, token = engine
    _record(root, OTHER_TOKEN, FUTURE)
    endpoint = bridge._endpoint(root, token)
    Path(endpoint).parent.mkdir(parents=True, exist_ok=True)
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(endpoint)
    listener.listen(1)
    release = threading.Event()

    def serve():
        conn, _ = listener.accept()
        conn.makefile("rb").readline()
        release.wait(5)
        conn.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        result, elapsed = _miss(bridge, root)
    finally:
        release.set()
        thread.join(5)
        listener.close()
    assert bridge._degrade_text(result).startswith("late-response: ")
    assert elapsed < bridge.DEADLINE_SECS + 1.0


def test_bridge_entry_reports_stale_bridge_in_banner_and_log(engine, tmp_path):
    from test_coordinator_external_session_bridge import _degraded, _message, run_bridge
    root, token = engine
    _record(root, OTHER_TOKEN, FUTURE)
    proc = run_bridge(root, cwd=tmp_path)
    message = _message(proc)
    assert proc.returncode == 0 and _degraded(proc.stdout)
    assert "degraded: token-skew (stale-bridge): " in message
    assert message.split("degraded: ", 1)[1] in proc.stderr
