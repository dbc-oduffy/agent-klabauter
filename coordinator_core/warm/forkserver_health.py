"""Health, reset and liveness helpers for the process-global multiprocessing forkserver.

The forkserver listens on ``<TMPDIR>/pymp-XXXX/sock-YYYY``; once that dir is gone every worker
spawn fails with a path-less ``FileNotFoundError``. This module detects that state, resets the
forkserver so the next spawn starts a fresh one, names the socket path in the error, and answers
whether a ``pymp-*`` dir still belongs to a live process. Everything is a no-op (dead=False,
reset does nothing) on a host whose forkserver was never started.
"""
from __future__ import annotations

import errno
import os
import threading
from multiprocessing import forkserver as _fs
from multiprocessing import process as _process
from multiprocessing import util as _mp_util
from typing import Optional, Union

_PROC_NET_UNIX = "/proc/net/unix"

PathLike = Union[str, bytes]


class ForkserverSocketMissing(FileNotFoundError):
    """The forkserver socket path is gone; ``str()`` and ``.filename`` carry the path."""

    def __init__(self, path: PathLike) -> None:
        shown = os.fsdecode(path)
        super().__init__(errno.ENOENT, "forkserver socket missing", shown)

    def __repr__(self) -> str:
        return f"ForkserverSocketMissing({self.filename!r})"


def forkserver_socket_path() -> Optional[str]:
    """Address the process-global forkserver listens on, None when it was never started."""
    address = _fs._forkserver._forkserver_address
    if address is None:
        return None
    return os.fsdecode(address)


def _is_abstract(address: PathLike) -> bool:
    check = getattr(_mp_util, "is_abstract_socket_namespace", None)
    if check is not None:
        return bool(check(address))
    return address[:1] in ("\0", b"\0")


def forkserver_dead() -> bool:
    """True when the next worker spawn cannot reach the forkserver.

    The address is set and either its socket path is gone or the forkserver process is gone.
    False when no forkserver was started (spawn/fork contexts, nothing spawned yet).
    """
    server = _fs._forkserver
    with server._lock:
        address = server._forkserver_address
        if address is None:
            return False
        if not _is_abstract(address) and not os.path.exists(address):
            return True
        pid = server._forkserver_pid
        if pid is None:
            return False
        # trap: a killed forkserver stays a zombie that answers kill(pid, 0), and `ensure_running` raises
        # ChildProcessError when someone else collected it, so this check leaves it uncollected.
        try:
            if hasattr(os, "waitid"):
                return os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None
            if os.waitpid(pid, os.WNOHANG)[0] != pid:
                return False
        except ChildProcessError:
            return True
        except OSError:
            return False
        # external-constraint: macOS has no waitid before Python 3.13. Collected here, so forget the pid, which
        # makes `ensure_running` start afresh, and drop the socket, which keeps this check True until then.
        server._forkserver_pid = None
        if not _is_abstract(address):
            try:
                os.unlink(address)
            except OSError:
                pass
        return True


def _cancel_tempdir_finalizer(tempdir: str) -> None:
    """Drop the exit-time rmtree registered for a tempdir that is already gone."""
    try:
        for finalizer in list(_mp_util._finalizer_registry.values()):
            args = getattr(finalizer, "_args", None)
            if (
                getattr(finalizer, "_callback", None) is _mp_util._remove_temp_dir
                and args
                and args[-1] == tempdir
            ):
                finalizer.cancel()
    except Exception:  # noqa: BLE001 -- private registry; a miss only costs an exit-time traceback
        pass


def _reap(pid: int) -> None:
    """Collect the retired forkserver once it exits; it outlives its last pool worker, so never inline."""
    try:
        os.waitpid(pid, 0)
    except OSError:
        pass


def reset_forkserver() -> None:
    """Stop the old forkserver so the next spawn starts a fresh one in a fresh ``pymp-*`` dir.

    ``ForkServer._stop`` ends in ``os.unlink(address)``, which raises ``FileNotFoundError``
    exactly when the socket dir is gone and leaves the address and authkey stale; those are
    cleared here. The process-cached multiprocessing tempdir is dropped when it no longer exists,
    otherwise the fresh forkserver would try to bind inside the deleted dir.
    """
    server = _fs._forkserver
    with server._lock:
        pid = server._forkserver_pid
        alive_fd = server._forkserver_alive_fd
        address = server._forkserver_address
        server._forkserver_alive_fd = None
        server._forkserver_pid = None
        server._forkserver_address = None
        server._forkserver_authkey = None
    if alive_fd is not None:
        try:
            os.close(alive_fd)
        except OSError:
            pass
    if address is not None and not _is_abstract(address):
        try:
            os.unlink(address)
        except OSError:
            pass
    if pid is not None:
        threading.Thread(target=_reap, args=(pid,), name="forkserver-reap", daemon=True).start()
    config = _process.current_process()._config
    tempdir = config.get("tempdir")
    if tempdir is not None and not os.path.isdir(tempdir):
        config["tempdir"] = None
        _cancel_tempdir_finalizer(tempdir)


def live_pymp_dirs() -> Optional[frozenset]:
    """Directories holding a socket some live process has bound, from one read of /proc/net/unix.

    None when liveness cannot be decided (no /proc/net/unix, unreadable). Callers sweeping many
    candidates read this once and pass it to ``pymp_dir_is_live``.
    """
    try:
        with open(_PROC_NET_UNIX, "rb") as handle:
            lines = handle.read().splitlines()[1:]
    except OSError:
        return None
    dirs = set()
    for raw in lines:
        parts = raw.split(None, 7)
        if len(parts) < 8:
            continue
        sock_path = os.fsdecode(parts[7])
        if not sock_path.startswith("/"):
            continue
        dirs.add(os.path.dirname(sock_path))
    return frozenset(dirs)


def pymp_dir_is_live(path: PathLike, live: Optional[frozenset] = None) -> bool:
    """True when a live process holds a socket inside ``path``, or liveness cannot be decided.

    Keeps on doubt: a host without /proc/net/unix never reports a pymp dir as dead. ``live`` is a
    precomputed ``live_pymp_dirs()`` result for a sweep over many candidates.
    """
    dirs = live if live is not None else live_pymp_dirs()
    if dirs is None:
        return True
    target = os.path.normpath(os.fsdecode(path))
    return target in dirs or os.path.realpath(target) in dirs
