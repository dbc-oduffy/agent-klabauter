"""In-engine local capacity sampler: one box's ``fleet_live.FIELDS`` row, maxima and current use.

``sample()`` reuses the in-engine readers (``host_sampler``, ``gpu_sample``, ``box_load``,
``capacity_admit``) and adds only what they lack: commit charge and limit (Windows pagefile,
Linux ``CommitLimit``/``Committed_AS`` with swap as the fallback, macOS RAM plus swap), the CPU model,
fixed disks with their floor, and top processes by resident memory. Every reader is injectable and
``sample()`` never raises: a failed reader leaves its fields ``None`` (``gpus``/``disks``/``jobs``
and the top lists degrade to ``[]``). It spawns one ``ps`` child on macOS (shared by ``top_cpu`` and ``top_ram``) and none on
Windows or Linux.
"""

from __future__ import annotations

import ctypes
import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Callable, Optional

from coordinator_core.group_em import box_hold, box_load, box_registry, capacity_admit, capacity_record, fleet_balance, fleet_live, gpu_sample, proc_census
from coordinator_core.telemetry import host_sampler
from coordinator_core.win_portability import no_console_creationflags

_VERDICT_KEYS = ("saturated", "mem_critical", "paused")

DEFAULT_DISK_FLOOR_GB = 50.0
TOP_N = 5
LONG_LIVED_EXTRA = 3
LONG_LIVED_TREE_AGE_S = fleet_balance.IDLE_DWELL_S
LONG_LIVED_MIN_PCPU = fleet_balance.LONG_LIVED_MIN_PCPU
_LONG_LIVED_SCAN = 60
_SPAWN_TIMEOUT_S = 2
_MIB = 1024 * 1024
_GIB = 1024 ** 3
_JOB_KEYS = ("run", "job_type", "gpu_index", "granted_at", "vram_mib", "ram_mb")
_PSEUDO_FS = (
    "proc", "sysfs", "tmpfs", "devtmpfs", "devpts", "cgroup", "cgroup2", "overlay", "squashfs",
    "autofs", "mqueue", "debugfs", "tracefs", "securityfs", "pstore", "bpf", "configfs", "fusectl",
)


def _mb(nbytes: int) -> int:
    return int(nbytes // _MIB)


def _try(fn: Callable, default: Any = None) -> Any:
    try:
        return fn()
    except Exception:
        return default


def _home() -> Path:
    from coordinator_core._settings_home import settings_home

    return settings_home()


def parse_meminfo(text: str) -> dict:
    """``/proc/meminfo`` text as ``{key: MiB}``."""
    info: dict = {}
    for line in text.splitlines():
        parts = line.replace(":", " ").split()
        if len(parts) >= 2 and parts[1].isdigit():
            info[parts[0]] = int(parts[1]) // 1024
    return info


def linux_commit(meminfo: dict, ram_avail_mb: Optional[int] = None) -> tuple:
    """``(commit_limit_mb, commit_used_mb)``: ``CommitLimit``/``Committed_AS``; when a key is
    absent, RAM+swap total and RAM+swap in use."""
    total = meminfo.get("MemTotal")
    swap_total = meminfo.get("SwapTotal", 0)
    limit = meminfo.get("CommitLimit")
    if limit is None and total is not None:
        limit = total + swap_total
    used = meminfo.get("Committed_AS")
    if used is None and total is not None and ram_avail_mb is not None:
        used = (total - ram_avail_mb) + (swap_total - meminfo.get("SwapFree", swap_total))
    return limit, used


def darwin_commit(ram_total_mb: Optional[int], ram_avail_mb: Optional[int], swap: Optional[tuple]) -> tuple:
    """``(commit_limit_mb, commit_used_mb)`` from RAM and ``swap`` = ``(total_mb, used_mb)``."""
    if ram_total_mb is None or not swap:
        return None, None
    used = (ram_total_mb - ram_avail_mb + swap[1]) if ram_avail_mb is not None else None
    return ram_total_mb + swap[0], used


def windows_commit(pagefile_total_mb: int, pagefile_avail_mb: int) -> tuple:
    """``(commit_limit_mb, commit_used_mb)`` from ``ullTotalPageFile``/``ullAvailPageFile`` (commit)."""
    return pagefile_total_mb, pagefile_total_mb - pagefile_avail_mb


def _windows_pagefile() -> Optional[tuple]:
    class _Status(ctypes.Structure):
        _fields_ = [
            ("dwLength", ctypes.c_ulong),
            ("dwMemoryLoad", ctypes.c_ulong),
            ("ullTotalPhys", ctypes.c_ulonglong),
            ("_ull_avail_phys_unread", ctypes.c_ulonglong),
            ("ullTotalPageFile", ctypes.c_ulonglong),
            ("ullAvailPageFile", ctypes.c_ulonglong),
            ("ullTotalVirtual", ctypes.c_ulonglong),
            ("ullAvailVirtual", ctypes.c_ulonglong),
            ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
        ]

    status = _Status()
    status.dwLength = ctypes.sizeof(_Status)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        return None
    return _mb(status.ullTotalPageFile), _mb(status.ullAvailPageFile)


def _darwin_swap() -> Optional[tuple]:
    """``(total_mb, used_mb)`` from ``vm.swapusage`` through ``sysctlbyname``; no child process."""

    class _SwapUsage(ctypes.Structure):
        _fields_ = [
            ("total", ctypes.c_uint64),
            ("avail", ctypes.c_uint64),
            ("used", ctypes.c_uint64),
            ("pagesize", ctypes.c_uint32),
            ("encrypted", ctypes.c_bool),
        ]

    buf = _SwapUsage()
    size = ctypes.c_size_t(ctypes.sizeof(buf))
    if ctypes.CDLL(None).sysctlbyname(b"vm.swapusage", ctypes.byref(buf), ctypes.byref(size), None, 0) != 0:
        return None
    return _mb(buf.total), _mb(buf.used)


def read_memory(system: Optional[str] = None, meminfo_text: Optional[str] = None,
                darwin_swap: Optional[Callable] = None, windows_pagefile: Optional[Callable] = None,
                ram: Optional[tuple] = None) -> tuple:
    """``(ram_total_mb, ram_free_mb, commit_limit_mb, commit_used_mb)``; a failed axis is ``None``.

    RAM comes from ``host_sampler.avail_mb`` (the one in-engine reader); the arguments inject the
    host for tests.
    """
    system = system or gpu_sample.host_system()
    avail, total = ram if ram is not None else host_sampler.avail_mb()
    limit = used = None
    try:
        if system == "Windows":
            got = (windows_pagefile or _windows_pagefile)()
            if got:
                limit, used = windows_commit(*got)
        elif system == "Darwin":
            limit, used = darwin_commit(total, avail, (darwin_swap or _darwin_swap)())
        else:
            if meminfo_text is None:
                with open("/proc/meminfo", "r", encoding="utf-8", errors="replace") as fh:
                    meminfo_text = fh.read()
            limit, used = linux_commit(parse_meminfo(meminfo_text), avail)
    except Exception:
        limit = used = None
    return total, avail, limit, used


def read_cpu_model() -> Optional[str]:
    system = gpu_sample.host_system()
    if system == "Windows":
        import winreg

        key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0")
        try:
            return str(winreg.QueryValueEx(key, "ProcessorNameString")[0]).strip() or None
        finally:
            winreg.CloseKey(key)
    if system == "Darwin":
        buf = ctypes.create_string_buffer(256)
        size = ctypes.c_size_t(256)
        if ctypes.CDLL(None).sysctlbyname(b"machdep.cpu.brand_string", buf, ctypes.byref(size), None, 0) != 0:
            return None
        return buf.value.decode("utf-8", "replace").strip() or None
    with open("/proc/cpuinfo", "r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if line.lower().startswith(("model name", "hardware", "cpu model")):
                return line.partition(":")[2].strip() or None
    return None


def read_cpu_pct() -> Optional[float]:
    """Busy percent from ``host_sampler.read_load`` (unclamped POSIX load-per-core read as percent)."""
    load = host_sampler.read_load().get("cpu_load")
    return None if load is None else round(min(load, 1.0) * 100.0, 1)


def disk_floor_gb() -> float:
    raw = os.environ.get("COORDINATOR_DISK_FLOOR_GB")
    try:
        value = float(raw) if raw else DEFAULT_DISK_FLOOR_GB
    except ValueError:
        return DEFAULT_DISK_FLOOR_GB
    return value if value >= 0 else DEFAULT_DISK_FLOOR_GB


def _disk_mounts() -> list:
    system = gpu_sample.host_system()
    if system == "Windows":
        kernel32 = ctypes.windll.kernel32
        mask = kernel32.GetLogicalDrives()
        return [
            chr(65 + i) + ":\\"
            for i in range(26)
            if mask & (1 << i) and kernel32.GetDriveTypeW(chr(65 + i) + ":\\") == 3
        ]
    if system == "Linux":
        mounts: list = []
        seen: set = set()
        with open("/proc/mounts", "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) < 3 or parts[2] in _PSEUDO_FS or not parts[0].startswith("/") or parts[0] in seen:
                    continue
                seen.add(parts[0])
                mounts.append(parts[1].replace("\\040", " "))
        return mounts or ["/"]
    return ["/"]


def read_disks(mounts: Optional[list] = None, floor: Optional[float] = None) -> list:
    """``[{mount, total_gb, free_gb, floor_gb}]`` per fixed disk; an unreadable mount is skipped."""
    floor = disk_floor_gb() if floor is None else floor
    rows = []
    for mount in mounts if mounts is not None else _try(_disk_mounts, []):
        try:
            usage = shutil.disk_usage(mount)
        except OSError:
            continue
        rows.append({
            "mount": mount,
            "total_gb": round(usage.total / _GIB, 1),
            "free_gb": round(usage.free / _GIB, 1),
            "floor_gb": floor,
        })
    return rows


def read_gpus() -> list:
    """GPU rows from ``gpu_sample.sample`` (NVML in-process: no ``nvidia-smi`` spawn); ``[]`` when none."""
    gpus = gpu_sample.sample().get("gpus")
    return gpus if isinstance(gpus, list) else []


def read_sessions() -> Optional[int]:
    """Count of session records under the claude config dir (``box_load.read_sessions``); ``None`` when
    the directory holds none."""
    found = box_load.read_sessions()
    return len(found) if found else None


def read_jobs() -> list:
    """This box's admission grants whose job has not ended: ``[{run, job_type, gpu_index, granted_at, ...,
    granted: True}]``. ``granted`` marks a ledger row: it says nothing about whether the job started."""
    home = _home()
    local = box_registry.local_box_id(home)
    return [
        {**{k: g.get(k) for k in _JOB_KEYS}, "granted": True}
        for g in capacity_admit.read_held({}, home)
        if g.get("box_id") is None or box_registry.same_box(g["box_id"], local)
    ]


def _slot_holder(name: str, jobs: list) -> Optional[str]:
    """Holder of the ``<name>-slot.json`` record beside ``box_hold``'s ``hold.json`` (``session_id``/``holder``);
    for ``gpu`` without a record, the run of the first grant that pins a GPU index."""
    try:
        record = json.loads((box_hold._hold_path().parent / (name + "-slot.json")).read_text("utf-8"))
        holder = record.get("session_id") or record.get("holder") if isinstance(record, dict) else None
        if holder:
            return str(holder)
    except (OSError, ValueError):
        pass
    if name == "gpu":
        for job in jobs:
            if job.get("gpu_index") is not None and job.get("run"):
                return str(job["run"])
    return None


_WIN_PREV: dict = {}
_WIN_COLD_GAP_S = 0.25
_NO_ROW_LIMIT = 10 ** 6


_FILETIME_UNIX_EPOCH_S = 11644473600
_FILETIME_PER_S = 10_000_000
# invariant: a manager ancestor's multi-day age is never inherited by a fresh process it launched.
_MANAGER_COMMS = frozenset({
    "sh", "bash", "zsh", "fish", "dash", "ksh", "csh", "tcsh", "login", "sudo", "su", "sshd", "sshd-session",
    "tmux", "screen", "launchd", "systemd", "init", "cron", "crond", "terminal", "iterm2", "conhost.exe",
    "cmd.exe", "powershell.exe", "pwsh.exe", "explorer.exe", "services.exe", "svchost.exe", "wininit.exe",
})
_MAX_TREE_HOPS = 64


def _is_manager(comm: Any) -> bool:
    name = os.path.basename(str(comm or "")).lstrip("-").lower()
    return name in _MANAGER_COMMS


def parse_etime(text: str) -> Optional[int]:
    """Seconds from ``ps`` ``etime`` (``[[dd-]hh:]mm:ss``); ``None`` when malformed."""
    try:
        days = 0
        body = text
        if "-" in text:
            d, _, body = text.partition("-")
            days = int(d)
        fields = [int(f) for f in body.split(":")]
        if not 2 <= len(fields) <= 3 or any(f < 0 for f in fields) or days < 0:
            return None
        hours, minutes, seconds = (0, *fields) if len(fields) == 2 else fields
        return days * 86400 + hours * 3600 + minutes * 60 + seconds
    except ValueError:
        return None


def _tree_age_s(pid: Any, ages: dict, ppid_map: dict, sampler_pid: int, sessions: dict) -> Optional[int]:
    """Age of the topmost ancestor of ``pid`` (itself included) that is a job, not a session or manager.

    The walk stops before pid 0/1, the sampler, a session process, a manager comm, a revisited pid
    and any ancestor without an age row; ``None`` when ``pid`` itself has no age row.
    """
    if pid not in ages:
        return None
    best = ages[pid][0]
    seen = {pid}
    cur = ppid_map.get(pid)
    for _ in range(_MAX_TREE_HOPS):
        if (not isinstance(cur, int) or cur in (0, 1) or cur in seen or cur == sampler_pid
                or cur in sessions or cur not in ages or _is_manager(ages[cur][1])):
            break
        seen.add(cur)
        best = ages[cur][0]
        cur = ppid_map.get(cur)
    return best


def _attributed_top(rows: list, ppid_map: dict) -> list:
    """Top `TOP_N` rows by pcpu as `{pid, comm, pcpu, session, repo}` plus `age_s` and `tree_age_s`
    when the row table carries process age, then up to `LONG_LIVED_EXTRA` further unattributed rows
    (session `?`, `pcpu` at least `LONG_LIVED_MIN_PCPU`) whose `tree_age_s` is at least `LONG_LIVED_TREE_AGE_S`; never raises."""
    try:
        ranked = sorted(rows, key=lambda r: r["pcpu"], reverse=True)
        top = ranked[:TOP_N]
        ages = {r["pid"]: (r["age_s"], r.get("comm")) for r in rows
                if isinstance(r.get("age_s"), (int, float)) and not isinstance(r.get("age_s"), bool)}
        sampler = os.getpid()
        sessions = box_load.read_sessions()

        def _slim(r: dict) -> dict:
            entry = {"pid": r["pid"], "comm": r["comm"], "pcpu": r["pcpu"]}
            if r["pid"] in ages:
                entry["age_s"] = ages[r["pid"]][0]
                tree = _try(lambda p=r["pid"]: _tree_age_s(p, ages, ppid_map, sampler, sessions))
                if tree is not None:
                    entry["tree_age_s"] = tree
            return entry

        slim = [_slim(r) for r in top]
        candidates = [r for r in ranked[TOP_N:] if r["pcpu"] >= LONG_LIVED_MIN_PCPU and not fleet_balance.is_system_daemon(r.get("comm"))]
        extras = [e for e in map(_slim, candidates[:_LONG_LIVED_SCAN])
                  if e.get("tree_age_s", 0) >= LONG_LIVED_TREE_AGE_S]
        found = box_load.read_sessions()
        kept = box_load.attribute(slim, ppid_map, found)
        kept.extend([e for e in box_load.attribute(extras, ppid_map, found) if e.get("session") == "?"][:LONG_LIVED_EXTRA])
        return kept
    except Exception:
        return []


def _windows_top_cpu() -> list:
    """Spawn-free Windows top CPU from a module-held previous sample; a cold start waits one short gap."""
    global _WIN_PREV
    rows, state = box_load.windows_top_processes(_WIN_PREV, _NO_ROW_LIMIT)
    if not rows and not _WIN_PREV:
        time.sleep(_WIN_COLD_GAP_S)
        rows, state = box_load.windows_top_processes(state, _NO_ROW_LIMIT)
    _WIN_PREV = state
    return _attributed_top(_with_windows_age(rows, state), {r["pid"]: r.get("ppid") for r in rows})


def _with_windows_age(rows: list, state: dict, now: Optional[float] = None) -> list:
    """Rows plus ``age_s`` seconds from the creation FILETIME (100 ns ticks since 1601) held in ``state``;
    a row with no creation time stays without an age."""
    stamp = time.time() if now is None else now
    held = state.get("cpu", {}) if isinstance(state, dict) else {}
    out = []
    for r in rows:
        row = dict(r)
        entry = held.get(r.get("pid"))
        if entry and isinstance(entry[0], int) and entry[0] > 0:
            row["age_s"] = max(0, int(stamp - (entry[0] / _FILETIME_PER_S - _FILETIME_UNIX_EPOCH_S)))
        out.append(row)
    return out


def _top_cpu() -> list:
    try:
        if gpu_sample.host_system() == "Windows":
            return _windows_top_cpu()
        return _posix_top_cpu(_posix_rows())
    except Exception:
        return []


def _windows_top_ram() -> list:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    psapi = ctypes.WinDLL("psapi", use_last_error=True)

    class _Counters(ctypes.Structure):
        _fields_ = [("cb", ctypes.c_ulong), ("PageFaultCount", ctypes.c_ulong)] + [
            (n, ctypes.c_size_t)
            for n in ("PeakWorkingSetSize", "WorkingSetSize", "QuotaPeakPagedPoolUsage", "QuotaPagedPoolUsage",
                      "QuotaPeakNonPagedPoolUsage", "QuotaNonPagedPoolUsage", "PagefileUsage",
                      "PeakPagefileUsage")
        ]

    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.QueryFullProcessImageNameW.argtypes = [
        ctypes.c_void_p, ctypes.c_ulong, ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_ulong)]
    psapi.GetProcessMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.POINTER(_Counters), ctypes.c_ulong]
    pids = (ctypes.c_ulong * 8192)()
    needed = ctypes.c_ulong()
    if not psapi.EnumProcesses(pids, ctypes.sizeof(pids), ctypes.byref(needed)):
        return []
    rows = []
    for pid in pids[: needed.value // ctypes.sizeof(ctypes.c_ulong)]:
        handle = kernel32.OpenProcess(0x1000, 0, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            continue
        try:
            counters = _Counters()
            counters.cb = ctypes.sizeof(counters)
            if not psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
                continue
            path = ctypes.create_unicode_buffer(520)
            length = ctypes.c_ulong(520)
            name = path.value if kernel32.QueryFullProcessImageNameW(handle, 0, path, ctypes.byref(length)) else ""
            rows.append({"pid": int(pid), "comm": os.path.basename(name) or "?",
                         "rss_mb": _mb(counters.WorkingSetSize)})
        finally:
            kernel32.CloseHandle(handle)
    return sorted(rows, key=lambda r: r["rss_mb"], reverse=True)[:TOP_N]


def _posix_ps() -> list:
    """Every process as ``{pid, ppid, comm, pcpu, rss_mb, age_s}`` from one ``ps`` spawn; ``[]`` on failure.
    A row whose ``etime`` is malformed is kept without ``age_s``."""
    done = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,rss=,pcpu=,etime=,comm="], stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, timeout=_SPAWN_TIMEOUT_S, **no_console_creationflags())
    if done.returncode != 0:
        return []
    rows = []
    for line in done.stdout.decode("utf-8", "replace").splitlines():
        parts = line.split(None, 5)
        if len(parts) == 6 and parts[0].isdigit() and parts[1].isdigit() and parts[2].isdigit():
            try:
                pcpu = float(parts[3])
            except ValueError:
                continue
            row = {"pid": int(parts[0]), "ppid": int(parts[1]), "comm": parts[5].strip(),
                   "pcpu": pcpu, "rss_mb": int(parts[2]) // 1024}
            age = parse_etime(parts[4])
            if age is not None:
                row["age_s"] = age
            rows.append(row)
    return rows


def _linux_proc_rows() -> list:
    """The rows of `_posix_ps`, read from ``/proc`` without a child."""
    now, rows = time.time(), []
    for r in proc_census._linux_rows():
        if None in (r["ppid"], r["cpu_s"], r["rss_mb"]):
            continue
        row = {"pid": r["pid"], "ppid": r["ppid"], "comm": r["comm"], "pcpu": 0.0, "rss_mb": int(r["rss_mb"])}
        if r["start"] is not None:
            age = max(now - r["start"], 0.0)
            row["age_s"] = int(age)
            row["pcpu"] = round(100.0 * r["cpu_s"] / age, 1) if age else 0.0
        rows.append(row)
    return rows


def _posix_rows() -> list:
    return _linux_proc_rows() if gpu_sample.host_system() == "Linux" else _posix_ps()


def _posix_top_cpu(rows: list) -> list:
    return _attributed_top(rows, {r["pid"]: r.get("ppid") for r in rows})


def _posix_top_ram(rows: list) -> list:
    top = sorted(rows, key=lambda r: r["rss_mb"], reverse=True)[:TOP_N]
    return [{"pid": r["pid"], "comm": r["comm"], "rss_mb": r["rss_mb"]} for r in top]


def _top_ram() -> list:
    return _windows_top_ram() if gpu_sample.host_system() == "Windows" else _posix_top_ram(_posix_rows())


def _shared_top_readers(table: dict) -> None:
    """Point default ``top_cpu``/``top_ram`` at one lazily-read POSIX process table; injected readers stay."""
    if table.get("top_cpu") is not _top_cpu or table.get("top_ram") is not _top_ram:
        return
    if gpu_sample.host_system() == "Windows":
        return
    cache: list = []

    def rows() -> list:
        if not cache:
            cache.append(_posix_rows())
        return cache[0]

    table["top_cpu"] = lambda: _posix_top_cpu(rows())
    table["top_ram"] = lambda: _posix_top_ram(rows())


def _alias() -> str:
    return fleet_live.box_alias(None)


def _box() -> str:
    from coordinator_core.group_em.box_registry import local_box_id

    return local_box_id()


_DEFAULT_READERS: dict = {
    "box": _box,
    "alias": _alias,
    "os": gpu_sample.host_system,
    "cores": os.cpu_count,
    "cpu_model": read_cpu_model,
    "memory": read_memory,
    "cpu_pct": read_cpu_pct,
    "load5": box_load.read_load5,
    "gpus": read_gpus,
    "disks": read_disks,
    "sessions": read_sessions,
    "jobs": read_jobs,
    "gpu_slot_holder": None,
    "editor_slot_holder": None,
    "top_cpu": _top_cpu,
    "top_ram": _top_ram,
    "verdicts": capacity_record.local_verdicts,
}


def sample(now: Optional[float] = None, readers: Optional[dict] = None) -> dict:
    """This box's row, keyed exactly by ``fleet_live.FIELDS`` with ``state`` ``ok``.

    ``readers`` overrides entries of the default reader table (each a zero-argument callable;
    ``memory`` returns ``(ram_total_mb, ram_free_mb, commit_limit_mb, commit_used_mb)``). Never raises.
    """
    table = dict(_DEFAULT_READERS)
    if readers:
        table.update(readers)
    _shared_top_readers(table)
    stamp = time.time() if now is None else now

    def read(name: str, default: Any = None) -> Any:
        fn = table.get(name)
        return _try(fn, default) if fn is not None else default

    row = fleet_live.empty_row(read("box"), fleet_live.STATE_OK)
    for name in ("alias", "os", "cores", "cpu_model", "cpu_pct", "load5", "sessions"):
        row[name] = read(name)
    memory = read("memory", (None, None, None, None))
    if not isinstance(memory, (tuple, list)) or len(memory) != 4:
        memory = (None, None, None, None)
    row["ram_total_mb"], row["ram_free_mb"], row["commit_limit_mb"], row["commit_used_mb"] = memory
    gpus = read("gpus", [])
    row["gpus"] = gpus if isinstance(gpus, list) else []
    used = [g["vram_used_mib"] for g in row["gpus"] if isinstance(g, dict) and g.get("vram_used_mib") is not None]
    utils = [g["util_pct"] for g in row["gpus"] if isinstance(g, dict) and g.get("util_pct") is not None]
    row["vram_used_mib"] = sum(used) if used else None
    row["gpu_util_pct"] = max(utils) if utils else None
    disks = read("disks", [])
    row["disks"] = disks if isinstance(disks, list) else []
    jobs = read("jobs", [])
    row["jobs"] = jobs if isinstance(jobs, list) else []
    for name in ("gpu_slot_holder", "editor_slot_holder"):
        if table.get(name) is None:
            row[name] = _try(lambda n=name[:-12]: _slot_holder(n, row["jobs"]))
        else:
            row[name] = read(name)
    for name in ("top_cpu", "top_ram"):
        value = read(name, [])
        row[name] = value if isinstance(value, list) else []
    # The stamped saturation and memory-governor verdicts ride the row to the G-EM box, which cannot
    # read this box's root; a key not in fleet_live.FIELDS is not on the row and is skipped.
    verdicts = read("verdicts", {})
    for name in _VERDICT_KEYS:
        if name in row and isinstance(verdicts, dict):
            row[name] = verdicts.get(name)
    row["maxima_source"] = "live"
    row["sampled_at"] = stamp
    row["last_seen"] = stamp
    return row
