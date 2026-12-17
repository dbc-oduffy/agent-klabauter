"""In-process process-table reads that cannot hang the caller, replacing lsof shell-outs.

psutil reads run on a daemon thread joined against a deadline; a read stuck in the kernel is
abandoned and surfaces as ProcReadUnavailable. spawn_abandoned is the only sanctioned way to start
an external child (e.g. lsof): detached, polled to a deadline, never waited on.
"""

from __future__ import annotations

import os
import signal
import subprocess
import tempfile
import threading
import time
from typing import Any, Callable, Iterator, Optional, Sequence

try:
    import psutil
except ImportError:  # pragma: no cover - exercised via monkeypatch
    psutil = None  # type: ignore[assignment]

DEFAULT_DEADLINE_S = 10.0
_WALK_GRACE_S = 0.5  # lets a cooperative walk observe its own stop_at before the thread is abandoned


_flight_lock = threading.Lock()
_last_thread: Optional[threading.Thread] = None


def _own_processes() -> Iterator[Any]:
    """Processes whose real uid is ours; other users' cwd/open_files are AccessDenied anyway."""
    uid = os.getuid() if hasattr(os, "getuid") else None
    for proc in psutil.process_iter(["uids"]):
        uids = proc.info.get("uids")
        if uid is not None and uids is not None and uids.real != uid:
            continue
        yield proc


class ProcReadUnavailable(RuntimeError):
    """The process table could not be read in time or at all; callers degrade on this."""


def _bounded(fn: Callable[[], Any], deadline_s: float, grace_s: float = 0.0) -> Any:
    """Run fn on a daemon thread; return its result or raise ProcReadUnavailable at deadline_s + grace_s."""
    global _last_thread
    box: dict[str, Any] = {}

    def run() -> None:
        try:
            box["value"] = fn()
        except BaseException as exc:  # noqa: BLE001 - relayed to the caller thread
            box["error"] = exc

    thread = threading.Thread(target=run, name="proc-read", daemon=True)
    with _flight_lock:
        if _last_thread is not None and _last_thread.is_alive():
            raise ProcReadUnavailable("prior read still stuck")
        _last_thread = thread
        thread.start()
    thread.join(deadline_s + grace_s)
    if thread.is_alive():
        raise ProcReadUnavailable("timed out")
    if "error" in box:
        err = box["error"]
        if isinstance(err, ProcReadUnavailable):
            raise err
        raise ProcReadUnavailable(f"{type(err).__name__}: {err}") from err
    return box.get("value")


def _require_psutil() -> None:
    if psutil is None:
        raise ProcReadUnavailable("psutil is not installed")


def _walk_open_files(pids: Sequence[int]) -> dict[int, dict[str, Any]]:
    out: dict[int, dict[str, Any]] = {}
    for pid in pids:
        try:
            proc = psutil.Process(int(pid))
            cwd: Optional[str] = proc.cwd() or None
            names = [f.path for f in proc.open_files()]
        except (psutil.AccessDenied, psutil.NoSuchProcess, psutil.ZombieProcess, OSError):
            continue
        out[int(pid)] = {"cwd": cwd, "names": names}
    return out


def _walk_cwds() -> dict[int, str]:
    out: dict[int, str] = {}
    for proc in _own_processes():
        try:
            cwd = proc.cwd()
        except (psutil.AccessDenied, psutil.NoSuchProcess, psutil.ZombieProcess, OSError):
            continue
        if cwd:
            out[proc.pid] = cwd
    return out


def _walk_holders(path: str, stop_at: float) -> list[int]:
    me = os.getpid()
    target = os.path.realpath(path)
    found: list[int] = []
    for proc in _own_processes():
        if time.monotonic() >= stop_at:
            break
        if proc.pid == me:
            continue
        try:
            for f in proc.open_files():
                if f.path == path or os.path.realpath(f.path) == target:
                    found.append(proc.pid)
                    break
        except (psutil.AccessDenied, psutil.NoSuchProcess, psutil.ZombieProcess, OSError):
            continue
    return found


def open_files(
    pids: Sequence[int],
    deadline_s: float = DEFAULT_DEADLINE_S,
    reader: Optional[Callable[[Sequence[int]], dict[int, dict[str, Any]]]] = None,
) -> dict[int, dict[str, Any]]:
    """{pid: {"cwd": str | None, "names": [path, ...]}}; unreadable pids are omitted.

    Raises ProcReadUnavailable when psutil is missing or the read exceeds deadline_s.
    """
    if reader is None:
        _require_psutil()
        reader = _walk_open_files
    return _bounded(lambda: reader(list(pids)), deadline_s)


def cwds(
    deadline_s: float = DEFAULT_DEADLINE_S,
    reader: Optional[Callable[[], dict[int, str]]] = None,
) -> dict[int, str]:
    """{pid: cwd} for every process whose cwd is readable.

    Raises ProcReadUnavailable when psutil is missing or the read exceeds deadline_s.
    """
    if reader is None:
        _require_psutil()
        reader = _walk_cwds
    return _bounded(reader, deadline_s)


def holders(
    path: str,
    deadline_s: float = DEFAULT_DEADLINE_S,
    reader: Optional[Callable[[str, float], list[int]]] = None,
) -> list[int]:
    """Pids (excluding this process) holding path open; the walk stops at deadline_s.

    Raises ProcReadUnavailable when psutil is missing or a single read blocks past the deadline.
    """
    if reader is None:
        _require_psutil()
        reader = _walk_holders
    stop_at = time.monotonic() + deadline_s
    return _bounded(lambda: reader(str(path), stop_at), deadline_s, grace_s=_WALK_GRACE_S)


def spawn_abandoned(argv: Sequence[str], timeout: float) -> Optional[str]:
    """Run argv detached and return its stdout, or None on timeout/failure to start.

    The child gets its own session, stdout to a temp file and stderr to DEVNULL. It is polled until
    the deadline; on timeout its process group is killed best-effort and it is never wait()ed on.
    """
    try:
        out = tempfile.TemporaryFile()
    except OSError:
        return None
    try:
        try:
            proc = subprocess.Popen(
                list(argv),
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, ValueError):
            return None
        deadline = time.monotonic() + timeout
        while proc.poll() is None:
            if time.monotonic() >= deadline:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except (OSError, AttributeError):  # AttributeError: no killpg/SIGKILL on win32
                    pass
                return None
            time.sleep(0.02)
        out.seek(0)
        return out.read().decode("utf-8", errors="replace")
    finally:
        out.close()
