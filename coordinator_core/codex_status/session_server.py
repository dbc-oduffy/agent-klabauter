"""Private per-launch Codex app-server companion and its per-session socket record.

A standard interactive Codex launch is embedded, so no app-server holds its thread and the status
title cannot name it. `start` spawns a detached companion that owns one private `codex app-server`
on a unix socket, finds the launch's root thread, registers and titles it, and dies with its host.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import importlib
import importlib.util
import json
import os
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

from coordinator_core._settings_home import settings_home
from coordinator_core.win_portability import leaf_spawn_creationflags

SOCK_ENV = "COORDINATOR_CODEX_SESSION_SOCK"
HOST_PID_ENV = "COORDINATOR_CODEX_HOST_PID"
SOCK_PATH_LIMIT = 100  # external-constraint: sun_path is 104 bytes on macOS, 108 on Linux
POLL_SECONDS = 0.5
CONCURRENCY_KEY = "agents.max_concurrent_threads_per_session"
CONCURRENCY_DEFAULT = f"{CONCURRENCY_KEY}=8"
_ENGINE_ROOT = Path(__file__).resolve().parents[2]
_BIN_DIR = _ENGINE_ROOT / "coordinator" / "bin"


def directory_port_file(codex_home: Path, cwd: str | Path) -> Path:
    key = os.path.normcase(os.path.realpath(cwd))
    return codex_home / "app-server-control" / f"ws-port-{hashlib.sha256(key.encode()).hexdigest()[:16]}"


def read_directory_port(cwd: str) -> int | None:
    if os.name != "nt":
        return None
    codex_home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    try:
        with directory_port_file(codex_home, cwd).open(encoding="ascii") as handle:
            port = int(handle.read(16).strip())
    except (OSError, ValueError):
        return None
    return port if 0 < port <= 65535 else None


def _proc() -> object:
    """The harness process helpers (`proc_start`, `pid_alive`), loaded off the vendored bin dir."""
    if "_unimatrix" not in sys.modules and str(_BIN_DIR) not in sys.path:
        sys.path.insert(0, str(_BIN_DIR))
    return importlib.import_module("_unimatrix.proc")


def _records_dir() -> Path:
    return settings_home() / "state" / "codex-status"


def _record_path(sid: object) -> Path | None:
    try:
        return _records_dir() / f"{uuid.UUID(str(sid))}.session-server.json"
    except ValueError:
        return None


def write_record(sid: str, sock: str, host_pid: int, host_start: str) -> None:
    """Publish the private server's socket for one session id, by temp file and os.replace."""
    path = _record_path(sid)
    if path is None:
        raise ValueError(f"not a session uuid: {sid!r}")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps({"sock": sock, "host_pid": host_pid, "host_start": host_start}), encoding="utf-8")
    os.replace(tmp, path)


def host_alive(host_pid: int, host_start: str) -> bool:
    """True while the process with this pid still has the recorded start stamp."""
    proc = _proc()
    try:
        return bool(proc.pid_alive(host_pid)) and proc.proc_start(host_pid) == host_start
    except OSError:
        return False


def _daemon_listener(sock: str) -> str | None:
    """The socket Codex itself listens on for ``--listen unix://<sock>``, when this user owns it, else None.

    external-constraint: Codex binds ``/tmp/codex-daemon-<uid>/<sha256 of the requested path>`` and only links the
    requested path to it, so a deleted session folder leaves the server reachable here."""
    if os.name == "nt":
        return None
    path = f"/tmp/codex-daemon-{os.getuid()}/{hashlib.sha256(os.fsencode(sock)).hexdigest()}"
    try:
        info = os.lstat(path)
    except OSError:
        return None
    return path if stat.S_ISSOCK(info.st_mode) and info.st_uid == os.getuid() else None


def read_record(sid: object) -> dict | None:
    """The live record for a session id, or None for a non-uuid, malformed, dead-host or missing-socket record.

    A recorded path that is gone while Codex's own listener stands yields that listener as ``sock`` plus ``relocated``."""
    path = _record_path(sid)
    if path is None:
        return None
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
        sock, pid, start = record["sock"], record["host_pid"], record["host_start"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if (not isinstance(sock, str) or not isinstance(pid, int) or isinstance(pid, bool)
            or not isinstance(start, str) or not host_alive(pid, start)):
        return None
    if os.path.exists(sock):
        return {"sock": sock, "host_pid": pid, "host_start": start}
    listener = _daemon_listener(sock)
    return {"sock": listener, "host_pid": pid, "host_start": start, "relocated": True} if listener else None


def drop_records(sock: str) -> None:
    """Remove every record naming this socket; unreadable records are left alone."""
    for path in _records_dir().glob("*.session-server.json"):
        try:
            if json.loads(path.read_text(encoding="utf-8")).get("sock") == sock:
                path.unlink()
        except (OSError, ValueError, AttributeError):
            continue


def _socket_accepts(sock: str) -> bool:
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        probe.settimeout(0.2)
        probe.connect(sock)
        return True
    except OSError:
        return False
    finally:
        probe.close()


def _stop_group(proc: subprocess.Popen) -> None:
    for sig, wait in ((signal.SIGTERM, 3.0), (signal.SIGKILL, 3.0)):
        try:
            os.killpg(proc.pid, sig)
        except OSError:
            return
        try:
            proc.wait(wait)
            return
        except subprocess.TimeoutExpired:
            continue


def start(codex: str, host_pid: int, env: dict, ready_seconds: float, concurrency: str | None = None) -> str:
    """Spawn the detached companion for host_pid and return its socket once it accepts connections.

    `concurrency` is the `key=value` the private app-server starts with (default `CONCURRENCY_DEFAULT`).

    Raises RuntimeError (companion stopped, directory removed) when the socket cannot be made ready.
    """
    if sys.platform == "win32":
        raise RuntimeError("the private app-server needs a unix socket; Windows keeps its direct launch")
    try:
        host_start = _proc().proc_start(host_pid)
    except OSError as exc:
        raise RuntimeError(f"host start unreadable: {exc}") from exc
    directory = Path(tempfile.mkdtemp(prefix="codex-sess-", dir=tempfile.gettempdir()))
    sock = str(directory / "s")
    child = None
    try:
        os.chmod(directory, 0o700)
        if len(os.fsencode(sock)) > SOCK_PATH_LIMIT:
            raise RuntimeError(f"socket path exceeds {SOCK_PATH_LIMIT} bytes: {sock}")
        child_env = dict(env)
        # trap: a terminal launch has no COORDINATOR_SETTINGS_HOME, and registration refuses to run without it
        child_env.setdefault("COORDINATOR_SETTINGS_HOME", str(settings_home()))
        child_env["PYTHONPATH"] = os.pathsep.join(
            p for p in (str(_ENGINE_ROOT), child_env.get("PYTHONPATH")) if p)
        child = subprocess.Popen(
            [sys.executable, "-P", "-m", "coordinator_core.codex_status.session_server",
             "--codex", codex, "--sock", sock, "--host-pid", str(host_pid), "--host-start", host_start,
             "--concurrency", concurrency or CONCURRENCY_DEFAULT],
            env=child_env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True, **leaf_spawn_creationflags())
        deadline = time.monotonic() + ready_seconds
        while not _socket_accepts(sock):
            if child.poll() is not None:
                raise RuntimeError(f"companion exited {child.returncode} before its socket was ready")
            if time.monotonic() >= deadline:
                raise RuntimeError(f"companion socket not ready in {ready_seconds}s")
            time.sleep(0.05)
        return sock
    except BaseException as exc:
        if child is not None:
            _stop_group(child)
        shutil.rmtree(directory, ignore_errors=True)
        if isinstance(exc, RuntimeError):
            raise
        if isinstance(exc, Exception):
            raise RuntimeError(f"companion start failed: {type(exc).__name__}: {exc}") from exc
        raise


def _ws_client() -> type:
    spec = importlib.util.spec_from_file_location("unimatrix_peer_codex_for_session_server",
                                                  _BIN_DIR / "unimatrix-peer-codex.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.WsClient


async def _find_root(ws, seen: dict) -> dict | None:
    """The loaded thread with a null parentThreadId, or None while none is loaded yet."""
    cursor = None
    while True:
        params = {"limit": 256, **({"cursor": cursor} if cursor else {})}
        page = await asyncio.wait_for(ws.call("thread/loaded/list", params), 2) or {}
        for thread_id in page.get("data", []):
            if thread_id not in seen:
                read = await asyncio.wait_for(ws.call("thread/read", {"threadId": thread_id, "includeTurns": False}), 2)
                seen[thread_id] = (read or {}).get("thread") or {}
            thread = seen[thread_id]
            if thread.get("parentThreadId") is None and thread.get("id") == thread_id:
                return thread
        cursor = page.get("nextCursor")
        if not isinstance(cursor, str) or not cursor:
            return None


def discover_root(sock: str, alive, poll: float = POLL_SECONDS) -> dict | None:
    """Poll the private server for its root thread until found or alive() turns False; None on host exit."""
    async def run() -> dict | None:
        client = _ws_client()
        ws, seen = None, {}
        try:
            while alive():
                try:
                    if ws is None:
                        ws = await asyncio.wait_for(client.connect(sock, path="/rpc"), 2)
                        await asyncio.wait_for(ws.call("initialize", {
                            "clientInfo": {"name": "unimatrix_session_server", "version": "1"},
                            "capabilities": {"experimentalApi": True, "requiredHumanApproval": True}}), 2)
                        await asyncio.wait_for(ws.send(json.dumps({"method": "initialized"})), 2)
                    thread = await _find_root(ws, seen)
                    if thread is not None:
                        return thread
                except (OSError, ValueError, KeyError, RuntimeError, asyncio.TimeoutError, EOFError):
                    if ws is not None:
                        ws.writer.close()
                    ws = None
                await asyncio.sleep(poll)
            return None
        finally:
            if ws is not None:
                await ws.close()
    return asyncio.run(run())


def _record_failure(sid: object, reason: str) -> None:
    try:
        from coordinator_core.codex_status import hook
        hook.record_result(sid, "SessionStart", {"updated": False, "reason": reason})
    except Exception as exc:  # noqa: BLE001 -- diagnostics never stop the server
        print(f"codex session server: failure not recorded: {type(exc).__name__}: {exc}", file=sys.stderr)


def _publisher() -> object:
    from coordinator_core.host_hooks.codex_lifecycle import _codex_peer_publisher
    return _codex_peer_publisher()


def register_root(thread: dict, sock: str, host_pid: int, host_start: str, publisher=None) -> None:
    """Record the socket under both thread ids, then bind the thread so its title refresh finds the record."""
    session_id = thread.get("sessionId") or thread.get("id")
    for sid in dict.fromkeys((session_id, thread.get("id"))):
        with contextlib.suppress(ValueError):
            write_record(sid, sock, host_pid, host_start)
    try:
        payload = {"hook_event_name": "SessionStart", "source": "startup", "session_id": session_id,
                   "cwd": thread.get("cwd"), "transcript_path": thread.get("path")}
        (publisher or _publisher()).bind_thread(
            payload, {"codexPid": host_pid, "codexProcStart": host_start})
    except Exception as exc:  # noqa: BLE001 -- a registration failure never stops the server
        _record_failure(session_id, f"{type(exc).__name__}: {exc}")


def main(argv=None, *, publisher=None) -> int:
    """Run the private server for one host: discover, register, wait for the host, then clean up."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex", required=True)
    parser.add_argument("--sock", required=True)
    parser.add_argument("--host-pid", type=int, required=True)
    parser.add_argument("--host-start", required=True)
    parser.add_argument("--concurrency", default=CONCURRENCY_DEFAULT)
    args = parser.parse_args(argv)
    previous = {}
    if threading.current_thread() is threading.main_thread():
        def stop(signum, frame) -> None:
            raise SystemExit(0)
        for sig in (signal.SIGTERM, signal.SIGINT):
            previous[sig] = signal.signal(sig, stop)
    env = {**os.environ, SOCK_ENV: args.sock, HOST_PID_ENV: str(args.host_pid)}
    server = None
    try:
        server = subprocess.Popen(
            [args.codex, "app-server", "-c", args.concurrency, "--listen", f"unix://{args.sock}"], env=env,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            **leaf_spawn_creationflags())

        def alive() -> bool:
            return server.poll() is None and host_alive(args.host_pid, args.host_start)

        thread = discover_root(args.sock, alive)
        if thread is not None:
            register_root(thread, args.sock, args.host_pid, args.host_start, publisher)
        while alive():
            time.sleep(POLL_SECONDS)
        return 0
    except Exception as exc:  # noqa: BLE001 -- the finally still reaches the server
        _record_failure(None, f"{type(exc).__name__}: {exc}")
        return 1
    finally:
        for sig in previous:
            signal.signal(sig, signal.SIG_IGN)
        if server is not None and server.poll() is None:
            server.terminate()
            try:
                server.wait(3)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait()
        with contextlib.suppress(Exception):
            drop_records(args.sock)
        shutil.rmtree(os.path.dirname(args.sock), ignore_errors=True)
        for sig, handler in previous.items():
            signal.signal(sig, handler)


if __name__ == "__main__":
    raise SystemExit(main())
