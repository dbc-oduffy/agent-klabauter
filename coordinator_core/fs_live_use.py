"""Read-only, unprivileged probe: is a file or directory tree held open by another process.

Never deletes, renames or modifies anything (the probe open/lock is momentarily exclusive). On Windows a file is probed with an
exclusive share-mode open (dwShareMode=0), which fails with a sharing violation while any
other handle is open. On POSIX only an advisory non-blocking flock is attempted, so a holder that
holds the file open without flock reads as ``free``; POSIX ``free`` means "no flock held", not "not open".

CLI: ``python -m coordinator_core.fs_live_use <path> [<path> ...]`` prints
``free|in_use|unknown <path>`` per path (a directory is reported by its files: in_use if
any file under it is in_use) and exits 0.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Iterator

FREE = "free"
IN_USE = "in_use"
UNKNOWN = "unknown"
MAX_DIR_FILES = 5000  # a directory probe past this many files stops and reports ``unknown`` unless a file was in use

_ERROR_SHARING_VIOLATION = 32
_ERROR_LOCK_VIOLATION = 33


def _probe_file_windows(path: str) -> str:
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create_file = kernel32.CreateFileW
    create_file.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    create_file.restype = wintypes.HANDLE
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = [wintypes.HANDLE]

    generic_read = 0x80000000
    open_existing = 3
    backup_semantics = 0x02000000
    invalid = wintypes.HANDLE(-1).value

    handle = create_file(path, generic_read, 0, None, open_existing, backup_semantics, None)
    if handle == invalid or handle is None:
        err = ctypes.get_last_error()
        if err in (_ERROR_SHARING_VIOLATION, _ERROR_LOCK_VIOLATION):
            return IN_USE
        return UNKNOWN
    close_handle(handle)
    return FREE


def _probe_file_posix(path: str) -> str:
    import fcntl

    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return UNKNOWN
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return IN_USE
        except OSError:
            return UNKNOWN
        fcntl.flock(fd, fcntl.LOCK_UN)
        return FREE
    finally:
        os.close(fd)


def probe_file(path: str | os.PathLike[str]) -> str:
    """Return ``free``, ``in_use`` or ``unknown`` for one regular file; never mutates it."""
    p = os.fspath(path)
    if sys.platform == "win32":
        return _probe_file_windows(p)
    return _probe_file_posix(p)


def _iter_files(root: Path) -> Iterator[Path]:
    for dirpath, _dirs, files in os.walk(root):
        for name in files:
            yield Path(dirpath) / name


def probe_path(path: str | os.PathLike[str]) -> str:
    """Probe a file, or a directory by its files (in_use beats unknown beats free)."""
    p = Path(path)
    if not p.exists():
        return UNKNOWN
    if not p.is_dir():
        return probe_file(p)
    verdict = FREE
    for n, f in enumerate(_iter_files(p)):
        if n >= MAX_DIR_FILES:
            return UNKNOWN if verdict == FREE else verdict
        v = probe_file(f)
        if v == IN_USE:
            return IN_USE
        if v == UNKNOWN:
            verdict = UNKNOWN
    return verdict


def main(argv: list[str] | None = None) -> int:
    """Print one verdict line per path argument; always exits 0."""
    args = sys.argv[1:] if argv is None else argv
    for a in args:
        print(f"{probe_path(a)} {a}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
