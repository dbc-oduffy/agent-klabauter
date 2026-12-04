"""Process-local owner candidates validated by the current NTFS file inventory."""
from __future__ import annotations

from collections import OrderedDict
import ctypes
from ctypes import wintypes
from functools import lru_cache
import json
from pathlib import Path
import struct
import threading
import time

from coordinator_core.shared_read import read_bytes_shared

_ENTRY = struct.Struct("<IIqqqqqq4I16s")
_FILE_LIST_DIRECTORY = 1
_FILE_SHARE_ALL = 7
_OPEN_EXISTING = 3
_FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
_FILE_ID_EXTD_DIRECTORY_INFO = 19
_ERROR_NO_MORE_FILES = 18
_MAX_ENTRIES = 20_000
_REPAIR_LIMIT = 16
_SLICE_SECONDS = 0.025
_MAX_REGISTRIES = 32
_CACHES_LOCK = threading.Lock()
_CACHES: OrderedDict[Path, _Owners] = OrderedDict()


@lru_cache(maxsize=1)
def _kernel():
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = (
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    )
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.GetVolumeInformationByHandleW.argtypes = (
        wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, ctypes.c_void_p,
        ctypes.c_void_p, ctypes.c_void_p, wintypes.LPWSTR, wintypes.DWORD,
    )
    kernel.GetFileInformationByHandleEx.argtypes = (
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
    )
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    return kernel


def _snapshot(registry: Path) -> dict:
    kernel = _kernel()
    handle = kernel.CreateFileW(str(registry), _FILE_LIST_DIRECTORY, _FILE_SHARE_ALL,
                                None, _OPEN_EXISTING, _FILE_FLAG_BACKUP_SEMANTICS, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        fs = ctypes.create_unicode_buffer(32)
        if not kernel.GetVolumeInformationByHandleW(handle, None, 0, None, None, None, fs, len(fs)):
            raise ctypes.WinError(ctypes.get_last_error())
        if fs.value != "NTFS":
            raise OSError("NTFS receipt inventory unavailable")
        buffer = bytearray(1024 * 1024)
        native = (ctypes.c_char * len(buffer)).from_buffer(buffer)
        versions = {}
        while kernel.GetFileInformationByHandleEx(
            handle, _FILE_ID_EXTD_DIRECTORY_INFO, native, len(buffer),
        ):
            offset = 0
            while True:
                delta, _, birth, _, written, changed, size, _, attrs, count, _, _, identity = _ENTRY.unpack_from(buffer, offset)
                start = offset + _ENTRY.size
                end = start + count
                if count % 2 or end > len(buffer) or (delta and (offset + delta < end or offset + delta >= len(buffer))):
                    raise ValueError("invalid NTFS receipt inventory")
                if not attrs & 0x10:
                    name = buffer[start:end].decode("utf-16-le", errors="surrogatepass")
                    if name.lower().endswith(".json"):
                        if name in versions or attrs & 0x400 or not any(identity) or len(versions) == _MAX_ENTRIES:
                            raise ValueError("ambiguous NTFS receipt inventory")
                        versions[name] = (identity, birth, written, changed, size, attrs)
                if not delta:
                    break
                offset += delta
        error = ctypes.get_last_error()
        if error != _ERROR_NO_MORE_FILES:
            raise ctypes.WinError(error)
        return versions
    finally:
        kernel.CloseHandle(handle)


def _receipt_owner(path: Path) -> str | None:
    try:
        record = json.loads(read_bytes_shared(path).decode("utf-8"))
    except (ValueError, UnicodeError):
        return None
    if isinstance(record, dict) and record.get("executor") == "headless":
        owner = record.get("caller_session_id")
        if isinstance(owner, str):
            return owner
    return None


class _Owners:
    def __init__(self, registry: Path) -> None:
        self.registry = registry
        self.lock = threading.Lock()
        self.entries: dict = {}
        self.prepared = False

    def update(self, *, background: bool) -> bool:
        if background and self.prepared:
            return True
        if not background and not self.prepared:
            return False
        versions = _snapshot(self.registry)
        changed = [name for name, version in versions.items()
                   if name not in self.entries or self.entries[name][0] != version]
        if not background and len(changed) > _REPAIR_LIMIT:
            self.prepared = False
            return False
        deadline = time.perf_counter() + _SLICE_SECONDS
        updated = {}
        for name in changed:
            if time.perf_counter() >= deadline:
                break
            updated[name] = (versions[name], _receipt_owner(self.registry / name))
        # invariant: an atomic replacement between enumeration and read cannot seed a mismatched owner.
        if changed and versions != _snapshot(self.registry):
            return False
        for name in self.entries.keys() - versions.keys():
            del self.entries[name]
        self.entries.update(updated)
        self.prepared = len(changed) == len(updated)
        return self.prepared


def _cache(registry: Path, *, create: bool) -> _Owners | None:
    with _CACHES_LOCK:
        if registry in _CACHES:
            _CACHES.move_to_end(registry)
        elif create:
            _CACHES[registry] = _Owners(registry)
            if len(_CACHES) > _MAX_REGISTRIES:
                _CACHES.popitem(last=False)
        return _CACHES.get(registry)


def prepare(registry: Path) -> bool:
    owners = _cache(registry, create=False)
    if owners is None or not owners.lock.acquire(blocking=False):
        return False
    try:
        return owners.update(background=True)
    except (OSError, ValueError):
        return False
    finally:
        owners.lock.release()


def candidates(registry: Path, session_id: str) -> list[Path] | None:
    owners = _cache(registry, create=True)
    assert owners is not None
    if not owners.lock.acquire(blocking=False):
        return None
    try:
        if owners.update(background=False):
            return [registry / name for name, (_, owner) in owners.entries.items() if owner == session_id]
    except (OSError, ValueError):
        pass
    finally:
        owners.lock.release()
    return None
