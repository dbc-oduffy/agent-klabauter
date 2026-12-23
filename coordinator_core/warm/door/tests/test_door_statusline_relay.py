"""A door named `statusline` sends its stdin warm in `params.stdin` and, on any
fallback, feeds the cold child the same bytes while stdout carries only a line.

Windows legs drive a locally built `door.exe`; the POSIX legs compile
`door_posix.c` and are skipped on Windows, where only the source legs cover it.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from pathlib import Path

import pytest

from coordinator_core.warm.tests.door_test_support import (
    DOOR_POSIX_C,
    DOOR_WINDOWS_C,
    ReplyingServer,
    make_stub_engine_root,
    pipe_name_for,
    read,
)
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.warm_tier]

_PAYLOAD = b'{"session_id":"s","model":{"id":"m"},\n"note":"\\"quoted\\""}\n'
# Larger than any pipe buffer: a write made before the child starts would deadlock.
_LARGE_PAYLOAD = b'{"pad":"' + b"x" * 1_000_000 + b'"}'


def _success(stdout: str, exit_code: int = 0) -> bytes:
    return (
        json.dumps(
            {"jsonrpc": "2.0", "id": 1,
             "result": {"stdout": stdout, "stderr": "", "exit_code": exit_code}},
            separators=(",", ":"),
        )
        + "\n"
    ).encode("utf-8")


def _error(code: int) -> bytes:
    return (
        json.dumps(
            {"jsonrpc": "2.0", "id": 1, "error": {"code": code, "message": "no"}},
            separators=(",", ":"),
        )
        + "\n"
    ).encode("utf-8")


def _cold_line(payload: bytes) -> str:
    return f"COLD {len(payload)} {hashlib.sha256(payload).hexdigest()}"


_FAILURES = {
    "pool_not_started": _error(-32010),
    "indeterminate": _error(-32004),
    "internal_error": _error(-32603),
    "method_not_found": _error(-32601),
    "malformed": b"not json\n",
    "no_reply": b"",
    "served_exit_75_no_line": _success("", 75),
    "render_raised": _success("", 1),
}


def _stub_root(tmp_path: Path) -> Path:
    root = make_stub_engine_root(tmp_path)
    (root / "coordinator" / "bin" / "statusline.py").write_text(
        "import hashlib, sys\n"
        "data = sys.stdin.buffer.read()\n"
        "print('COLD', len(data), hashlib.sha256(data).hexdigest())\n",
        encoding="utf-8",
    )
    return root


def _env(root: Path, **extra: str) -> "dict[str, str]":
    env = dict(os.environ)
    env["COORDINATOR_DOOR_ENGINE_ROOT"] = str(root)
    env["COORDINATOR_SETTINGS_HOME"] = str(root / "settings-home")
    env.pop("COORDINATOR_DOOR_STDIN_MODE", None)
    env.pop("COORDINATOR_WARM", None)
    env.update(extra)
    return env


def _run(door: Path, root: Path, payload: bytes, env: "dict[str, str]") -> subprocess.CompletedProcess:
    return subprocess.run(
        [str(door)], input=payload, capture_output=True, env=env, timeout=60,
        cwd=str(root), **no_console_creationflags(),
    )


def _lines(proc: subprocess.CompletedProcess) -> "list[str]":
    return proc.stdout.decode("utf-8").splitlines()


@pytest.mark.parametrize("source", [DOOR_WINDOWS_C, DOOR_POSIX_C], ids=lambda p: p.name)
def test_both_doors_relay_by_the_shared_predicate(source: Path) -> None:
    text = read(source)
    main_at = text.index("int main")
    relay_at = text.index("door_basename_relays_stdin(", main_at)
    assert text.index("door_env_warm_is_falsy()", main_at) < relay_at
    assert relay_at < text.index("g_relay_mode = 1;", main_at)


# -- Windows ------------------------------------------------------------------

windows_only = pytest.mark.skipif(os.name != "nt", reason="door.exe is a Windows binary")


@pytest.fixture(scope="module")
def built_door(tmp_path_factory) -> Path:
    from coordinator_core.warm.door import build

    root = make_stub_engine_root(tmp_path_factory.mktemp("relay-build"))
    try:
        compiler = build._find_compiler(None)
    except RuntimeError as exc:
        pytest.skip(str(exc))
    output = root / "door.exe"
    build.build(root, compiler=compiler[1], output=output, windowless=False)
    return output


@pytest.fixture
def statusline(tmp_path: Path, built_door: Path):
    root = _stub_root(tmp_path)
    door = root / "statusline.exe"
    shutil.copy2(built_door, door)
    return door, root


def _exchange(door: Path, root: Path, payload: bytes, reply: bytes):
    server = ReplyingServer(pipe_name_for(root), reply)
    try:
        proc = _run(door, root, payload, _env(root))
    finally:
        server.close()
    return proc, server


@windows_only
def test_the_payload_goes_warm_and_the_line_comes_back(statusline) -> None:
    door, root = statusline
    proc, server = _exchange(door, root, _PAYLOAD, _success("warm line\n"))

    request = json.loads(server.request)
    assert request["params"]["stdin"] == _PAYLOAD.decode("utf-8")
    assert request["params"]["entrypoint"] == "statusline"
    assert proc.stdout == b"warm line\n"
    assert proc.returncode == 0


@windows_only
@pytest.mark.parametrize("payload", [_PAYLOAD, _LARGE_PAYLOAD, b""], ids=["small", "large", "empty"])
def test_no_server_refeeds_the_cold_child_the_same_bytes(statusline, payload: bytes) -> None:
    door, root = statusline
    proc = _run(door, root, payload, _env(root))

    assert _lines(proc) == [_cold_line(payload)]
    assert proc.returncode == 0


@windows_only
def test_the_warm_hatch_leaves_stdin_untouched_for_python(statusline) -> None:
    door, root = statusline
    proc = _run(door, root, _PAYLOAD, _env(root, COORDINATOR_WARM="0"))

    assert _lines(proc) == [_cold_line(_PAYLOAD)]


@windows_only
@pytest.mark.parametrize("failure", sorted(_FAILURES))
def test_every_post_delivery_failure_goes_cold_once(statusline, failure: str) -> None:
    door, root = statusline
    proc, server = _exchange(door, root, _PAYLOAD, _FAILURES[failure])

    assert b'"invoke.from_argv"' in server.request
    assert _lines(proc) == [_cold_line(_PAYLOAD)]
    assert proc.returncode == 0


class _SilentServer(ReplyingServer):
    """Reads the request frame, then neither replies nor closes until `close`."""

    def _serve(self) -> None:
        try:
            self._winapi.ConnectNamedPipe(self._handle, False)
            while b"\n" not in self.request:
                chunk, _ = self._winapi.ReadFile(self._handle, 65536)
                if not chunk:
                    return
                self.request += chunk
        except OSError:
            pass


@windows_only
def test_a_silent_server_goes_cold_at_the_relay_deadline(statusline) -> None:
    door, root = statusline
    server = _SilentServer(pipe_name_for(root), b"")
    try:
        started = time.monotonic()
        proc = _run(door, root, _PAYLOAD, _env(root))
        elapsed = time.monotonic() - started
    finally:
        server.close()

    assert b'"invoke.from_argv"' in server.request
    assert _lines(proc) == [_cold_line(_PAYLOAD)]
    # Past the 500 ms relay bound, far short of the 40 s general one.
    assert 0.5 <= elapsed < 20.0


@windows_only
def test_a_host_argument_and_non_ascii_payload_are_relayed(statusline) -> None:
    door, root = statusline
    payload = '{"session_id":"s","note":"\u00e9 \u00b7 \u2588"}'
    server = ReplyingServer(pipe_name_for(root), _success("warm line\n"))
    try:
        proc = subprocess.run(
            [str(door), "grok"], input=payload.encode("utf-8"), capture_output=True,
            env=_env(root), timeout=60, cwd=str(root), **no_console_creationflags(),
        )
    finally:
        server.close()

    params = json.loads(server.request)["params"]
    assert params["argv"] == ["grok"]
    assert params["stdin"] == payload
    assert proc.stdout == b"warm line\n"


@windows_only
def test_an_oversize_payload_prints_nothing(statusline) -> None:
    door, root = statusline
    proc = _run(door, root, b"x" * (1024 * 1024 + 1), _env(root))

    assert proc.stdout == b""
    assert proc.returncode == 0


# -- POSIX --------------------------------------------------------------------

posix_only = pytest.mark.skipif(os.name == "nt", reason="door_posix is a macOS/Linux binary")


class _OneShotSocket:
    def __init__(self, path: Path, reply: bytes) -> None:
        self.request = b""
        self._reply = reply
        self._path = path
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.bind(str(path))
        self._sock.listen(1)
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        try:
            conn, _ = self._sock.accept()
            with conn:
                while b"\n" not in self.request:
                    chunk = conn.recv(65536)
                    if not chunk:
                        return
                    self.request += chunk
                conn.sendall(self._reply)
        except OSError:
            pass

    def close(self) -> None:
        self._thread.join(timeout=10)
        self._sock.close()
        self._path.unlink(missing_ok=True)


@pytest.fixture
def posix_statusline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from coordinator_core.benchmarks.isolated_clone import rmtree_or_raise
    from coordinator_core.warm import breadcrumb
    from coordinator_core.warm.door import build_posix

    root = _stub_root(tmp_path)
    door = tmp_path / "build" / "statusline"
    built = build_posix.build(root, output=tmp_path / "build" / "door")
    shutil.copy2(built, door)
    # A short base: the socket path must fit sun_path.
    base = Path(os.path.realpath(tempfile.mkdtemp(prefix="sl-", dir="/tmp")))
    monkeypatch.setenv(breadcrumb.RUNTIME_BASE_ENV, str(base))
    monkeypatch.setenv("COORDINATOR_WARM_RUNTIME_BASE", str(base))
    try:
        yield door, root
    finally:
        rmtree_or_raise(base, label="statusline-relay-runtime-base")


@posix_only
@pytest.mark.parametrize("payload", [_PAYLOAD, _LARGE_PAYLOAD], ids=["small", "large"])
def test_posix_no_server_refeeds_the_cold_child(posix_statusline, payload: bytes) -> None:
    door, root = posix_statusline
    proc = _run(door, root, payload, _env(root))

    assert _lines(proc) == [_cold_line(payload)]


@posix_only
@pytest.mark.parametrize("reply", [_success("warm line\n"), *_FAILURES.values()],
                         ids=["success", *_FAILURES])
def test_posix_warm_line_or_one_cold_run(posix_statusline, reply: bytes) -> None:
    from coordinator_core.warm import election, skew

    door, root = posix_statusline
    sock_path = election.socket_path(skew.compute_client_token(root), engine_clone=root)
    sock_path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(sock_path.parent, 0o700)
    os.chmod(sock_path.parent.parent, 0o755)
    server = _OneShotSocket(sock_path, reply)
    try:
        proc = _run(door, root, _PAYLOAD, _env(root))
    finally:
        server.close()

    assert json.loads(server.request)["params"]["stdin"] == _PAYLOAD.decode("utf-8")
    expected = "warm line" if reply == _success("warm line\n") else _cold_line(_PAYLOAD)
    assert _lines(proc) == [expected]
