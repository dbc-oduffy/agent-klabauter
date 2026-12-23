"""warm.request_status reaches a resident engine, and the durable journal, from a fresh CLI.

The engine side is the real accept path (`server._handle_connection` over a real `AckStore`)
behind a real named pipe (Windows) or unix socket; the caller is a fresh `coordinator_core.invoke`
process with warm off, which lands on the cold handler exactly as a CLI whose client declined the
warm door does.

Run: python -m pytest coordinator_core/ops/tests/test_warm_request_status_resident.py -q
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import uuid
from pathlib import Path

import pytest

from coordinator_core.warm import breadcrumb, dispatch_ack, server
from coordinator_core.warm.engine_root import current_engine_clone

pytestmark = [pytest.mark.spawns_process]

_REPO = Path(__file__).resolve().parents[3]
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class _SkewFree:
    def is_skewed(self, client_token: str) -> bool:
        return False

    def is_token_skewed(self, client_token: str) -> bool:
        return False


def _never_dispatch(*_a, **_k):  # pragma: no cover
    raise AssertionError("a poll must never reach dispatch()")


def _serve(io) -> None:
    server._handle_connection(
        io,
        version_state=_SkewFree(),
        server_sha="x",
        close_listener=lambda: None,
        drain=lambda: None,
        in_flight=server.InFlightCounter(),
        dispatch=_never_dispatch,
    )


class _WinPipeIO:
    """File-like over a connected named-pipe handle: what `_handle_connection` reads and writes."""

    def __init__(self, handle) -> None:
        self._handle = handle
        self._buf = b""

    def readline(self) -> bytes:
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        while b"\n" not in self._buf:
            chunk = ctypes.create_string_buffer(65536)
            got = wintypes.DWORD(0)
            if not k32.ReadFile(self._handle, chunk, 65536, ctypes.byref(got), None) or got.value == 0:
                break
            self._buf += chunk.raw[: got.value]
        line, sep, rest = self._buf.partition(b"\n")
        self._buf = rest
        return line + sep

    def write(self, data: bytes) -> None:
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        wrote = wintypes.DWORD(0)
        k32.WriteFile(self._handle, data, len(data), ctypes.byref(wrote), None)

    def flush(self) -> None:
        pass

    def close(self) -> None:
        import ctypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.FlushFileBuffers(self._handle)
        k32.DisconnectNamedPipe(self._handle)
        k32.CloseHandle(self._handle)


def _listen_windows(endpoint: str, stop: threading.Event) -> None:
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateNamedPipeW.restype = wintypes.HANDLE
    k32.CreateNamedPipeW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
        wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
    ]
    k32.ConnectNamedPipe.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
    k32.ReadFile.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p, ctypes.c_void_p]
    k32.WriteFile.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p, ctypes.c_void_p]
    k32.FlushFileBuffers.argtypes = [wintypes.HANDLE]
    k32.DisconnectNamedPipe.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    duplex, byte_wait, unlimited = 0x3, 0x0, 255
    while not stop.is_set():
        handle = k32.CreateNamedPipeW(endpoint, duplex, byte_wait, unlimited, 65536, 65536, 0, None)
        if handle in (None, ctypes.c_void_p(-1).value):
            return
        if not k32.ConnectNamedPipe(handle, None) and ctypes.get_last_error() != 535:
            k32.CloseHandle(handle)
            continue
        if stop.is_set():
            k32.CloseHandle(handle)
            return
        threading.Thread(target=_serve, args=(_WinPipeIO(handle),), daemon=True).start()


def _listen_unix(endpoint: str, stop: threading.Event) -> None:
    import socket

    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(endpoint)
    listener.listen(8)
    listener.settimeout(0.2)
    while not stop.is_set():
        try:
            conn, _ = listener.accept()
        except socket.timeout:
            continue
        threading.Thread(target=_serve, args=(conn.makefile("rwb"),), daemon=True).start()
    listener.close()


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    base = tmp_path / "rt"
    monkeypatch.setenv("COORDINATOR_WARM_RUNTIME_BASE", str(base))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    return base


@pytest.fixture
def resident_engine(runtime, tmp_path, monkeypatch):
    """A live accept loop over a real endpoint with a breadcrumb naming it, and its `AckStore`."""
    store = dispatch_ack.AckStore(boot_ns=0)
    monkeypatch.setattr(server, "_ack_store", store)
    token = "resident-token"
    if sys.platform == "win32":
        endpoint = rf"\\.\pipe\wrs-resident-{uuid.uuid4().hex}.{token}"
        listen = _listen_windows
    else:
        # AF_UNIX caps the path near 104 bytes on macOS; a pytest tmp_path is longer.
        sock_dir = tempfile.mkdtemp(prefix="wrs-", dir="/tmp")
        endpoint = f"{sock_dir}/{token}.sock"
        listen = _listen_unix
    stop = threading.Event()
    thread = threading.Thread(target=listen, args=(endpoint, stop), daemon=True)
    thread.start()
    breadcrumb.write_breadcrumb(
        pipe=endpoint, pid=os.getpid() + 1, stable_pid_start_epoch=0, engine_sha=None,
        engine_root=current_engine_clone(),
    )
    yield store
    stop.set()
    if sys.platform != "win32":
        thread.join(timeout=5)
        shutil.rmtree(sock_dir, ignore_errors=True)


def _fresh_cli_poll(tmp_path: Path, runtime: Path, key: str) -> dict:
    """`coordinator-invoke --repo <other repo> warm.request_status ... --bare` in a fresh process."""
    other_repo = tmp_path / "other-repo"
    other_repo.mkdir(exist_ok=True)
    env = {
        **os.environ,
        "COORDINATOR_WARM": "0",
        "COORDINATOR_WARM_RUNTIME_BASE": str(runtime),
        "COORDINATOR_SETTINGS_HOME": str(tmp_path / "settings"),
    }
    proc = subprocess.run(
        [sys.executable, "-m", "coordinator_core.invoke", "--repo", str(other_repo),
         "warm.request_status", json.dumps({"key": key}), "--bare"],
        cwd=str(_REPO), env=env, capture_output=True, text=True, timeout=120,
        creationflags=_NO_WINDOW,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_fresh_cli_reaches_the_resident_engine_and_reads_the_keys_state(resident_engine, runtime, tmp_path):
    key = dispatch_ack.mint_key()
    assert resident_engine.admit(key, "ceremony.commit_v2")

    answer = _fresh_cli_poll(tmp_path, runtime, key)

    assert answer["state"] == dispatch_ack.STATE_EXECUTING
    assert answer["engine_pid"] == os.getpid()  # the serving engine, not the fresh CLI process
    assert answer.get("reason") != dispatch_ack.REASON_NO_RESIDENT_ENGINE


def test_fresh_cli_reads_a_terminal_state_the_engine_holds(resident_engine, runtime, tmp_path):
    key = dispatch_ack.mint_key()
    assert resident_engine.admit(key, "ceremony.commit_v2")
    resident_engine.stamp(key, dispatch_ack.OUTCOME_RESULT, result={"sha": "a" * 40})

    answer = _fresh_cli_poll(tmp_path, runtime, key)

    assert answer["state"] == dispatch_ack.STATE_FINISHED
    assert answer["outcome"] == dispatch_ack.OUTCOME_RESULT
    assert answer["engine_pid"] == os.getpid()


def test_no_engine_answers_but_the_journal_holds_the_terminal_state(runtime, tmp_path):
    key = dispatch_ack.mint_key()
    journal = dispatch_ack.journal_dir_under(breadcrumb.svc_dir(current_engine_clone()))
    assert dispatch_ack.record_outcome(journal, key, dispatch_ack.OUTCOME_RESULT, result={"sha": "b" * 40})

    answer = _fresh_cli_poll(tmp_path, runtime, key)

    assert answer["state"] == dispatch_ack.STATE_FINISHED
    assert answer["outcome"] == dispatch_ack.OUTCOME_RESULT
    assert answer["engine_pid"] is None


def test_neither_engine_nor_journal_keeps_no_resident_engine_never_not_received(runtime, tmp_path):
    answer = _fresh_cli_poll(tmp_path, runtime, dispatch_ack.mint_key())

    assert answer["state"] == dispatch_ack.STATE_UNKNOWABLE
    assert answer["reason"] == dispatch_ack.REASON_NO_RESIDENT_ENGINE
    assert answer["engine_pid"] is None


def test_a_dead_endpoint_in_the_breadcrumb_falls_back_without_hanging(runtime, tmp_path):
    breadcrumb.write_breadcrumb(
        pipe=str(tmp_path / "gone.sock") if sys.platform != "win32" else r"\\.\pipe\wrs-gone-endpoint.tok",
        pid=os.getpid() + 1, stable_pid_start_epoch=0, engine_sha=None, engine_root=current_engine_clone(),
    )

    answer = _fresh_cli_poll(tmp_path, runtime, dispatch_ack.mint_key())

    assert answer["reason"] == dispatch_ack.REASON_NO_RESIDENT_ENGINE
