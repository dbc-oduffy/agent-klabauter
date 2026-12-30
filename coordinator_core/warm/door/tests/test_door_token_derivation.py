"""The native door derives its token from `_engine_source_head` and names -32011 token-skew in its fail-open log.

The POSIX door is compiled from source into a scratch directory and run against a fake unix-socket server, so
the token the C code computes is checked against `skew.compute_client_token` by where it dials.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import threading
from pathlib import Path

import pytest

from coordinator_core.warm import client, skew
from coordinator_core.warm.tests.test_door_read_deadline_posix import (
    _FALLBACK_EXIT,
    _FALLBACK_MARKER,
    _make_socket_dir,
    _make_stub_engine_root,
    _socket_path_for,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.warm_tier]

_DOOR_DIR = Path(__file__).resolve().parents[1]
_POSIX = pytest.mark.skipif(os.name == "nt", reason="door_posix is a macOS/Linux binary")
_CC = shutil.which("cc") or shutil.which("gcc") or shutil.which("clang")

_SUCCESS = b'{"jsonrpc":"2.0","id":1,"result":{"stdout":"warm-hit\\n","stderr":"","exit_code":0}}\n'
_SKEW_MESSAGE = (
    "token-skew: client token derives from _engine_stamp, server token from _engine_source_head; "
    + skew.TOKEN_SKEW_REMEDY
)
_TOKEN_SKEW = json.dumps(
    {"jsonrpc": "2.0", "id": 1, "error": {"code": client.ENGINE_TOKEN_SKEW, "message": _SKEW_MESSAGE}}
).encode() + b"\n"


@pytest.fixture(scope="module")
def door_bin(tmp_path_factory: pytest.TempPathFactory) -> Path:
    if _CC is None or os.name == "nt":
        pytest.skip("needs a C compiler and a POSIX host")
    out = tmp_path_factory.mktemp("door-build") / "door"
    subprocess.run(
        [_CC, "-O2", "-std=c11", "-DPYTHON_BIN=\"python3\"", "-o", str(out),
         str(_DOOR_DIR / "door_posix.c"), str(_DOOR_DIR / "door_core.c")],
        check=True, capture_output=True, timeout=240,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return out


@pytest.fixture
def scratch() -> Path:
    base = Path(tempfile.mkdtemp(prefix="dtd", dir="/tmp")).resolve()
    yield base
    shutil.rmtree(base, ignore_errors=True)


class _Server:
    def __init__(self, sock_path: Path, reply: bytes) -> None:
        _make_socket_dir(sock_path)
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.bind(str(sock_path))
        os.chmod(sock_path, 0o600)
        self.sock.listen(4)
        self.sock.settimeout(20)
        self.requests: list[bytes] = []
        self._reply = reply
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        try:
            conn, _ = self.sock.accept()
        except OSError:
            return
        with conn:
            data = b""
            while b"\n" not in data:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                data += chunk
            self.requests.append(data)
            conn.sendall(self._reply)

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass
        self._thread.join(timeout=5)


def _root(scratch: Path) -> Path:
    root = _make_stub_engine_root(scratch)
    (root / "coordinator_core" / "_engine_stamp").write_bytes(b"door-token-stamp-bytes\n")
    return root


def _run(door: Path, root: Path, base: Path, home: Path) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.startswith("COORDINATOR_")}
    env.update(
        COORDINATOR_DOOR_ENGINE_ROOT=str(root),
        COORDINATOR_WARM_RUNTIME_BASE=str(base),
        COORDINATOR_SETTINGS_HOME=str(home),
    )
    exe = door.parent / "door"
    return subprocess.run([str(exe), "ping"], capture_output=True, text=True, env=env, timeout=60, cwd=str(root), creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


@_POSIX
def test_door_dials_the_source_head_derived_socket(door_bin: Path, scratch: Path) -> None:
    root = _root(scratch)
    path = _socket_path_for(scratch / "rt", root)
    assert skew.compute_client_token(root) == skew.stamp_token((root / "coordinator_core" / "_engine_source_head").read_bytes())
    server = _Server(path, _SUCCESS)
    try:
        result = _run(door_bin, root, scratch / "rt", scratch / "home")
    finally:
        server.close()
    assert result.returncode == 0, result.stderr
    assert "warm-hit" in result.stdout
    assert len(server.requests) == 1


@_POSIX
def test_door_does_not_dial_the_stamp_derived_socket(door_bin: Path, scratch: Path) -> None:
    from coordinator_core.warm import election

    root = _root(scratch)
    live_path = _socket_path_for(scratch / "rt", root)
    legacy = skew.stamp_token((root / "coordinator_core" / "_engine_stamp").read_bytes())
    assert legacy != skew.compute_client_token(root)
    legacy_path = live_path.parent / f"{legacy}{election.SOCKET_SUFFIX}"
    server = _Server(legacy_path, _SUCCESS)
    try:
        result = _run(door_bin, root, scratch / "rt", scratch / "home")
    finally:
        server.close()
    assert server.requests == []
    assert _FALLBACK_MARKER in result.stdout
    assert result.returncode == _FALLBACK_EXIT


@_POSIX
def test_token_skew_reply_goes_cold_and_the_fail_open_log_names_token_skew_and_remedy(
    door_bin: Path, scratch: Path
) -> None:
    root = _root(scratch)
    server = _Server(_socket_path_for(scratch / "rt", root), _TOKEN_SKEW)
    home = scratch / "home"
    home.mkdir()
    try:
        result = _run(door_bin, root, scratch / "rt", home)
    finally:
        server.close()
    assert len(server.requests) == 1
    assert _FALLBACK_MARKER in result.stdout
    assert result.returncode == _FALLBACK_EXIT
    log = (home / "state" / "door-fail-open.log").read_text(encoding="utf-8")
    assert "kind=token-skew" in log
    assert skew.TOKEN_SKEW_REMEDY in log


@_POSIX
def test_a_generic_undispatched_error_is_not_classed_token_skew(door_bin: Path, scratch: Path) -> None:
    root = _root(scratch)
    refusal = b'{"jsonrpc":"2.0","id":1,"error":{"code":-32601,"message":"Method not found"}}\n'
    server = _Server(_socket_path_for(scratch / "rt", root), refusal)
    home = scratch / "home"
    home.mkdir()
    try:
        result = _run(door_bin, root, scratch / "rt", home)
    finally:
        server.close()
    assert result.returncode == _FALLBACK_EXIT
    log_path = home / "state" / "door-fail-open.log"
    assert "token-skew" not in (log_path.read_text(encoding="utf-8") if log_path.exists() else "")


@pytest.mark.skipif(_CC is None, reason="needs a C compiler")
def test_core_classifies_minus_32011_as_provably_undispatched_token_skew(tmp_path: Path) -> None:
    harness = tmp_path / "h.c"
    harness.write_text(
        '#include <stdio.h>\n#include <string.h>\n#include "door_core.h"\n'
        "int main(void) {\n"
        '  printf("%d\\n", is_provably_undispatched(JSONRPC_ENGINE_TOKEN_SKEW));\n'
        '  printf("%d\\n", door_relays_server_error(JSONRPC_ENGINE_TOKEN_SKEW));\n'
        '  printf("%d\\n", JSONRPC_ENGINE_TOKEN_SKEW);\n'
        '  printf("%s\\n", door_hook_failure_kind_name(door_hook_failure_kind("server error -32011: token-skew: x")));\n'
        '  printf("%s\\n", door_hook_failure_kind_name(door_hook_failure_kind("server error -32601: Method not found")));\n'
        "  char d[512]; door_format_token_skew_detail(d, sizeof d, NULL); printf(\"%s\\n\", d);\n"
        "  return 0;\n}\n",
        encoding="utf-8",
    )
    exe = tmp_path / "h"
    subprocess.run(
        [_CC, "-std=c11", f"-I{_DOOR_DIR}", "-o", str(exe), str(harness), str(_DOOR_DIR / "door_core.c")],
        check=True, capture_output=True, timeout=120,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    lines = subprocess.run([str(exe)], capture_output=True, text=True, timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout.splitlines()
    assert lines == ["1", "0", "-32011", "token-skew", "error", "token-skew: " + skew.TOKEN_SKEW_REMEDY]


def test_header_code_equals_the_client_code_and_both_doors_hash_source_head() -> None:
    header = (_DOOR_DIR / "door_core.h").read_text(encoding="utf-8")
    match = re.search(r"#define\s+JSONRPC_ENGINE_TOKEN_SKEW\s+\((-?\d+)\)", header)
    assert match and int(match.group(1)) == client.ENGINE_TOKEN_SKEW
    for name, fragment in (("door_posix.c", "_engine_source_head"), ("door.c", "_engine_source_head")):
        source = (_DOOR_DIR / name).read_text(encoding="utf-8")
        assert fragment in source
        assert "_engine_stamp\", engine_root)" not in source
