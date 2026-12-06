"""Heavy dispatch-pool size from measured box headroom (free RAM, CPU load, disk queue), never a constant.

`dispatch_pool_size` answers "how many heavy workers can this box hold right now". `sample_headroom`
reads the box without a child process (ctypes on Windows and macOS, `/proc` on Linux) and is cached for
a short TTL so an admission path calls it without blocking filesystem or syscall cost. An input a
platform cannot read is reported as `None`; a missing input never shrinks the pool.
"""

from __future__ import annotations

import os
import sys
import threading
import time
from dataclasses import dataclass
from typing import Optional

#: MiB charged per heavy worker. Measured 2026-11-18: the live warm server process holds ~91 MiB working
#: set with ops loaded, and a worker running a heavy op peaks at a multiple of that; 256 MiB is the charge.
PER_WORKER_RAM_MB = 256
#: MiB never handed to workers: the rest of the box (peer sessions, editors, the OS) keeps this.
RAM_RESERVE_MB = 4096
#: CPU load fraction above which no further workers are added beyond the cores left idle.
CPU_IDLE_FLOOR = 0.10
#: Disk queue depth at which the pool starts shrinking in proportion. 2026-11-04 11:24Z: 20 workers drove
#: the E: queue to 242; above this depth the pool scales by `DISK_QUEUE_HIGH / queue`.
DISK_QUEUE_HIGH = 8
#: Seconds one `sample_headroom()` result is reused.
SAMPLE_TTL_SECS = 2.0


@dataclass(frozen=True)
class Headroom:
    """One box sample. `load` is CPU busy fraction 0..1 and `disk_queue` the in-flight I/O count of the
    drive the op reads; either is `None` when unreadable."""

    free_ram_mb: float
    ncpu: int
    load: Optional[float] = None
    disk_queue: Optional[float] = None
    total_ram_mb: Optional[float] = None


def dispatch_pool_size(sample: Optional[Headroom] = None, own_heavy_held: int = 0) -> int:
    """Worker count the box can hold now, counting the `own_heavy_held` heavy ops the engine already runs.

    Idle cores and free RAM exclude those held workers (they are busy and resident), so each is credited
    back. CPU load never takes the pool below `_cpu_floor`; disk and RAM pressure never below two. Only a one-CPU box
    returns 1."""
    s = sample if sample is not None else sample_headroom()
    own = max(0, int(own_heavy_held))
    ncpu = max(1, s.ncpu)
    pressure_floor = min(2, ncpu)
    if s.free_ram_mb == float("inf"):
        ram_slots = ncpu
    else:
        reserve = RAM_RESERVE_MB
        if s.total_ram_mb:
            reserve = min(reserve, s.total_ram_mb / 4)
        ram_slots = min(ncpu, int(max(0.0, s.free_ram_mb - reserve) // PER_WORKER_RAM_MB) + own)
    if s.load is None:
        cpu_slots = ncpu
    else:
        idle = int(ncpu * max(0.0, 1.0 - max(0.0, min(1.0, s.load))) + 1e-9)
        cpu_slots = max(_cpu_floor(ncpu), min(ncpu, idle + own))
    size = min(max(ram_slots, pressure_floor), cpu_slots, ncpu)
    if s.disk_queue is not None and s.disk_queue > DISK_QUEUE_HIGH:
        size = max(pressure_floor, int(size * DISK_QUEUE_HIGH / s.disk_queue))
    return max(1, size)


def _cpu_floor(ncpu: int) -> int:
    """Workers kept under any CPU load: half the cores, between 2 and 4; a one-CPU box keeps 1."""
    return min(ncpu, 4, max(2, ncpu // 2))


_cache_lock = threading.Lock()
_cached: Optional[tuple] = None  # (monotonic stamp, Headroom)
_prev_cpu: Optional[tuple] = None  # (idle, total) ticks from the previous call


def _ram_mb() -> tuple:
    """`(free_mb, total_mb)`; either is None when the platform reader fails or reports no total."""
    try:
        if sys.platform == "win32":
            from coordinator_core.warm.box_sample import _memory_mb

            free, total, _cache = _memory_mb()
        else:
            from coordinator_core.telemetry import host_sampler

            reader = host_sampler._darwin_memory_mb if sys.platform == "darwin" else host_sampler._posix_memory_mb
            _used, free, total = reader()
        if free is None or not total:
            return None, None
        return float(free), float(total)
    except Exception:  # noqa: BLE001 -- an unreadable input never stops admission
        return None, None


def _ncpu() -> int:
    from coordinator_core.warm.box_sample import _ncpu as n

    return n()


def _ticks_win32() -> Optional[tuple]:
    import ctypes
    from ctypes import wintypes

    idle, kern, user = wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME()
    if not ctypes.WinDLL("kernel32").GetSystemTimes(ctypes.byref(idle), ctypes.byref(kern), ctypes.byref(user)):
        return None

    def _v(f: "wintypes.FILETIME") -> int:
        return (f.dwHighDateTime << 32) | f.dwLowDateTime

    return _v(idle), _v(kern) + _v(user)  # kernel time includes idle


def _ticks_darwin() -> Optional[tuple]:
    """`(idle, total)` from `host_statistics(HOST_CPU_LOAD_INFO)`: user, system, idle, nice ticks."""
    import ctypes

    lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    lib.mach_host_self.restype = ctypes.c_uint
    info = (ctypes.c_uint * 4)()
    count = ctypes.c_uint(4)
    lib.host_statistics.argtypes = [ctypes.c_uint, ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p]
    lib.host_statistics.restype = ctypes.c_int
    if lib.host_statistics(lib.mach_host_self(), 3, info, ctypes.byref(count)) != 0:
        return None
    return int(info[2]), int(sum(info))


def _ticks_linux(path: str = "/proc/stat") -> Optional[tuple]:
    """`(idle, total)` from the aggregate `cpu` line; iowait counts as idle, guest ticks are in user."""
    with open(path, "r", encoding="ascii") as fh:
        fields = fh.readline().split()
    if not fields or fields[0] != "cpu" or len(fields) < 5:
        return None
    vals = [int(v) for v in fields[1:9]]
    idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
    return idle, sum(vals)


def _cpu_ticks() -> Optional[tuple]:
    try:
        if sys.platform == "win32":
            return _ticks_win32()
        if sys.platform == "darwin":
            return _ticks_darwin()
        return _ticks_linux()
    except Exception:  # noqa: BLE001 -- an unreadable input never stops admission
        return None


def _cpu_load() -> Optional[float]:
    """Busy fraction since the previous call (first call has no baseline and returns None)."""
    global _prev_cpu
    now = _cpu_ticks()
    if now is None:
        return None
    prev, _prev_cpu = _prev_cpu, now
    if prev is None or now[1] <= prev[1]:
        return None
    return max(0.0, min(1.0, 1.0 - (now[0] - prev[0]) / (now[1] - prev[1])))


def _disk_queue(drive: str) -> Optional[float]:
    """`QueueDepth` of the volume `drive` (`"E"`) via IOCTL_DISK_PERFORMANCE; None when unreadable."""
    if sys.platform != "win32" or not drive:
        return None
    import ctypes
    from ctypes import wintypes

    class _DiskPerformance(ctypes.Structure):
        _fields_ = [
            ("BytesRead", ctypes.c_int64), ("BytesWritten", ctypes.c_int64),
            ("ReadTime", ctypes.c_int64), ("WriteTime", ctypes.c_int64), ("IdleTime", ctypes.c_int64),
            ("ReadCount", wintypes.DWORD), ("WriteCount", wintypes.DWORD),
            ("QueueDepth", wintypes.DWORD), ("SplitCount", wintypes.DWORD),
            ("QueryTime", ctypes.c_int64), ("StorageDeviceNumber", wintypes.DWORD),
            ("StorageManagerName", ctypes.c_wchar * 8),
        ]

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    k32.DeviceIoControl.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
                                    ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = k32.CreateFileW("\\\\.\\" + drive[0] + ":", 0, 3, None, 3, 0, None)
    if handle in (None, wintypes.HANDLE(-1).value):
        return None
    try:
        out, got = _DiskPerformance(), wintypes.DWORD(0)
        if not k32.DeviceIoControl(handle, 0x70020, None, 0, ctypes.byref(out), ctypes.sizeof(out),
                                   ctypes.byref(got), None):
            return None
        return float(out.QueueDepth)
    finally:
        k32.CloseHandle(handle)


def _op_drive() -> str:
    """Drive letter of the tree the op reads (the process cwd); empty when it has none."""
    drive = os.path.splitdrive(os.getcwd())[0]
    return drive[:1].upper()


def _read_headroom() -> Headroom:
    free, total = _ram_mb()
    return Headroom(
        free_ram_mb=free if free is not None else float("inf"),
        ncpu=_ncpu(),
        load=_cpu_load(),
        disk_queue=_disk_queue(_op_drive()),
        total_ram_mb=total,
    )


def sample_headroom(ttl: float = SAMPLE_TTL_SECS) -> Headroom:
    """Box headroom, reused for `ttl` seconds. Never raises: an unreadable input is absent, not an error."""
    global _cached
    now = time.monotonic()
    with _cache_lock:
        if _cached is not None and now - _cached[0] < ttl:
            return _cached[1]
        try:
            h = _read_headroom()
        except Exception:  # noqa: BLE001
            h = _cached[1] if _cached is not None else Headroom(free_ram_mb=float("inf"), ncpu=_ncpu())
        _cached = (now, h)
        return h
