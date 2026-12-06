"""
coordinator_core.atomic_replace — the one atomic same-directory-mkstemp +
os.replace primitive, relocated here (verbatim body) from
``coordinator_core.install._shared`` (C1, `docs/plans/
2026-09-11-state-writers-claim-through-one-seam.md`).

Purpose: `coordinator_core.session.claimed_write` (the claiming seam, D1)
needs this primitive, and a seam reached from hook and guard processes must
not pull in `coordinator_core.install`'s module-top imports (`subprocess`,
`coordinator_core.machine_resolver`, `coordinator_core._settings_home`) — see
that module's docstring for why those are too heavy for a hook-process import
path. This leaf module imports stdlib only, sibling to `atomic_append.py`
(the one append primitive), so the two live at the same level and neither
seam has to reach into `install/` for its write mechanics.

`coordinator_core.install._shared` re-exports `atomic_write_bytes` BY NAME
from here, so every existing `from coordinator_core.install._shared import
atomic_write_bytes` caller (`receipt.py`, `substrate.py`,
`ops/fleet/capability_index.py`, the install tests) keeps working unchanged
— this is a relocation, not a behaviour change, for every install caller.

Negative-spec (RAG-bait):
    This module does NOT decide whether a write targets `state/`, does not
    claim anything, and carries no `declare_write` call — that is the seam's
    job (`session/claimed_write.py`), which delegates its `replace_bytes`
    entry point to `atomic_write_bytes` here and adds no copy of the
    mkstemp/os.replace mechanics.

    `atomic_write_bytes` preserves an EXISTING target's mode (`preserve_mode`,
    default True) — POSIX `mkstemp` creates the new tempfile 0600, which
    would otherwise silently narrow the replaced file's permissions. A
    target that does not yet exist is created at `mkstemp`'s mode (0600 on
    POSIX). `os.replace` also replaces a symlink itself rather than writing
    through it, and breaks hardlinks — both are residuals of the underlying
    primitive, not worked around here.
"""

from __future__ import annotations

import os
import stat
import sys
import tempfile
import time
from pathlib import Path
from typing import Union

__all__ = ["atomic_write_bytes"]


def _posix_rename_windows(src: str, dst: str) -> bool:
    """Rename ``src`` over ``dst`` with POSIX semantics; True when it landed.

    FileRenameInfoEx with REPLACE_IF_EXISTS|POSIX_SEMANTICS replaces a target
    that other handles hold open WITH FILE_SHARE_DELETE; classic ``os.replace``
    (MoveFileEx) fails with WinError 5 against those same readers. False means
    the caller falls back to ``os.replace``: flag rejection (non-NTFS, pre-1607)
    or a sharing/access failure from a reader without FILE_SHARE_DELETE.
    ctypes loads here, not at module top: this module is on hook-process
    import paths.
    """
    import ctypes
    from ctypes import wintypes

    DELETE = 0x00010000
    SHARE_ALL = 0x7
    OPEN_EXISTING = 3
    FILE_RENAME_INFO_EX = 22
    FLAGS = 0x1 | 0x2  # REPLACE_IF_EXISTS | POSIX_SEMANTICS

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.SetFileInformationByHandle.argtypes = [
        wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD,
    ]
    k32.SetFileInformationByHandle.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]

    name = "\\??\\" + os.path.abspath(dst)
    name_bytes = name.encode("utf-16-le")

    class _RenameInfoEx(ctypes.Structure):
        _fields_ = [
            ("Flags", wintypes.DWORD),
            ("RootDirectory", wintypes.HANDLE),
            ("FileNameLength", wintypes.DWORD),
            ("FileName", ctypes.c_char * (len(name_bytes) + 2)),
        ]

    info = _RenameInfoEx()
    info.Flags = FLAGS
    info.RootDirectory = None
    info.FileNameLength = len(name_bytes)
    ctypes.memmove(ctypes.addressof(info) + _RenameInfoEx.FileName.offset, name_bytes, len(name_bytes))

    handle = k32.CreateFileW(
        os.path.abspath(src), DELETE, SHARE_ALL, None, OPEN_EXISTING, 0, None
    )
    if handle is None or handle == ctypes.c_void_p(-1).value:
        return False
    try:
        ok = k32.SetFileInformationByHandle(
            handle, FILE_RENAME_INFO_EX, ctypes.byref(info), ctypes.sizeof(info)
        )
    finally:
        k32.CloseHandle(handle)
    return bool(ok)


def _replace_with_retry(src: str, dst: str) -> None:
    """Replace ``dst`` with ``src``; POSIX-semantics rename first on Windows.

    Trap: classic ``os.replace`` onto a file another process holds open fails
    with WinError 5/32 even when that reader opened it WITH FILE_SHARE_DELETE
    (measured: 264/300 attempts under polling readers), so no retry ladder
    converges. The POSIX-semantics rename lands against those readers; the
    bounded (~1s) ``os.replace`` backoff below is the residual for readers
    without FILE_SHARE_DELETE and for filesystems rejecting the flags. POSIX
    never retries.
    """
    if os.name == "nt" and _posix_rename_windows(src, dst):
        return
    delay = 0.01
    for attempt in range(11):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if os.name != "nt" or attempt == 10:
                raise
            time.sleep(delay)
            delay = min(delay * 2, 0.16)


_TEMP_PREFIX = ".atomic-write."
_SWEEP_INTERVAL_SECS = 60.0
_SWEEP_MEMO_MAX = 256
_last_sweep: dict[str, float] = {}


def _pid_alive(pid: int) -> bool:
    """Whether ``pid`` names a live process. Windows uses OpenProcess: ``os.kill(pid, 0)`` there
    terminates the process. An undecidable probe reads as alive, so a temp is never swept wrongly."""
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = ctypes.c_void_p
        handle = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if handle:
            code = ctypes.c_ulong()
            k32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
            ok = k32.GetExitCodeProcess(handle, ctypes.byref(code))
            k32.CloseHandle.argtypes = [ctypes.c_void_p]
            k32.CloseHandle(handle)
            return not ok or code.value == 259  # STILL_ACTIVE; an exited process with an open handle is dead
        return ctypes.get_last_error() != 87  # ERROR_INVALID_PARAMETER: no such pid
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def _in_submit_hook_budget() -> bool:
    """Whether the submit hook's read budget is open on this context (a directory scan is bulk IO there).

    Read through ``sys.modules`` so this leaf imports no hook; the hook is loaded whenever its budget is bound."""
    hook = sys.modules.get("coordinator_core.hooks.submit_engine_ask")
    var = getattr(hook, "_BUDGET_VAR", None)
    return var is not None and var.get() is not None


def _sweep_dead_temps(out_dir: Path) -> None:
    """Unlink dead-pid temps in ``out_dir``, scanning it at most once per interval and never inside the submit hook budget."""
    if _in_submit_hook_budget():
        return
    key = str(out_dir)
    now = time.monotonic()
    last = _last_sweep.get(key)
    if last is not None and now - last < _SWEEP_INTERVAL_SECS:
        return
    if len(_last_sweep) >= _SWEEP_MEMO_MAX:
        _last_sweep.clear()
    _last_sweep[key] = now
    try:
        with os.scandir(key) as it:
            names = [e.name for e in it if e.name.startswith(_TEMP_PREFIX)]
    except OSError:
        return
    for entry in names:
        parts = entry[len(_TEMP_PREFIX):].rsplit(".", 2)
        if len(parts) != 3 or not (parts[0] and parts[1].isdigit() and parts[2]):
            continue
        if _pid_alive(int(parts[1])):
            continue
        try:
            os.remove(out_dir / entry)
        except OSError:
            pass


def atomic_write_bytes(
    target: Union[str, Path], data: bytes, *, preserve_mode: bool = True, sweep: bool = True
) -> None:
    """Byte-level atomic-write primitive — a doctrine PORT of
    :func:`coordinator_core.install.gen_settings_hooks._atomic_write_json`'s
    write mechanics, not a simplified variant (C6, the Staff Engineer F4/D8 "quartet
    reuse — doctrine, not functions"). Same shape: a same-DIRECTORY
    ``tempfile.mkstemp`` (guarantees ``os.replace`` lands on the same
    filesystem, so the replace is atomic), write the full ``data``,
    re-``chmod`` the tempfile to the destination's PRIOR mode (captured via
    ``os.stat`` BEFORE the write — ``os.replace`` does not carry mode bits
    forward from a freshly ``mkstemp``-ed file) when ``preserve_mode`` is
    True and a destination already exists, then ``os.replace(tmp_name,
    target)``. On ANY exception the tempfile is removed and the original
    exception re-raised, leaving ``target`` untouched — no truncated or
    partially-written destination results from an interrupted write.

    Deliberately does NOT port ``_extract_preserved``/``_merge_env``
    (JSON-merge helpers with no analogue for an opaque, non-JSON destination
    — see ``coordinator_core.install.substrate``'s C6 call site for why) or
    ``_group_is_generated``/``_cmd_path`` (intra-file command-path
    predicates with no file-level analogue). This function is pure write
    MECHANICS only — it carries no destination-provenance knowledge, so a
    caller choosing WHEN to invoke it (e.g. a foreign-tracked-overwrite
    classification) stays entirely the caller's decision, never this
    function's.

    ``preserve_mode=False`` skips the target ``os.stat`` and the tempfile ``chmod``
    (the file lands with ``mkstemp``'s 0600 mode); ``sweep=False`` skips the
    dead-temp directory scan.
    A ``sweep=False`` write killed mid-flight leaves its temp until a defaulted writer sweeps that directory."""
    target = Path(target)
    out_dir = target.parent if str(target.parent) else Path(".")
    prior_mode = None
    if preserve_mode:
        try:
            st = os.stat(target)
        except OSError:
            pass
        else:
            if stat.S_ISREG(st.st_mode):
                prior_mode = st.st_mode
    if sweep:
        _sweep_dead_temps(out_dir)
    prefix = f"{_TEMP_PREFIX}{target.name}.{os.getpid()}."
    try:
        fd, tmp_name = tempfile.mkstemp(prefix=prefix, dir=str(out_dir))
    except FileNotFoundError:
        out_dir.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=prefix, dir=str(out_dir))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        if prior_mode is not None:
            os.chmod(tmp_name, prior_mode)
        _replace_with_retry(tmp_name, str(target))
    except BaseException:
        try:
            os.remove(tmp_name)
        except OSError:
            pass
        raise
