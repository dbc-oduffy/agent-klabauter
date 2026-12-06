"""coordinator-external-session bridge: one warm round trip, no engine imports, loud miss."""
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

BRIDGE = Path(__file__).resolve().parents[1] / "coordinator-external-session.py"
STAMP = b"test-stamp\n"
SOURCE_HEAD = b"sha:0123456789abcdef0123456789abcdef01234567\n"


@pytest.fixture
def engine(tmp_path, monkeypatch):
    root = tmp_path / "engine"
    (root / "coordinator_core").mkdir(parents=True)
    (root / "coordinator_core" / "_engine_stamp").write_bytes(STAMP)
    (root / "coordinator_core" / "_engine_source_head").write_bytes(SOURCE_HEAD)
    from coordinator_core.warm import skew
    # external-constraint: Unix socket paths include the runtime base and must fit sockaddr_un.
    with tempfile.TemporaryDirectory(dir=tmp_path if os.name == "nt" else "/tmp") as base:
        monkeypatch.setenv("COORDINATOR_WARM_RUNTIME_BASE", base)
        yield root, skew.compute_client_token(root)


class FakeServer:
    """One-connection warm server on the endpoint the real election derives for `root`."""

    def __init__(self, root, token, reply):
        self.reply, self.request = reply, None
        if sys.platform == "win32":
            self._init_pipe(root, token)
        else:
            self._init_socket(root, token)
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _init_pipe(self, root, token):
        import ctypes
        from ctypes import wintypes
        from coordinator_core.warm import election
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateNamedPipeW.restype = wintypes.HANDLE
        k32.CreateNamedPipeW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                                         wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p]
        name = election.pipe_name(token, engine_clone=root, user_sid=election.current_user_sid())
        self.k32, self.handle = k32, k32.CreateNamedPipeW(name, 3, 0, 1, 65536, 65536, 0, None)
        assert self.handle not in (None, -1, 0xFFFFFFFFFFFFFFFF)

    def _init_socket(self, root, token):
        import socket
        from coordinator_core.warm import election
        path = election.socket_path(token, engine_clone=root)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.listener.bind(str(path))
        self.listener.listen(1)

    def _serve(self):
        if sys.platform == "win32":
            import ctypes
            from ctypes import wintypes
            k32, h = self.k32, wintypes.HANDLE(self.handle)
            k32.ConnectNamedPipe(h, None)
            data, buf, n = b"", ctypes.create_string_buffer(65536), wintypes.DWORD()
            while not data.endswith(b"\n"):
                if not k32.ReadFile(h, buf, 65536, ctypes.byref(n), None):
                    break
                data += buf.raw[:n.value]
            self.request = json.loads(data)
            if self.reply is not None:
                out = json.dumps(self.reply).encode() + b"\n"
                k32.WriteFile(h, out, len(out), ctypes.byref(n), None)
                k32.FlushFileBuffers(h)
            else:
                time.sleep(2.5)
            k32.CloseHandle(h)
        else:
            conn, _ = self.listener.accept()
            stream = conn.makefile("rwb")
            self.request = json.loads(stream.readline())
            if self.reply is not None:
                stream.write(json.dumps(self.reply).encode() + b"\n")
                stream.flush()
            else:
                time.sleep(2.5)
            conn.close()
            self.listener.close()


def run_bridge(root, event="UserPromptSubmit", payload=None, cwd=None, extra=()):
    env = {**os.environ, "BRIDGE_TEST_MARKER": "marker-value"}
    proc = subprocess.run(
        [sys.executable, str(BRIDGE), "--event", event, "--engine-root", str(root), *extra],
        input=json.dumps(payload if payload is not None else {"session_id": "s-1", "cwd": str(cwd)}),
        capture_output=True, text=True, cwd=cwd, env=env, timeout=30)
    return proc


def test_hit_writes_op_output_and_sends_env_event_and_pid(engine, tmp_path):
    root, token = engine
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    output = {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": "ctx"}}
    server = FakeServer(root, token, {"jsonrpc": "2.0", "id": 1, "result": {"output": output, "notices": ["note-one"]}})
    proc = run_bridge(root, cwd=foreign)
    server.thread.join(5)
    assert proc.returncode == 0
    assert json.loads(proc.stdout) == output
    assert "note-one" in proc.stderr
    request = server.request
    assert request["method"] == "external_session.handle"
    assert request["_engine_token"] == token
    params = request["params"]
    assert params["event"] == "UserPromptSubmit"
    assert params["payload"]["session_id"] == "s-1"
    assert params["env"]["BRIDGE_TEST_MARKER"] == "marker-value"
    assert isinstance(params["caller_pid"], int) and params["caller_pid"] > 0


@pytest.mark.skipif(sys.platform == "win32", reason="surrogateescape env bytes are POSIX-only")
def test_lone_surrogate_in_payload_and_env_still_returns_op_output(engine, tmp_path):
    root, token = engine
    output = {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": "ctx"}}
    server = FakeServer(root, token, {"jsonrpc": "2.0", "id": 1, "result": {"output": output}})
    env = {**os.environ, "BRIDGE_SURROGATE": os.fsdecode(b"bad\x9dbyte")}
    assert "\udc9d" in env["BRIDGE_SURROGATE"]
    proc = subprocess.run(
        [sys.executable, str(BRIDGE), "--event", "UserPromptSubmit", "--engine-root", str(root)],
        input=json.dumps({"session_id": "s-1", "prompt": "x\udc9dy"}),
        capture_output=True, text=True, cwd=tmp_path, env=env, timeout=30)
    server.thread.join(5)
    assert proc.returncode == 0
    assert json.loads(proc.stdout) == output
    assert server.request["params"]["payload"]["prompt"] == "x\udc9dy"
    assert server.request["params"]["env"]["BRIDGE_SURROGATE"] == "bad\udc9dbyte"


def _degraded(stdout: str) -> bool:
    """A miss answers the typed advisory, never a silent `{}`: the operator must see the hook degraded."""
    out = json.loads(stdout)
    return list(out) == ["systemMessage"] and out["systemMessage"].startswith("coordinator-external-session: degraded: ")


def test_no_server_is_a_typed_advisory_exit_zero(engine, tmp_path):
    root, _ = engine
    proc = run_bridge(root, cwd=tmp_path)
    assert proc.returncode == 0
    assert _degraded(proc.stdout)
    assert "warm engine endpoint" in json.loads(proc.stdout)["systemMessage"]
    assert "external session context unavailable" in proc.stderr


def test_error_response_is_a_typed_advisory(engine, tmp_path):
    root, token = engine
    server = FakeServer(root, token, {"jsonrpc": "2.0", "id": 1, "error": {"code": -32601, "message": "no op"}})
    proc = run_bridge(root, cwd=tmp_path)
    server.thread.join(5)
    assert proc.returncode == 0 and _degraded(proc.stdout)
    assert "external session context unavailable" in proc.stderr


def test_silent_server_misses_within_the_hook_deadline(engine, tmp_path):
    root, token = engine
    server = FakeServer(root, token, None)
    proc = run_bridge(root, cwd=tmp_path)
    server.thread.join(10)
    assert proc.returncode == 0 and _degraded(proc.stdout)
    assert "external session context unavailable" in proc.stderr
    import importlib.util
    spec = importlib.util.spec_from_file_location("coordinator_external_session_bridge", BRIDGE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert f"no warm response within {module.DEADLINE_SECS}s" in proc.stderr


@pytest.mark.parametrize("argv_event,stdin", [("NotAnEvent", "{}"), ("Stop", "[]"), ("Stop", "not json")])
def test_bad_input_is_a_typed_advisory(engine, tmp_path, argv_event, stdin):
    root, _ = engine
    proc = subprocess.run([sys.executable, str(BRIDGE), "--event", argv_event, "--engine-root", str(root)],
                          input=stdin, capture_output=True, text=True, cwd=tmp_path, timeout=30)
    assert proc.returncode == 0 and _degraded(proc.stdout)
    assert "external session context unavailable" in proc.stderr


def test_installed_command_without_engine_root_finds_the_registry_engine(engine, tmp_path):
    root, token = engine
    registry = tmp_path / "machine-local"
    registry.mkdir()
    (registry / "registry.local.toml").write_text(
        f"[repos]\nagent_klabauter = {json.dumps(str(root))}\n", encoding="utf-8")
    output = {"hookSpecificOutput": {"hookEventName": "Stop", "additionalContext": "ctx"}}
    server = FakeServer(root, token, {"jsonrpc": "2.0", "id": 1, "result": {"output": output}})
    env = {**os.environ, "COORDINATOR_ENGINE_ROOT": "", "MACHINE_LOCAL_REGISTRY_DIR": str(registry)}
    proc = subprocess.run([sys.executable, str(BRIDGE), "--event", "Stop"], input="{}",
                          capture_output=True, text=True, cwd=tmp_path, env=env, timeout=30)
    server.thread.join(5)
    assert proc.returncode == 0 and json.loads(proc.stdout) == output, proc.stderr


def test_bridge_imports_no_coordinator_core_module(engine, tmp_path):
    root, _ = engine
    proc = subprocess.run(
        [sys.executable, "-X", "importtime", str(BRIDGE), "--event", "Stop", "--engine-root", str(root)],
        input="{}", capture_output=True, text=True, cwd=tmp_path, timeout=30)
    assert _degraded(proc.stdout)
    imported = [line.rpartition("|")[2].strip() for line in proc.stderr.splitlines() if "|" in line]
    assert [name for name in imported if name.startswith("coordinator_core")] == []
