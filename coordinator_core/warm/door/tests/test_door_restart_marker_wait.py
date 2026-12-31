"""The doors queue behind a fresh `restart.marker` instead of failing open or spawning.

Mirrors `warm/handover.py :: RESTART_MARKER_NAME`. The POSIX door is built and driven for real:
a missing socket under a fresh marker is waited out, the socket retried once on release, and no
warm server is spawned meanwhile. A stale marker (past 10s) holds nothing. `door.c` is pinned at
source level here; its Windows build and run are C7's.
"""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

from coordinator_core.warm import breadcrumb, election, handover, skew
from coordinator_core.warm.door import build_posix
from coordinator_core.warm.tests.door_test_support import (
    DOOR_POSIX_C,
    DOOR_WINDOWS_C,
    FALLBACK_MARKER,
    read,
)

_SENTINEL_ENV = "DOOR_TEST_SPAWN_SENTINEL"
_WARM_REPLY = (
    '{"jsonrpc":"2.0","id":1,"result":'
    '{"stdout":"served-warm\\n","stderr":"","exit_code":0}}\n'
).encode("utf-8")

POSIX_ONLY = pytest.mark.skipif(os.name == "nt", reason="drives the POSIX door")


def test_marker_name_matches_the_handover_writer() -> None:
    assert handover.RESTART_MARKER_NAME == "restart.marker"
    for source in (read(DOOR_POSIX_C), read(DOOR_WINDOWS_C)):
        assert handover.RESTART_MARKER_NAME in source
        assert "DOOR_RESTART_MARKER_MAX_AGE_SECS 10.0" in source
        assert "DOOR_RESTART_WAIT_MS 10000" in source


def test_both_doors_clamp_the_restart_wait_and_refuse_to_spawn_under_it() -> None:
    for source in (read(DOOR_POSIX_C), read(DOOR_WINDOWS_C)):
        assert "door_hook_clamp_to_total(restart ?" in source
        spawn = source[source.index("1 iff this call claimed the boot stamp"):]
        gate = spawn[: spawn.index("warm.json.boot.lock")]
        assert "restart_marker_held" in gate


@pytest.fixture()
def arranged():
    base = Path(tempfile.mkdtemp(prefix="rm", dir="/tmp"))
    old_base = os.environ.get(breadcrumb.RUNTIME_BASE_ENV)
    os.environ[breadcrumb.RUNTIME_BASE_ENV] = str(base / "rb")
    try:
        root = base / "eng"
        (root / "coordinator_core" / "warm").mkdir(parents=True)
        (root / "coordinator_core" / "_engine_stamp").write_text(
            f"restart-marker-{os.getpid()}-{time.time_ns()}\n", encoding="utf-8"
        )
        (root / "coordinator_core" / "_engine_source_head").write_text(
            f"restart-marker-{os.getpid()}-{time.time_ns()}\n", encoding="utf-8"
        )
        (root / "coordinator" / "bin").mkdir(parents=True)
        (root / "coordinator" / "bin" / "coordinator-invoke.py").write_text(
            f"print({FALLBACK_MARKER!r})\nraise SystemExit(42)\n", encoding="utf-8"
        )
        sentinel = base / "spawned.sentinel"
        (root / "coordinator_core" / "warm" / "server.py").write_text(
            f"import os\nopen(os.environ[{_SENTINEL_ENV!r}], 'w').write('spawned')\n",
            encoding="utf-8",
        )
        root = root.resolve()
        door = base / "coordinator-invoke"
        build_posix.build(root, output=door)
        svc = breadcrumb.svc_dir(root)
        svc.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(svc.parent, 0o700)
        svc.mkdir(mode=0o700)
        os.chmod(svc, 0o700)
        sock_path = election.socket_path(skew.compute_client_token(root), engine_clone=root)
        yield root, door, svc, sentinel, sock_path
    finally:
        if old_base is None:
            os.environ.pop(breadcrumb.RUNTIME_BASE_ENV, None)
        else:
            os.environ[breadcrumb.RUNTIME_BASE_ENV] = old_base
        shutil.rmtree(base, ignore_errors=True)


def _run(door: Path, root: Path, sentinel: Path):
    env = dict(os.environ)
    env.pop("COORDINATOR_WARM", None)  # a caller's opt-out sends every door call cold
    env["COORDINATOR_DOOR_ENGINE_ROOT"] = str(root)
    env[_SENTINEL_ENV] = str(sentinel)
    env.pop("COORDINATOR_DOOR_STDIN_MODE", None)
    env.pop("COORDINATOR_WARM", None)
    started = time.monotonic()
    proc = subprocess.run(
        [str(door), "ping"], input=b"", capture_output=True, env=env, timeout=60, cwd=str(root),
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return proc, time.monotonic() - started


def _hold(svc: Path, age_secs: float = 0.0) -> Path:
    marker = svc / handover.RESTART_MARKER_NAME
    marker.write_bytes(b"")
    if age_secs:
        stamp = time.time() - age_secs
        os.utime(marker, (stamp, stamp))
    return marker


def _serve_once(sock_path: Path, out: dict) -> socket.socket:
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(sock_path))
    srv.listen(1)
    srv.settimeout(15)

    def serve() -> None:
        try:
            conn, _ = srv.accept()
            data = b""
            conn.settimeout(5)
            while b"\n" not in data:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                data += chunk
            out["request"] = data
            conn.sendall(_WARM_REPLY)
            conn.close()
        except OSError:
            pass

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    out["thread"] = thread
    return srv


@POSIX_ONLY
def test_restart_marker_released_mid_wait_retries_the_socket_and_spawns_nothing(arranged) -> None:
    root, door, svc, sentinel, sock_path = arranged
    marker = _hold(svc)
    out: dict = {}
    holder: dict = {}

    def release() -> None:
        holder["srv"] = _serve_once(sock_path, out)
        marker.unlink()

    timer = threading.Timer(0.3, release)
    timer.start()
    try:
        proc, elapsed = _run(door, root, sentinel)
    finally:
        timer.join()
        srv = holder.get("srv")
        if srv is not None:
            srv.close()
    assert out.get("request"), "door did not retry the socket after the restart marker released"
    assert proc.stdout == b"served-warm\n"
    assert elapsed >= 0.25
    time.sleep(1.0)
    assert not sentinel.exists(), "door spawned a warm server under a held restart marker"


@POSIX_ONLY
def test_stale_restart_marker_holds_nothing_and_the_door_respawns(arranged) -> None:
    root, door, svc, sentinel, _ = arranged
    _hold(svc, age_secs=60)
    proc, elapsed = _run(door, root, sentinel)
    assert FALLBACK_MARKER.encode() in proc.stdout
    assert elapsed < 5.0
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline and not sentinel.exists():
        time.sleep(0.05)
    assert sentinel.exists(), "a stale restart marker still blocked the spawn"


@POSIX_ONLY
def test_fresh_restart_marker_queues_the_door_and_spawns_nothing_while_held(arranged) -> None:
    root, door, svc, sentinel, _ = arranged
    marker = _hold(svc)
    env = dict(os.environ)
    env.pop("COORDINATOR_WARM", None)  # a caller's opt-out sends every door call cold
    env["COORDINATOR_DOOR_ENGINE_ROOT"] = str(root)
    env[_SENTINEL_ENV] = str(sentinel)
    proc = subprocess.Popen(
        [str(door), "ping"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, env=env, cwd=str(root),
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        time.sleep(1.5)
        assert proc.poll() is None, "door did not queue behind a fresh restart marker"
        assert not sentinel.exists(), "door spawned a warm server under a held restart marker"
        marker.unlink()
        out, _ = proc.communicate(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
    assert FALLBACK_MARKER.encode() in out
