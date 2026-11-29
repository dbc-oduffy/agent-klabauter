"""Read a live peer's Windows console (terminal tab) title by pid, guarded by process start time."""

from __future__ import annotations

import os
import sys
import threading

# invariant: console attach is process-global; every caller of AttachConsole in this process
# (title reads here, any console injector) holds this one lock.
CONSOLE_LOCK = threading.RLock()

_ATTACH_PARENT_PROCESS = 0xFFFFFFFF
_TITLE_CHARS = 4096


def _start_matches(pid: int, proc_start: str) -> bool:
    from _unimatrix import proc

    try:
        return str(proc.proc_start(pid)) == str(proc_start)
    except OSError:
        return False


def _read_title(pid: int) -> str | None:
    import ctypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    own = pid == os.getpid()
    if not own:
        k32.FreeConsole()
        if not k32.AttachConsole(pid):
            k32.AttachConsole(_ATTACH_PARENT_PROCESS)
            return None
    try:
        buf = ctypes.create_unicode_buffer(_TITLE_CHARS)
        n = k32.GetConsoleTitleW(buf, _TITLE_CHARS)
        return buf.value if n else None
    finally:
        if not own:
            k32.FreeConsole()
            k32.AttachConsole(_ATTACH_PARENT_PROCESS)


def console_title(pid, proc_start) -> str | None:
    """Return the live console title of `pid`, or None when not win32, dead, unreadable or start-mismatched."""
    if sys.platform != "win32":
        return None
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0 or not proc_start:
        return None
    if not _start_matches(pid, proc_start):
        return None
    with CONSOLE_LOCK:
        try:
            title = _read_title(pid)
        except OSError:
            return None
    if title is None or not _start_matches(pid, proc_start):
        return None
    return title
