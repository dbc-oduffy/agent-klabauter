"""Shared host layer for the box-memory CLIs.

Stdlib plus optional psutil. Imports cleanly on every OS; Win32 bindings are created lazily
inside the functions that use them. No module-level `coordinator_core` import; available
memory comes from `host_sampler.avail_mb`, imported inside `read_memory_status`.

Family exit codes: 0 ok, 1 operational failure, 2 usage, 3 not elevated, 4 admission HOLD
(`box-memory-snapshot --admit-peak` only), 5 cannot leave the Claude Code session's job
(`session_detach.ensure_detached` refusal), 6 unsupported host.
"""

from __future__ import annotations

import contextlib
import importlib
import importlib.util
import re
import struct
import sys
import types
from dataclasses import dataclass
from pathlib import Path

GIB = 1024**3
CANNOT_DETACH_EXIT = 5
UNSUPPORTED_HOST_EXIT = 6

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_PROCESS_SET_QUOTA = 0x0100


def unsupported(prog: str, platform: str, reason: str) -> int:
    """Print the one-line unsupported-host message on stderr; return UNSUPPORTED_HOST_EXIT."""
    print(f"{prog}: unsupported host ({platform}): {reason}", file=sys.stderr)
    return UNSUPPORTED_HOST_EXIT


def require_psutil(prog: str) -> int | None:
    """Return None when psutil imports; otherwise print one stderr line and return 1."""
    try:
        _load_psutil()
    except ImportError:
        print(f"{prog}: psutil is required (pip install psutil)", file=sys.stderr)
        return 1
    return None


def _load_psutil() -> types.ModuleType:
    try:
        return importlib.import_module("psutil")
    except ModuleNotFoundError as exc:
        if exc.name != "psutil":
            raise
        try:
            _engine_module("coordinator_core")
        except OSError:
            raise exc
        return importlib.import_module("psutil")


def load_governor(path: Path | None = None) -> types.ModuleType:
    """Load group-em-memory-governor.py by path; the only loader of that file.

    `path` defaults to the governor beside this module's `lib/` directory.
    """
    if path is None:
        path = Path(__file__).resolve().parents[1] / "group-em-memory-governor.py"
    spec = importlib.util.spec_from_file_location("group_em_memory_governor", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load governor from {path}")
    module = importlib.util.module_from_spec(spec)
    # @dataclass resolves string annotations through sys.modules[cls.__module__].
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(spec.name, None)
        raise
    return module


@dataclass(frozen=True)
class ProcRow:
    """One process from the system process table; `private_bytes` is PrivatePageCount."""

    pid: int
    ppid: int
    create_time: float
    working_set_bytes: int
    private_bytes: int
    image: str


_SPI_NEXT = struct.Struct("<I")
_SPI_CREATE_TIME = struct.Struct("<q")
_SPI_IMAGE = struct.Struct("<HHxxxxQ")
_SPI_IDS = struct.Struct("<QQ")
_SPI_SIZE = struct.Struct("<Q")
_SPI_OFF_CREATE = 32
_SPI_OFF_IMAGE = 56
_SPI_OFF_PID = 80
_SPI_OFF_WS = 144
_SPI_OFF_PRIVATE = 200
_SPI_MIN_LEN = 208
_FILETIME_EPOCH_DELTA_S = 11644473600


def parse_process_information(buf: bytes, base: int | None = None) -> list[ProcRow]:
    """Parse a 64-bit SYSTEM_PROCESS_INFORMATION chain; pure, no I/O, any OS.

    Walks `NextEntryOffset` until 0. `base` is the buffer's own address: the kernel stores each
    image name as an absolute pointer into the same buffer, so without `base` every `image` is "".
    A truncated or non-advancing chain ends the walk rather than raising.
    """
    rows: list[ProcRow] = []
    size = len(buf)
    off = 0
    while off + _SPI_MIN_LEN <= size:
        (nxt,) = _SPI_NEXT.unpack_from(buf, off)
        (create,) = _SPI_CREATE_TIME.unpack_from(buf, off + _SPI_OFF_CREATE)
        name_len, _max, name_ptr = _SPI_IMAGE.unpack_from(buf, off + _SPI_OFF_IMAGE)
        pid, ppid = _SPI_IDS.unpack_from(buf, off + _SPI_OFF_PID)
        (working_set,) = _SPI_SIZE.unpack_from(buf, off + _SPI_OFF_WS)
        (private,) = _SPI_SIZE.unpack_from(buf, off + _SPI_OFF_PRIVATE)
        image = ""
        if base is not None and name_ptr and name_len:
            start = name_ptr - base
            if 0 <= start and start + name_len <= size:
                image = bytes(buf[start : start + name_len]).decode("utf-16-le", "replace")
        rows.append(
            ProcRow(
                pid=pid,
                ppid=ppid,
                create_time=create / 1e7 - _FILETIME_EPOCH_DELTA_S if create else 0.0,
                working_set_bytes=working_set,
                private_bytes=private,
                image=image,
            )
        )
        if nxt == 0 or off + nxt <= off:
            break
        off += nxt
    return rows


def proc_table() -> list[ProcRow]:
    """Every process via one NtQuerySystemInformation(SystemProcessInformation) read. Windows only.

    Opens no process. Retries with a larger buffer on STATUS_INFO_LENGTH_MISMATCH; raises OSError.
    """
    import ctypes

    if struct.calcsize("P") != 8:
        raise OSError("proc_table requires a 64-bit interpreter")
    nt = ctypes.WinDLL("ntdll")
    nt.NtQuerySystemInformation.restype = ctypes.c_long
    nt.NtQuerySystemInformation.argtypes = [
        ctypes.c_ulong,
        ctypes.c_void_p,
        ctypes.c_ulong,
        ctypes.POINTER(ctypes.c_ulong),
    ]
    size = 1 << 21
    for _ in range(8):
        buf = ctypes.create_string_buffer(size)
        needed = ctypes.c_ulong(0)
        status = nt.NtQuerySystemInformation(5, buf, size, ctypes.byref(needed))
        if status == 0:
            return parse_process_information(buf.raw, ctypes.addressof(buf))
        if (status & 0xFFFFFFFF) != 0xC0000004:
            raise OSError(f"NtQuerySystemInformation failed: NTSTATUS {status & 0xFFFFFFFF:#x}")
        size = max(size * 2, int(needed.value) + (1 << 16))
    raise OSError("NtQuerySystemInformation: process table kept growing")


def proc_cmdline(pid: int) -> str:
    """Command line of one pid (one open); "" when unreadable or the process is gone."""
    psutil = _load_psutil()

    try:
        return " ".join(psutil.Process(pid).cmdline())
    except (psutil.Error, OSError):
        return ""


@dataclass(frozen=True)
class MemoryStatus:
    """Physical and commit memory, in bytes."""

    avail_phys: int
    total_phys: int
    commit_used: int
    commit_limit: int


def _host_sampler(repo_root: Path | None = None) -> types.ModuleType:
    """Import `coordinator_core.telemetry.host_sampler` (see `_engine_module`)."""
    return _engine_module("coordinator_core.telemetry.host_sampler", repo_root)


def _engine_module(name: str, repo_root: Path | None = None) -> types.ModuleType:
    """Import the engine module ``name``, falling back to this checkout's root.

    A bare system interpreter has no installed coordinator_core; the checkout root (resolved from
    this file) is tried before giving up. An ambient coordinator_core lacking the module stays
    cached in `sys.modules` after the first miss and shadows the checkout, so the miss evicts it
    before the retry (restored if the retry fails too). Raises OSError naming the missing module.
    """
    try:
        return importlib.import_module(name)
    except ModuleNotFoundError:
        pass
    root = repo_root if repo_root is not None else Path(__file__).resolve().parents[3]
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    evicted: dict[str, types.ModuleType] = {}
    if (root / "coordinator_core").is_dir():
        for mod in [m for m in sys.modules if m == "coordinator_core" or m.startswith("coordinator_core.")]:
            evicted[mod] = sys.modules.pop(mod)
    importlib.invalidate_caches()
    try:
        return importlib.import_module(name)
    except ModuleNotFoundError as exc:
        for mod in [m for m in sys.modules if m == "coordinator_core" or m.startswith("coordinator_core.")]:
            del sys.modules[mod]
        sys.modules.update(evicted)
        raise OSError(f"cannot import {name} (missing module {exc.name!r}; looked in {root})") from exc


def memory_status_darwin(avail_mb_fn=None, vm_fn=None, swap_fn=None) -> MemoryStatus:
    """macOS memory status; raises OSError when available memory is unreadable.

    Available is the kernel figure from `host_sampler.avail_mb` (free + inactive + speculative
    pages). macOS has no commit limit, so commit_limit is physical + current swap capacity and
    commit_used is (physical - available) + swap in use; swap grows on demand, so the limit is a
    floor, not a ceiling. Per-process footprint on macOS is `ri_phys_footprint` (resident +
    compressed + swapped), read by the governor; it exceeds `ps` RSS for a compressed or swapped
    process by design.
    """
    if avail_mb_fn is None:
        avail_mb_fn = _host_sampler().avail_mb
    if vm_fn is None or swap_fn is None:
        psutil = _load_psutil()

        vm_fn = vm_fn or (lambda: psutil.virtual_memory().total)
        swap_fn = swap_fn or (lambda: (lambda s: (s.total, s.used))(psutil.swap_memory()))
    avail_mb, _total_mb = avail_mb_fn()
    if avail_mb is None:
        raise OSError("available physical memory unreadable")
    total = int(vm_fn())
    swap_total, swap_used = swap_fn()
    avail = min(int(avail_mb) * 1048576, total)
    return MemoryStatus(
        avail_phys=avail,
        total_phys=total,
        commit_used=(total - avail) + int(swap_used),
        commit_limit=total + int(swap_total),
    )


def parse_meminfo(text: str) -> dict[str, int]:
    """/proc/meminfo as {field: bytes}; every field is kB there, a line without a numeric value is skipped."""
    out: dict[str, int] = {}
    for line in text.splitlines():
        key, _, rest = line.partition(":")
        parts = rest.split()
        if parts and parts[0].isdigit():
            out[key.strip()] = int(parts[0]) * 1024
    return out


def _read_text(path: str) -> str:
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def memory_status_linux(meminfo_text: str | None = None, avail_mb_fn=None) -> MemoryStatus:
    """Linux memory status from /proc/meminfo; raises OSError when MemTotal or available memory is unreadable.

    Same shape as `memory_status_darwin`: available is `host_sampler.avail_mb` (capped at MemTotal),
    commit_limit is physical + swap capacity, commit_used is (physical - available) + swap in use.
    """
    info = parse_meminfo(_read_text("/proc/meminfo") if meminfo_text is None else meminfo_text)
    if "MemTotal" not in info:
        raise OSError("MemTotal missing from /proc/meminfo")
    avail_mb, _total_mb = (avail_mb_fn or _host_sampler().avail_mb)()
    if avail_mb is None:
        raise OSError("available physical memory unreadable")
    total = info["MemTotal"]
    avail = min(int(avail_mb) * 1048576, total)
    swap_total = info.get("SwapTotal", 0)
    swap_used = max(0, swap_total - info.get("SwapFree", 0))
    return MemoryStatus(
        avail_phys=avail,
        total_phys=total,
        commit_used=(total - avail) + swap_used,
        commit_limit=total + swap_total,
    )


def linux_cached_bytes(meminfo_text: str | None = None) -> int | None:
    """`Cached` of /proc/meminfo in bytes; None when absent."""
    return parse_meminfo(_read_text("/proc/meminfo") if meminfo_text is None else meminfo_text).get("Cached")


def read_psi_memory(psi_text: str | None = None) -> dict[str, float] | None:
    """Memory pressure from /proc/pressure/memory: {"some_avg10": .., "full_avg10": ..}; None when unreadable.

    Linux has no macOS `memory_pressure`; PSI is its pressure signal."""
    try:
        text = _read_text("/proc/pressure/memory") if psi_text is None else psi_text
    except OSError:
        return None
    out: dict[str, float] = {}
    for line in text.splitlines():
        kind, _, rest = line.partition(" ")
        for field in rest.split():
            name, _, value = field.partition("=")
            if kind in ("some", "full") and name == "avg10":
                try:
                    out[f"{kind}_avg10"] = float(value)
                except ValueError:
                    pass
    return out or None


_TOP_MEM = re.compile(r"^\s*\d+\s+(\d+)([BKMGT])[+-]?\s+fseventsd\s*$", re.MULTILINE)
_TOP_MB = {"B": 1 / (1024 * 1024), "K": 1 / 1024, "M": 1.0, "G": 1024.0, "T": 1024.0 * 1024}


def _top_fseventsd() -> str:
    """`top`'s one sample of the fseventsd process, or "" when it is not running."""
    import subprocess

    psutil = _load_psutil()
    pid = next((p.pid for p in psutil.process_iter(["name"]) if p.info["name"] == "fseventsd"), None)
    if pid is None:
        return ""
    return subprocess.run(
        ["/usr/bin/top", "-l", "1", "-stats", "pid,mem,command", "-pid", str(pid)],
        capture_output=True, text=True, timeout=2.0, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout


def fseventsd_mb_darwin(top_text: str | None = None) -> float | None:
    """macOS memory held by fseventsd in MB, compressed and swapped pages included; None on any failure.

    Read through `top` because fseventsd runs as root."""
    try:
        match = _TOP_MEM.search(_top_fseventsd() if top_text is None else top_text)
    except Exception:  # noqa: BLE001 -- an advisory read never fails the snapshot
        return None
    return int(match.group(1)) * _TOP_MB[match.group(2)] if match else None


def read_memory_status() -> MemoryStatus:
    """Read GlobalMemoryStatusEx (Windows), /proc/meminfo (Linux) or the macOS equivalent; raises OSError on failure."""
    if sys.platform == "darwin":
        return memory_status_darwin()
    if sys.platform.startswith("linux"):
        return memory_status_linux()
    import ctypes

    class _MEMORYSTATUSEX(ctypes.Structure):
        _fields_ = [
            ("dwLength", ctypes.c_uint32),
            ("dwMemoryLoad", ctypes.c_uint32),
            ("ullTotalPhys", ctypes.c_uint64),
            ("_ull_avail_phys_unread", ctypes.c_uint64),
            ("ullTotalPageFile", ctypes.c_uint64),
            ("ullAvailPageFile", ctypes.c_uint64),
            ("ullTotalVirtual", ctypes.c_uint64),
            ("ullAvailVirtual", ctypes.c_uint64),
            ("ullAvailExtendedVirtual", ctypes.c_uint64),
        ]

    stat = _MEMORYSTATUSEX()
    stat.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
        raise ctypes.WinError()
    avail_mb, _total_mb = _host_sampler().avail_mb()
    if avail_mb is None:
        raise OSError("available physical memory unreadable")
    return MemoryStatus(
        avail_phys=int(avail_mb) * 1048576,
        total_phys=int(stat.ullTotalPhys),
        commit_used=int(stat.ullTotalPageFile - stat.ullAvailPageFile),
        commit_limit=int(stat.ullTotalPageFile),
    )


def _group_em_live() -> bool:
    """True when a live box-wide group-em holder exists; any failure reads as not live."""
    try:
        _host_sampler()  # puts this checkout's root on sys.path when coordinator_core is not installed
        from coordinator_core.group_em import gem_home

        return gem_home.gem_holder() is not None
    except Exception:
        return False


def trim_file_cache() -> str | None:
    """Fire the PM-installed BoxCacheTrim task once (Windows only), gated on a live group-em as the
    governor's trims are; this run's result line, or None when nothing was fired. Bounded by
    `file_cache_trim.GOVERNOR_WAIT_SECONDS`. Callers fire it only on a breach, never per admit."""
    if sys.platform != "win32":
        return None
    lib = str(Path(__file__).resolve().parent)
    if lib not in sys.path:
        sys.path.insert(0, lib)
    try:
        from file_cache_trim import fire_box_cache_trim
    except ImportError:
        return None
    return fire_box_cache_trim(live_fn=_group_em_live)


def nonpaged_pool_bytes() -> int:
    """Kernel nonpaged pool size via GetPerformanceInfo. Windows only."""
    import ctypes
    from ctypes import wintypes

    class _PERFORMANCE_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("CommitTotal", ctypes.c_size_t),
            ("CommitLimit", ctypes.c_size_t),
            ("CommitPeak", ctypes.c_size_t),
            ("PhysicalTotal", ctypes.c_size_t),
            ("PhysicalAvailable", ctypes.c_size_t),
            ("SystemCache", ctypes.c_size_t),
            ("KernelTotal", ctypes.c_size_t),
            ("KernelPaged", ctypes.c_size_t),
            ("KernelNonpaged", ctypes.c_size_t),
            ("PageSize", ctypes.c_size_t),
            ("HandleCount", wintypes.DWORD),
            ("ProcessCount", wintypes.DWORD),
            ("ThreadCount", wintypes.DWORD),
        ]

    info = _PERFORMANCE_INFORMATION()
    info.cb = ctypes.sizeof(_PERFORMANCE_INFORMATION)
    psapi = ctypes.WinDLL("psapi", use_last_error=True)
    if not psapi.GetPerformanceInfo(ctypes.byref(info), info.cb):
        raise ctypes.WinError(ctypes.get_last_error())
    return int(info.KernelNonpaged) * int(info.PageSize)


def empty_working_set(pid: int) -> None:
    """Trim one process's working set; a no-op when the handle is denied or the trim fails. Windows only."""
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel32.OpenProcess(
        _PROCESS_QUERY_LIMITED_INFORMATION | _PROCESS_SET_QUOTA, False, pid
    )
    if not handle:
        return
    try:
        kernel32.K32EmptyWorkingSet.argtypes = [wintypes.HANDLE]
        kernel32.K32EmptyWorkingSet(handle)
    finally:
        kernel32.CloseHandle(handle)


_ADMISSION_TAIL_BYTES = 1 << 20


def admission_file() -> Path:
    """Default admission channel: ``<settings-home>/state/group-em/box/admission.jsonl``."""
    import os

    home = Path(os.environ.get("CLAUDE_HOME") or Path.home())
    new, legacy = home / ".agent-coordinator-settings", home / ".coordinator-claude-settings"
    root = os.environ.get("COORDINATOR_SETTINGS_HOME")
    if root and not (new.exists() and os.path.normcase(os.path.normpath(root)) == os.path.normcase(os.path.normpath(str(legacy)))):
        base = Path(root)
    else:
        base = legacy if legacy.exists() and not new.exists() else new
    return base / "state" / "group-em" / "box" / "admission.jsonl"


def tree_rss_mb(pid: int) -> float:
    """RSS in MB of ``pid`` plus its descendants (psutil)."""
    psutil = _load_psutil()

    proc = psutil.Process(pid)
    total = proc.memory_info().rss
    for child in proc.children(recursive=True):
        try:
            total += child.memory_info().rss
        except psutil.Error:
            pass
    return total / (1024 * 1024)


def pid_alive(pid: int) -> bool:
    psutil = _load_psutil()

    return psutil.pid_exists(pid)


_CREATE_TIME_TOLERANCE_S = 1.0


def pid_create_time(pid: int) -> float | None:
    """Process create_time (epoch seconds) of ``pid``, or None when unreadable or gone."""
    psutil = _load_psutil()

    try:
        return float(psutil.Process(pid).create_time())
    except Exception:
        return None


def _num(value) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


_UNSTAMPED_MAX_AGE_S = 6 * 3600.0


def pid_image(pid: int) -> str | None:
    """Executable name of ``pid`` (lower-case), or None when unreadable or gone."""
    psutil = _load_psutil()

    try:
        return str(psutil.Process(pid).name()).lower()
    except Exception:
        return None


DOOR_IMAGES = frozenset({
    "coordinator-invoke.exe", "coordinator-invoke", "box-memory-snapshot.exe", "box-memory-snapshot",
})
_MAX_DOOR_HOPS = 2


def parent_pid(pid: int) -> int | None:
    """Parent pid of ``pid``, or None when unreadable or gone."""
    psutil = _load_psutil()

    try:
        return int(psutil.Process(pid).ppid())
    except Exception:
        return None


def invoking_owner(
    ppid_fn=None, parent_fn=parent_pid, image_fn=pid_image,
    create_time_fn=pid_create_time, alive_fn=pid_alive,
) -> tuple[int, float | None, str | None]:
    """Resolve the process that owns an ``--admit-peak`` reservation: ``(pid, create_time, reason)``.

    Starts at the caller's parent and climbs at most two hops while the current process is a native
    door image, accepting a parent only when it is alive and born no later than the door it spawned
    (a later birth is a reused pid). A validation failure stops the climb at the current door pid
    with ``reason`` naming why; a first parent that is not a door image is the owner, reason None.
    """
    import os

    p = (ppid_fn or os.getppid)()
    hops = 0
    while hops < _MAX_DOOR_HOPS and (image_fn(p) or "") in DOOR_IMAGES:
        born = create_time_fn(p)
        if born is None:
            return p, None, f"door pid {p} birth unreadable"
        g = parent_fn(p)
        if g is None or g <= 0:
            return p, born, f"parent of door pid {p} unreadable"
        if not alive_fn(g):
            return p, born, f"parent pid {g} of door pid {p} is gone"
        g_born = create_time_fn(g)
        if g_born is None:
            return p, born, f"parent pid {g} of door pid {p} birth unreadable"
        if g_born > born + _CREATE_TIME_TOLERANCE_S:
            return p, born, f"parent pid {g} born after door pid {p} (reused pid)"
        p = g
        hops += 1
    return p, create_time_fn(p), None


def _image_is_declared_command(image: str | None, line: dict) -> bool:
    """True when ``image`` is a python-family interpreter or contains the run key's command token."""
    if not image:
        return False
    stem = image.rsplit(".", 1)[0] if image.endswith(".exe") else image
    if stem.startswith(("python", "py")):
        return True
    token = str(line.get("run") or "").split(":", 1)[0].split("-", 1)[0]
    return bool(token) and token in stem


def _pid_holds(line: dict, pid, alive_fn, create_time_fn, image_fn=None, now_fn=None) -> bool:
    """True while ``pid`` is still the process the START ``line`` was written for.

    Dead pid: no. Stamped ``create_time``: the live create_time must match it. Unstamped line
    (no ``create_time``): needs a ``ts`` no older than ``_UNSTAMPED_MAX_AGE_S`` (no ``ts`` never
    holds), a live create_time not later than ``ts`` (a later one is a recycled pid) and, when
    ``image_fn`` is given, a process image that is the declared command.
    """
    if not alive_fn(pid):
        return False
    stamped, ts = _num(line.get("create_time")), _num(line.get("ts"))
    current = create_time_fn(pid)
    if stamped is not None:
        return current is not None and abs(current - stamped) <= _CREATE_TIME_TOLERANCE_S
    if ts is None:
        return False
    if now_fn is not None and now_fn() - ts > _UNSTAMPED_MAX_AGE_S:
        return False
    if current is not None and current > ts + _CREATE_TIME_TOLERANCE_S:
        return False
    return image_fn is None or _image_is_declared_command(image_fn(pid), line)


def _safe_holds(line, pid, alive_fn, create_time_fn, image_fn=None, now_fn=None) -> bool:
    try:
        return _pid_holds(line, pid, alive_fn, create_time_fn, image_fn, now_fn)
    except Exception:
        return False


_SLOT_GRANT_KIND = "group-em-slot-grant"
_SLOT_GRANT_TTL_CEILING_S = 240 * 60
_SLOT_GRANT_NO_START_GRACE_S = 10 * 60


def slot_grants_dir(admission_path) -> Path:
    """Slot-grant store, a sibling of the ``box/`` channel dir: ``<group-em>/slot-grants``."""
    return Path(admission_path).parent.parent / "slot-grants"


def _iso_epoch(value) -> float | None:
    from datetime import datetime, timezone

    if not isinstance(value, str):
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


def _default_issuer_live_fn(grants_dir, now: float) -> types.FunctionType:
    """``issuer_live_fn`` reading the box holder once; False only for a verified holder that is not this issuer or not live."""
    try:
        holder = _engine_module("coordinator_core.group_em.nomination").box_holder(Path(grants_dir).parent, now)
    except Exception:
        holder = None

    def issuer_live(issuer_sid) -> bool:
        if not isinstance(holder, dict):
            return True
        return str(holder.get("session_id") or "") == str(issuer_sid) and bool(holder.get("live"))

    return issuer_live


def _default_grantee_live_fn(sid) -> tuple[bool, str]:
    """``(live, basis)`` from ``session_live_with_basis``; a raise reads as undecidable."""
    return _engine_module("coordinator_core.session.liveness").session_live_with_basis(sid)


def _default_run_terminal_fn(repo_root: Path | None = None) -> types.FunctionType:
    """``run_terminal_fn`` reading the warp run record: True only when ``<run>``'s ``halted.json`` marker is halted, landed, superseded or closed.

    An absent marker, a label that is not a run id, or any read failure answers False (never terminal).
    """
    root = repo_root if repo_root is not None else Path(__file__).resolve().parents[3]

    def run_terminal(run) -> bool:
        return bool(_engine_module("coordinator_core.warp_live", root)._holds_ended_marker(root, run))

    return run_terminal


def _grant_stale(rec, issuer_sid, issuer_live_fn, grantee_live_fn, run_terminal_fn, memo: dict) -> bool:
    """True only on a positive answer that the grant can no longer be used: dead issuer, dead grantee or terminal run.

    A lookup that raises, returns None or reports basis ``"unknown"`` is undecidable and keeps the grant.
    """
    def ask(key: object, fn: types.FunctionType, arg: object) -> object:
        if key not in memo:
            try:
                memo[key] = fn(arg)
            except Exception:
                memo[key] = None
        return memo[key]

    if ask(("issuer", issuer_sid), issuer_live_fn, issuer_sid) is False:
        return True
    grantee = rec.get("grantee_session_id")
    if isinstance(grantee, str) and grantee:
        verdict = ask(("grantee", grantee), grantee_live_fn, grantee)
        if isinstance(verdict, tuple) and len(verdict) == 2 and verdict[0] is False and verdict[1] != "unknown":
            return True
    run = rec.get("run")
    if run_terminal_fn is not None and isinstance(run, str) and ask(("run", run), run_terminal_fn, run) is True:
        return True
    return False


def _grantee_positively_live(grantee, grantee_live_fn, memo: dict) -> bool:
    """True only on a positive ``(True, basis)`` answer (shares ``_grant_stale``'s memo); undecidable is False."""
    if not isinstance(grantee, str) or not grantee:
        return False
    key = ("grantee", grantee)
    if key not in memo:
        try:
            memo[key] = grantee_live_fn(grantee)
        except Exception:
            memo[key] = None
    verdict = memo[key]
    return isinstance(verdict, tuple) and len(verdict) == 2 and verdict[0] is True


def _grant_covered(rec: dict, key: tuple, covered: set) -> bool:
    """True when the ledger already holds a START or END for the grant's (grantee, run), or for a run its
    ``run_prefix`` / ``run_set`` admits under the same grantee."""
    if key in covered:
        return True
    prefix, members = rec.get("run_prefix"), rec.get("run_set")
    prefix = prefix if isinstance(prefix, str) and prefix else None
    members = members if isinstance(members, list) else []
    if prefix is None and not members:
        return False
    return any(
        grantee == key[0] and isinstance(run, str) and ((prefix is not None and run.startswith(prefix)) or run in members)
        for grantee, run in covered
    )


def _grant_holdings(
    grants_dir, covered: set, now: float, *, issuer_live_fn=None, grantee_live_fn=None, run_terminal_fn=None,
) -> list[dict]:
    """One entry per unexpired slot grant whose (grantee, run) has no START or END in the ledger and that can still be used.

    Pure file reads (one listing per issuer, one read per grant), no spawn. A grant is dropped only
    on a positive answer: its issuer is not the live verified box holder (``issuer_live_fn(issuer_sid)``
    is False; the holder is read once per call), its grantee session is positively not live
    (``grantee_live_fn(sid)`` -> ``(False, basis)`` with basis other than ``"unknown"``), or its run
    is terminal (``run_terminal_fn(run)`` is True; None reads the warp run record via ``_default_run_terminal_fn``).
    An exception or undecidable lookup keeps the grant counted. Otherwise a grant counts until it
    expires, is revoked, or its job writes an END; a receipted grant whose grantee is positively live
    outlives ``expires_at`` and the TTL ceiling (the ``check_slot_grant`` rule), and a START or END for
    a run its ``run_prefix`` / ``run_set`` admits covers it. Each row carries the grant's full declared
    peak; ``_holdings`` nets it by the RSS of the pids a START naming the grant's ``slot_id`` holds.
    """
    import json

    if issuer_live_fn is None:
        issuer_live_fn = _default_issuer_live_fn(grants_dir, now)
    if grantee_live_fn is None:
        grantee_live_fn = _default_grantee_live_fn
    if run_terminal_fn is None:
        run_terminal_fn = _default_run_terminal_fn()
    memo: dict = {}
    out = []
    try:
        files = list(Path(grants_dir).glob("*/*.json"))
    except OSError:
        return out
    for file in files:
        try:
            rec = json.loads(file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(rec, dict) or rec.get("kind") != _SLOT_GRANT_KIND:
            continue
        issued, expires = _iso_epoch(rec.get("issued_at")), _iso_epoch(rec.get("expires_at"))
        peak = rec.get("declared_peak_mb")
        if issued is None or expires is None or isinstance(peak, bool) or not isinstance(peak, (int, float)):
            continue
        if peak <= 0 or now < issued:
            continue
        key = (rec.get("grantee_session_id"), rec.get("run"))
        if not now < expires or expires - issued > _SLOT_GRANT_TTL_CEILING_S:
            # past the nominal window only a receipted grant of a positively live grantee still admits
            slot_id = rec.get("slot_id")
            receipted = (
                isinstance(slot_id, str) and bool(slot_id) and isinstance(key[0], str) and bool(key[0])
                and (Path(grants_dir).parent / "slot-receipts" / key[0] / f"{slot_id}.json").is_file()
            )
            if not receipted or not _grantee_positively_live(key[0], grantee_live_fn, memo):
                continue
        if _grant_covered(rec, key, covered):
            continue
        if _grant_stale(rec, file.parent.name, issuer_live_fn, grantee_live_fn, run_terminal_fn, memo):
            continue
        out.append({
            "session_id": key[0], "run": key[1], "pid": None, "image": None,
            "grant_issuer_session_id": file.parent.name, "issued_at": issued,
            "slot_id": rec.get("slot_id"), "bytes": int(peak * 1024 * 1024),
        })
    return out


def _ledger_starts(path) -> tuple[dict, set]:
    """Last START per (session, run), closed by END; read only the bounded ledger tail."""
    import json

    try:
        with open(path, "rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            fh.seek(max(0, size - _ADMISSION_TAIL_BYTES))
            raw = fh.read()
    except OSError:
        raw = b""
    starts: dict = {}
    covered: set = set()
    for text in raw.splitlines():
        try:
            line = json.loads(text)
        except ValueError:
            continue
        if not isinstance(line, dict):
            continue
        key = (line.get("session_id"), line.get("run"))
        if line.get("phase") == "END":
            starts.pop(key, None)
            covered.add(key)
        elif line.get("phase") == "START":
            starts[key] = line
            covered.add(key)
    return starts, covered


def _verified_pool_line(line, alive_fn, create_time_fn, image_fn, now_fn) -> bool:
    """Selected pools need an explicit reliable birth stamp, not only a surviving PID."""
    import math

    stamp = _num(line.get("create_time"))
    pids = line.get("pids")
    return (stamp is not None and math.isfinite(stamp) and stamp > 0 and isinstance(pids, list)
            and len(pids) == 1 and _safe_holds(line, pids[0], alive_fn, create_time_fn, image_fn, now_fn))


_GRANT_LIVENESS_KEYS = ("issuer_live_fn", "grantee_live_fn", "run_terminal_fn")
_HOLDINGS_SEAM_KEYS = _GRANT_LIVENESS_KEYS + ("cgroup_rss_fn", "cgroup_pids_fn", "job_pids_fn")
_HOST_IMAGES = frozenset({"claude", "claude.exe", "codex", "codex.exe", "node", "node.exe"})
_MIN_RUN_LABEL = 8
_RUNNER_IMAGES = frozenset({"python", "pythonw", "python3", "py", "pwsh", "powershell", "bash", "sh", "cmd", "uv"})
_RESOLVE_BUDGET_S = 0.2


def cgroup_pids(cgroup: str) -> list[int]:
    """Pids listed in cgroup-v2 ``cgroup`` (a path under /sys/fs/cgroup); empty off Linux or when unreadable."""
    rel = str(cgroup).strip("/")
    if sys.platform != "linux" or not rel or ".." in rel.split("/"):
        return []
    try:
        return [int(p) for p in (Path("/sys/fs/cgroup") / rel / "cgroup.procs").read_text().split()]
    except (OSError, ValueError):
        return []


def cgroup_rss_mb(cgroup: str) -> float:
    """RSS in MB of every process listed in cgroup-v2 ``cgroup``; 0.0 off Linux or when unreadable."""
    psutil = _load_psutil()

    total = 0
    for pid in cgroup_pids(cgroup):
        try:
            total += psutil.Process(pid).memory_info().rss
        except psutil.Error:
            pass
    return total / (1024 * 1024)


def resolve_job_pids(keys) -> dict:
    """``{(session_id, run): [root pids]}`` of live job processes, from ONE ``psutil.process_iter`` pass for every key (no subprocess).

    A process belongs to a run when a whole argv token-bounded occurrence of the run label appears in its
    command line. Agent-host images (claude, codex, node), this process and its ancestors never match, and
    labels under ``_MIN_RUN_LABEL`` characters are too ambiguous to resolve. Only the topmost matching
    process of a chain is returned (its tree RSS already covers the rest). A pid matching two labels goes to the first.
    """
    import os
    import time

    psutil = _load_psutil()

    labels = {key: re.compile(r"(?<![\w-])" + re.escape(key[1]) + r"(?![\w-])")
              for key in keys if isinstance(key[1], str) and len(key[1]) >= _MIN_RUN_LABEL}
    if not labels:
        return {}
    skip, cur = set(), os.getpid()
    while cur and cur not in skip:
        skip.add(cur)
        cur = parent_pid(cur) or 0
    matched: dict = {}
    ppid: dict = {}
    candidates = []
    if sys.platform == "win32":  # one table read; psutil.process_iter opens every process
        table = [(row.pid, row.ppid, row.image) for row in proc_table()]
    else:
        table = [(p.info["pid"], p.info.get("ppid"), p.info.get("name"))
                 for p in psutil.process_iter(["pid", "ppid", "name"])]
    for pid, parent, image in table:
        ppid[pid] = parent
        name = str(image or "").lower()
        if pid not in skip and name not in _HOST_IMAGES:
            candidates.append((0 if name.split(".")[0] in _RUNNER_IMAGES else 1, pid))
    candidates.sort(key=lambda item: item[0])
    deadline = time.monotonic() + _RESOLVE_BUDGET_S
    for _, pid in candidates:
        if time.monotonic() > deadline:
            break  # the unread rest stays uncredited (fail-closed)
        line = proc_cmdline(pid)
        if not line or "box-memory-snapshot" in line:
            continue
        for key, rx in labels.items():
            if rx.search(line):
                matched[pid] = key
                break
    out: dict = {}
    for pid, key in matched.items():
        if ppid.get(pid) in matched:
            continue
        out.setdefault(key, []).append(pid)
    return out


def _holdings(
    path, rss_fn, alive_fn, create_time_fn, image_fn, now_fn, *, cgroup_rss_fn=None, cgroup_pids_fn=None,
    job_pids_fn=None, **grant_fns,
) -> list[dict]:
    """Live process/grant holdings; valid linked allocations share their active parent's pool.

    A START's holding pids and its optional ``cgroup`` (a delegated systemd cgroup the holder launched)
    are one reservation: the summed measured RSS of all of them, carried on the first holding pid's
    row; the other pids' rows carry 0 bytes. ``_pool_net_bytes`` on that first row is the declared
    peak net of the same RSS, for parent-pool credit only, and is not part of the reservation sum.
    A cgroup's pids come from ``cgroup_pids_fn`` (or are measured whole by ``cgroup_rss_fn``) and a
    pid or cgroup credited to one row is never credited to another.

    A START carrying the ``slot_id`` of a live slot grant of the same session is bound to that grant:
    its holding pids (and cgroup) are credited to the grant row (declared peak minus their RSS, floored
    at 0, each pid once; the row then counts toward admission like a ``job_pids`` row) and its own
    rows carry only the declared peak in excess of the grant's, so the grant's budget is not charged twice.

    A pid-less slot grant with no bound START is netted the same way by the RSS of its own job's
    process trees, resolved by ``job_pids_fn(keys)`` (one enumeration for every grant; default ``resolve_job_pids``) to
    ``{(session_id, run): [pid]}``; a lookup that raises or finds nothing credits nothing (the full
    declared peak stays reserved). ``grant_fns`` are the ``_grant_holdings`` liveness seams.
    """
    cgroup_pids_fn = cgroup_pids_fn or cgroup_pids
    job_pids_fn = job_pids_fn or resolve_job_pids
    claimed_pids: set = set()
    claimed_cgroups: set = set()
    starts, covered = _ledger_starts(path)
    # Pool links are allocation accounting within one registered budget. Without
    # a live birth-verified parent or with malformed/oversized allocations, keep
    # the old additive reservation instead (strict failure direction).
    pooled = set()
    by_pool = {}
    for key, line in starts.items():
        pool = (line.get("pool_session_id"), line.get("pool_run"))
        if all(isinstance(value, str) and value for value in pool):
            by_pool.setdefault(pool, []).append((key, line))
    for parent_key, parent in starts.items():
        if parent_key not in by_pool:
            continue
        if parent.get("pool_session_id") or parent.get("pool_run"):
            continue  # Nested/cyclic pool declarations remain additively reserved.
        if not _verified_pool_line(parent, alive_fn, create_time_fn, image_fn, now_fn):
            continue
        peak = _num(parent.get("declared_peak_mb"))
        if peak is None or not 0 < peak <= 1048576:
            continue
        children = [(key, line) for key, line in by_pool.get(parent_key, []) if key != parent_key
                    and _verified_pool_line(line, alive_fn, create_time_fn, image_fn, now_fn)]
        allocations = [_num(line.get("declared_peak_mb")) for _, line in children]
        if all(value is not None and 0 < value <= peak for value in allocations) and sum(allocations) <= peak:
            pooled.update(key for key, _ in children)
    grants = _grant_holdings(slot_grants_dir(path), covered, now_fn(), **grant_fns)
    out: list = []
    by_slot = {(row["session_id"], row["slot_id"]): row for row in grants
               if isinstance(row.get("slot_id"), str) and row["slot_id"]}
    for key, line in starts.items():
        if key in pooled:
            continue
        peak = line.get("declared_peak_mb")
        if isinstance(peak, bool) or not isinstance(peak, (int, float)) or peak <= 0:
            continue
        holding, used = [], 0.0
        for pid in line.get("pids") or []:
            if not _safe_holds(line, pid, alive_fn, create_time_fn, image_fn, now_fn):
                continue
            if pid in claimed_pids:
                holding.append(pid)  # already credited to an earlier row: held, never credited twice
                continue
            try:
                used += rss_fn(pid)
            except Exception:
                continue
            holding.append(pid)
        if not holding:
            continue
        claimed_pids.update(holding)
        cgroup = line.get("cgroup")
        if isinstance(cgroup, str) and cgroup and cgroup not in claimed_cgroups:
            claimed_cgroups.add(cgroup)
            try:
                if cgroup_rss_fn is not None:
                    used += cgroup_rss_fn(cgroup)
                else:
                    for member in cgroup_pids_fn(cgroup):
                        if member in claimed_pids:
                            continue
                        try:
                            used += rss_fn(member)
                        except Exception:
                            continue
                        claimed_pids.add(member)
            except Exception:
                pass
        slot_id = line.get("slot_id")
        bound = by_slot.get((line.get("session_id"), slot_id)) if isinstance(slot_id, str) and slot_id else None
        if bound is not None:
            bound.setdefault("_grant_mb", bound["bytes"] / (1024 * 1024))
            bound["_used_mb"] = bound.get("_used_mb", 0.0) + used
            bound.setdefault("job_pids", []).extend(holding)
        for index, pid in enumerate(holding):
            try:
                image = image_fn(pid) if image_fn else None
            except Exception:
                image = None
            if index != 0:
                held = 0.0
                pool_net = 0.0
            elif bound is None:
                held = max(0.0, used)
                pool_net = max(0.0, peak - used)
            else:
                held = max(0.0, peak - bound["_grant_mb"])
                pool_net = held
            out.append({
                "session_id": line.get("session_id"), "run": line.get("run"), "pid": pid,
                "image": image, "bytes": int(held * 1024 * 1024),
                "_pool_net_bytes": int(pool_net * 1024 * 1024), "ts": line.get("ts"),
            })
            if line.get("command_key") is not None:
                out[-1]["command_key"] = line["command_key"]
    for row in grants:
        if "_used_mb" in row:
            row["bytes"] = max(0, row["bytes"] - int(row.pop("_used_mb") * 1024 * 1024))
    unbound = [row for row in grants if not row.get("job_pids")]
    if unbound:
        try:
            found = job_pids_fn([(row["session_id"], row["run"]) for row in unbound]) or {}
        except Exception:
            found = {}
        for row in unbound:
            used, job = 0.0, []
            for pid in found.get((row["session_id"], row["run"]), []):
                if pid in claimed_pids:
                    continue
                try:
                    used += rss_fn(pid)
                except Exception:
                    continue
                claimed_pids.add(pid)
                job.append(pid)
            if job:
                row["bytes"] = max(0, row["bytes"] - int(used * 1024 * 1024))
                row["job_pids"] = job
    return grants + out


_HEADROOM_WINDOW_S = 600


def _counts_toward_admission(row: dict, now: float) -> bool:
    """A slot grant (no pid) with no START counts only within ``_SLOT_GRANT_NO_START_GRACE_S`` of its ``issued_at``; a grant whose job tree is already running (``job_pids``) keeps counting; a live process's headroom counts only while its row is within the window.

    A missing or non-numeric ``ts`` counts (fail-closed).
    """
    if row.get("pid") is None:
        issued = row.get("issued_at")
        if row.get("job_pids") or isinstance(issued, bool) or not isinstance(issued, (int, float)):
            return True
        return now - issued <= _SLOT_GRANT_NO_START_GRACE_S
    ts = row.get("ts")
    if isinstance(ts, bool) or not isinstance(ts, (int, float)):
        return True
    return now - ts <= _HEADROOM_WINDOW_S


def decision_reserved_bytes(
    path, rss_fn=tree_rss_mb, alive_fn=pid_alive, create_time_fn=pid_create_time,
    image_fn=pid_image, now_fn=None, **grant_fns,
) -> int:
    """Bytes admission subtracts from OS available memory: ``reserved_bytes`` restricted to rows ``_counts_toward_admission``.

    ``grant_fns`` are the ``_grant_holdings`` liveness seams.
    """
    import time

    now = now_fn() if now_fn else time.time()
    rows = _holdings(path, rss_fn, alive_fn, create_time_fn, image_fn, lambda: now, **grant_fns)
    return sum(r["bytes"] for r in rows if _counts_toward_admission(r, now))


def reserved_bytes(
    path, rss_fn=tree_rss_mb, alive_fn=pid_alive, create_time_fn=pid_create_time,
    image_fn=pid_image, now_fn=None, **grant_fns,
) -> int:
    """Sum over holding START pids with no matching END of their measured RSS, in bytes.

    A START's pids and its optional ``cgroup`` are one reservation (``_holdings``); the RSS of a
    delegated cgroup is never credited to a second row. Parent-pool credit still uses the declared
    peak net of that RSS (``_pool_net_bytes``), not this sum.

    Plus the full declared peak of each unexpired slot grant (``slot_grants_dir``) whose
    (grantee session, run) has no START or END row and that ``_grant_holdings`` does not find
    stale (issuer not the live box holder, grantee positively not live, run terminal).
    START and END match on (session_id, run). A START without ``declared_peak_mb``, a pid that
    does not hold (see ``_pid_holds``: dead, recycled, unstamped and stale or without ``ts``, or
    an image that is not the declared command), an unreadable file or an unreadable RSS
    contributes 0. Reads only the last 1 MiB of the file.

    This is the all-rows sum. Admission does not use it: it subtracts only reservations inside
    the headroom window (aged live-pid reservations are excluded; a slot grant with no START and no running job tree counts only within its no-START grace window).
    """
    import time

    rows = _holdings(path, rss_fn, alive_fn, create_time_fn, image_fn, now_fn or time.time, **grant_fns)
    return sum(r["bytes"] for r in rows)


CONTROL_PLANE_CORE_RESERVE = 1
_CORE_RESERVE_ENV = "COORDINATOR_ADMISSION_CORE_RESERVE"


def is_workflow_process(run) -> bool:
    return isinstance(run, str) and re.fullmatch(
        r"(?:headless-workflow-worker|[a-z]+-workflow-[0-9a-f]{16})(?::[0-9]+)?", run
    ) is not None


def _line_cores(line: dict) -> int:
    """Declared cores of a START row; a missing, non-integer or sub-1 value counts as 1."""
    if is_workflow_process(line.get("run")):
        return 0
    value = line.get("declared_cores")
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 1 else 1


def _agent_identity(key) -> str | None:
    """The ``<backend>-workflow-<16 hex>`` run of a workflow agent's supervisor or child row, else None."""
    run = key[1] if isinstance(key, tuple) and len(key) == 2 else None
    match = re.fullmatch(r"([a-z]+-workflow-[0-9a-f]{16})(?::\d+)?", run) if isinstance(run, str) else None
    return match.group(1) if match else None


def physical_cores() -> int:
    """Physical core count (psutil), falling back to the logical count, then 1."""
    try:
        import psutil

        cores = psutil.cpu_count(logical=False)
        if cores:
            return int(cores)
    except ImportError:
        pass
    import os

    return os.cpu_count() or 1


def default_cpu_budget() -> int:
    """Box CPU budget in cores: physical cores minus the control-plane reserve, at least 1.

    The reserve is ``CONTROL_PLANE_CORE_RESERVE`` unless ``COORDINATOR_ADMISSION_CORE_RESERVE``
    holds a non-negative integer.
    """
    import os

    raw = os.environ.get(_CORE_RESERVE_ENV, "")
    reserve = int(raw) if raw.isascii() and raw.isdigit() else CONTROL_PLANE_CORE_RESERVE
    return max(1, physical_cores() - reserve)


def reserved_cores(
    path, alive_fn=pid_alive, create_time_fn=pid_create_time, image_fn=pid_image, now_fn=None,
    *, exclude_key=None, exclude_pid=None, exclude_pids=(),
) -> int:
    """Sum of declared cores (absent = 1) over START rows with no END that still hold a pid.

    A row counts on the same terms as ``reserved_bytes`` (positive ``declared_peak_mb``, a holding
    pid); one row counts once however many pids it names. One workflow leg is one reservation, so
    two rows never charge it twice: a driver shadow row (``box-memory-snapshot`` / ``<run>:<pid>``)
    is dropped once the leg's own row (``<run>``) is live, and rows held by the same pid set count
    once at their widest. ``exclude_key`` is a (session_id, run) to leave out, for a caller
    re-checking its own row; ``exclude_pid`` leaves out every row held by that pid, for a stage
    admitting under its driver's reservation; ``exclude_pids`` does the same for each pid listed. Slot grants name no cores and count 0.

    A workflow agent holds two rows, the supervisor's ``<run>:<pid>`` and the child's ``<run>``
    (``_agent_identity``); together they count the larger of their declared cores once.
    """
    import time

    now_fn = now_fn or time.time
    starts, _ = _ledger_starts(path)
    skip = _agent_identity(exclude_key) if exclude_key else None
    live: dict = {}
    for key, line in starts.items():
        unit = _agent_identity(key) or key
        if key == exclude_key or (skip is not None and unit == skip):
            continue
        peak = line.get("declared_peak_mb")
        if isinstance(peak, bool) or not isinstance(peak, (int, float)) or peak <= 0:
            continue
        held = frozenset(pid for pid in line.get("pids") or [] if _safe_holds(line, pid, alive_fn, create_time_fn, image_fn, now_fn))
        if held and not (exclude_pid is not None and exclude_pid in held) and held.isdisjoint(exclude_pids):
            live[key] = (held, _line_cores(line), unit)
    runs = {run for _, run in live}
    by_unit: dict = {}
    for (session, run), (held, cores, unit) in live.items():
        base, sep, _tail = str(run).rpartition(":")
        if session == "box-memory-snapshot" and sep and base in runs and unit == (session, run):  # a workflow agent folds by unit instead
            continue
        prev = by_unit.get(unit)
        by_unit[unit] = (held | prev[0] if prev else held, max(prev[1] if prev else 0, cores))
    by_pids: dict = {}
    for held, cores in by_unit.values():
        by_pids[held] = max(by_pids.get(held, 0), cores)
    return sum(by_pids.values())


def top_holders(
    path, limit: int = 5, rss_fn=tree_rss_mb, alive_fn=pid_alive, create_time_fn=pid_create_time,
    image_fn=pid_image, now_fn=None, **grant_fns,
) -> list[dict]:
    """The ``limit`` largest holdings counted by ``reserved_bytes``, as dicts of session_id, run, pid, image, bytes."""
    import time

    rows = _holdings(path, rss_fn, alive_fn, create_time_fn, image_fn, now_fn or time.time, **grant_fns)
    top = sorted(rows, key=lambda r: r["bytes"], reverse=True)[:limit]
    return [{k: v for k, v in r.items() if k not in ("ts", "_pool_net_bytes")} for r in top]


def compact_admission(
    path, alive_fn=pid_alive, create_time_fn=pid_create_time, *, locked: bool = False,
    image_fn=pid_image, now_fn=None,
) -> int:
    """Rewrite the ledger under ``admission_lock`` without dead or recycled STARTs; returns rows removed.

    ``locked=True`` means the caller already holds ``admission_lock`` (the lock is not reentrant).

    Drops each START whose pids no longer hold, each START/END pair already closed, and the ENDs of
    dropped STARTs. A kept legacy START with one pid and no ``create_time`` gets that pid's live
    create_time stamped. Unparseable lines and other rows are kept verbatim. A failed read or
    replace leaves the file untouched.
    """
    import json
    import os
    import time

    now_fn = now_fn or time.time
    path = Path(path)
    with contextlib.nullcontext() if locked else admission_lock(path):
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return 0
        parsed = []
        final: dict = {}
        for index, text in enumerate(lines):
            try:
                row = json.loads(text)
            except ValueError:
                row = None
            parsed.append(row)
            if isinstance(row, dict) and row.get("phase") in ("START", "END"):
                final[(row.get("session_id"), row.get("run"))] = (row["phase"], index)
        drop: set = set()
        stamped = False
        for index, row in enumerate(parsed):
            if not isinstance(row, dict) or row.get("phase") not in ("START", "END"):
                continue
            phase, last = final[(row.get("session_id"), row.get("run"))]
            if phase == "END" or index != last:
                drop.add(index)
                continue
            pids = row.get("pids") or []
            if not any(_safe_holds(row, pid, alive_fn, create_time_fn, image_fn, now_fn) for pid in pids):
                drop.add(index)
            elif len(pids) == 1 and _num(row.get("create_time")) is None:
                stamp = create_time_fn(pids[0])
                if stamp is not None:
                    row["create_time"] = stamp
                    lines[index] = json.dumps(row)
                    stamped = True
        if not drop and not stamped:
            return 0
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        try:
            tmp.write_text("".join(f"{t}\n" for i, t in enumerate(lines) if i not in drop), encoding="utf-8")
            os.replace(tmp, path)
        except OSError:
            return 0
    return len(drop)


def peaks_file(admission_path) -> Path:
    """Recorded-peak store, a sibling of the admission channel."""
    return Path(admission_path).with_name("command-peaks.json")


def read_recorded_peak(admission_path, key: str) -> float | None:
    """Largest peak in GiB recorded for ``key``, or None."""
    import json

    try:
        value = json.loads(Path(peaks_file(admission_path)).read_text(encoding="utf-8")).get(key)
    except (OSError, ValueError, AttributeError):
        return None
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0 else None


def record_peak(admission_path, key: str, peak_gib: float) -> float:
    """Keep the larger of the stored and given peak for ``key``; returns the stored value."""
    import json
    import os

    path = peaks_file(admission_path)
    with admission_lock(admission_path):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            data = data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            data = {}
        stored = max(peak_gib, float(data.get(key) or 0))
        data[key] = stored
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(tmp, path)
    return stored


def register_command(
    admission_path, key: str, pid: int, peak_gib: float, create_time_fn=pid_create_time,
    *, reservation_session_id=None, reservation_run=None, pool_session_id=None, pool_run=None,
    cores: int = 1, create_time: float | None = None,
) -> None:
    """Append a START line stamped with ``ts`` and the pid's ``create_time`` (omitted when unreadable).

    A given ``create_time`` is stamped as is instead of reading ``create_time_fn(pid)``.

    The headroom is reserved until END, pid death, or the pid's create_time changing. ``cores`` is
    the declared core count the CPU axis sums (``reserved_cores``).
    """
    import time

    line = {
        "phase": "START", "session_id": "box-memory-snapshot", "run": f"{key}:{pid}",
        "pids": [pid], "declared_peak_mb": peak_gib * 1024, "declared_cores": 0 if is_workflow_process(key) else max(1, int(cores)),
        "ts": time.time(),
    }
    created = create_time if create_time is not None else create_time_fn(pid)
    if created is not None:
        line["create_time"] = created
    if reservation_session_id is not None and reservation_run is not None:
        line.update(session_id=reservation_session_id, run=reservation_run, command_key=key)
    if pool_session_id is not None and pool_run is not None:
        line.update(pool_session_id=pool_session_id, pool_run=pool_run)
    _append_admission(admission_path, line)


def _proc_peak_mb(proc, platform: str) -> float | None:
    """One process's peak resident MiB: ``peak_wset`` on Windows, ``VmHWM`` on Linux, rss elsewhere."""
    try:
        if platform == "win32":
            info = proc.memory_info()
            return (getattr(info, "peak_wset", None) or info.rss) / (1024 * 1024)
        if platform.startswith("linux"):
            with open(f"/proc/{proc.pid}/status", encoding="ascii", errors="replace") as fh:
                for line in fh:
                    if line.startswith("VmHWM:"):
                        return int(line.split()[1]) / 1024
        return proc.memory_info().rss / (1024 * 1024)
    except Exception:
        return None


def tree_peak_mb(pid: int, platform: str | None = None) -> float | None:
    """Peak RAM in MiB summed over ``pid`` and its live descendants; None when ``pid`` is unreadable."""
    try:
        psutil = _load_psutil()

        root = psutil.Process(pid)
        procs = [root, *root.children(recursive=True)]
    except Exception:
        return None
    plat = sys.platform if platform is None else platform
    peaks = [p for p in (_proc_peak_mb(proc, plat) for proc in procs) if p is not None]
    return sum(peaks) if peaks else None


def _stamped_run_peaks(run: str, home) -> tuple[float | None, float | None]:
    """(peak_ram_mb, peak_vram_mib) the local capacity stamp holds for ``run``; None per axis when absent."""
    record = _engine_module("coordinator_core.group_em.capacity_record").read({"root": home})
    if record.get("stale"):
        return None, None
    for job in record.get("jobs") or []:
        if isinstance(job, dict) and job.get("run") == run:
            return job.get("peak_ram_mb"), job.get("peak_vram_mib")
    return None, None


def record_measured_peak(job_type: str, pid: int, run: str, home=None) -> bool:
    """Fold the run's measured peaks into ``job-peaks.json[job_type]``; False when nothing was measured or recorded.

    RAM is the highest the watch ticks stamped for the run, folded with the live process tree's peak
    when ``pid`` is still readable (release usually follows exit, so the stamp is the common source;
    the only one on Darwin, where the releaser holds no peak counter). VRAM is the
    per-process figure the capacity stamp assigned to the run. Never raises.
    """
    try:
        if home is None:
            home = _engine_module("coordinator_core._settings_home").settings_home()
        ram = tree_peak_mb(pid)
        stamped_ram, stamped_vram = _stamped_run_peaks(run, home)
        ram_parts = [v for v in (ram, stamped_ram) if isinstance(v, (int, float)) and not isinstance(v, bool)]
        measured = {}
        if ram_parts:
            measured["ram_mb"] = max(ram_parts)
        if isinstance(stamped_vram, (int, float)) and not isinstance(stamped_vram, bool):
            measured["vram_mib"] = stamped_vram
        if not measured:
            return False
        return bool(_engine_module("coordinator_core.group_em.job_peaks").record(job_type, measured, home))
    except Exception:
        return False


def release_command(
    admission_path, key: str, pid: int, *, reservation_session_id=None, reservation_run=None,
    job_type=None, peaks_home=None,
) -> None:
    """Append the END line that frees a registered command's reservation (under ``admission_lock``, so a concurrent compaction cannot drop it).

    Before the END line, the run's measured peaks go to ``job_peaks`` under ``job_type`` (default
    ``key``); ``peaks_home`` overrides the settings home. The declared peak stays only the
    reservation. A failed peak record never fails the release.
    """
    run = reservation_run if reservation_run is not None else f"{key}:{pid}"
    record_measured_peak(job_type or key, pid, run, peaks_home)
    with admission_lock(admission_path):
        _append_admission(admission_path, {
            "phase": "END", "session_id": reservation_session_id if reservation_session_id is not None else "box-memory-snapshot",
            "run": reservation_run if reservation_run is not None else f"{key}:{pid}", "pids": [],
        })


def _append_admission(admission_path, line: dict) -> None:
    import json

    path = Path(admission_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(line) + "\n")


@dataclass(frozen=True)
class AdmitVerdict:
    """Admission decision with the memory clauses and the CPU axis exposed.

    ``admit`` is false when a memory clause fails. ``cpu_ok`` is advisory and never refuses;
    it is true for a pure memory check.
    """

    admit: bool
    need_avail: float
    avail_ok: bool
    commit_ok: bool
    cpu_ok: bool = True
    declared_cores: int = 1
    reserved_cores: int = 0
    cpu_budget: int | None = None
    measured_avail_bytes: int | None = None
    reserved_bytes: int | None = None
    commit_headroom_bytes: int | None = None
    readback: dict | None = None

    @property
    def readback_text(self) -> str:
        """Empty without a ``readback``; otherwise its one ``readback:`` clause."""
        if not self.readback:
            return ""
        caller = self.readback["caller"]
        held = ", ".join(
            f"{c['source']} {c['class']} {c['gib']}GiB" for c in self.readback["contributors"]) or "none"
        return (
            f"readback: caller pid={caller['pid']} run={caller['run']} key={caller['command_key']}"
            f" ancestry={caller['ancestry']}; contributors: {held}; charged {self.readback['charged_gib']}GiB"
        )

    @property
    def hold_reason(self) -> str:
        """Empty when admitted; otherwise one clause per failed memory axis."""
        if self.admit:
            return ""
        parts = []
        if not self.avail_ok:
            parts.append("memory: available below need")
        if not self.commit_ok:
            parts.append("commit: over limit")
        return "HOLD " + "; ".join(parts)

    @property
    def cpu_advisory_text(self) -> str:
        """Empty when the summed cores fit the budget; otherwise the ``cpu advisory:`` line to report."""
        if self.cpu_ok:
            return ""
        return (
            f"cpu advisory: declared {self.declared_cores} + reserved {self.reserved_cores} cores"
            f" > budget {self.cpu_budget}"
        )


def _with_cpu_axis(verdict: AdmitVerdict, declared: int, reserved: int, budget: int | None) -> AdmitVerdict:
    """Record the CPU axis on a memory verdict without changing ``admit``.

    Answers "do these legs' summed cores fit the box?". A leg alone on the box (nothing else
    reserved) always fits.
    """
    import dataclasses

    declared = max(1, int(declared))
    budget = default_cpu_budget() if budget is None else budget
    cpu_ok = reserved == 0 or declared + reserved <= budget
    return dataclasses.replace(
        verdict, cpu_ok=cpu_ok,
        declared_cores=declared, reserved_cores=reserved, cpu_budget=budget,
    )


_MAX_ANCESTOR_HOPS = 16


def ancestor_pids(pid: int, parent_fn=parent_pid, create_time_fn=pid_create_time) -> list[int]:
    """Live ancestors of ``pid``, nearest first, at most ``_MAX_ANCESTOR_HOPS`` hops.

    Each parent must be readable and born no later than its child (a later birth is a reused pid);
    the climb stops at the first hop that fails. Never raises: a failure yields what was verified.
    """
    out: list[int] = []
    try:
        current, born = pid, create_time_fn(pid)
        for _ in range(_MAX_ANCESTOR_HOPS):
            parent = parent_fn(current)
            if born is None or parent is None or parent <= 0 or parent == current or parent in out:
                break
            parent_born = create_time_fn(parent)
            if parent_born is None or parent_born > born + _CREATE_TIME_TOLERANCE_S:
                break
            out.append(parent)
            current, born = parent, parent_born
    except Exception:
        pass
    return out


def _row_matches_key(row: dict, key: str) -> bool:
    """Whether a holding row belongs to ``key``: run ``key`` or ``<key>:<pid>``, or command_key ``key``."""
    return row.get("run") in (key, f"{key}:{row['pid']}") or row.get("command_key") == key


def ancestor_credit(
    admission_path, key: str, pid: int, peak_bytes: int, *, parent_fn=parent_pid, **reserved_kwargs,
) -> tuple[int, dict]:
    """Bytes held by an ancestor of ``pid`` for the same ``key`` that a ``peak_bytes`` request is not charged again.

    The credit is ``min(held, peak_bytes)``, so parent R plus child C counts ``max(R, C)`` once. A row
    matches when its run is ``key`` or ``<key>:<pid>`` or its command_key is ``key``, its pid is a
    verified ancestor, and it still counts toward admission. Caller holds the admission lock. Any failure
    credits 0 (the reservation then counts as foreign).
    Returns ``(credit, {"ancestors": [...], "credited_pids": [...]})``.
    """
    import time

    try:
        create_time_fn = reserved_kwargs.get("create_time_fn", pid_create_time)
        ancestors = ancestor_pids(pid, parent_fn, create_time_fn)
        if not ancestors:
            return 0, {"ancestors": [], "credited_pids": []}
        now_fn = reserved_kwargs.get("now_fn") or time.time
        rows = _holdings(
            admission_path, reserved_kwargs.get("rss_fn", tree_rss_mb),
            reserved_kwargs.get("alive_fn", pid_alive), create_time_fn,
            reserved_kwargs.get("image_fn", pid_image), now_fn)
        now = now_fn()
        held = [
            r for r in rows
            if r["pid"] in ancestors and _counts_toward_admission(r, now) and _row_matches_key(r, key)
        ]
        credit = max(0, min(sum(r["bytes"] for r in held), int(peak_bytes)))
        return credit, {"ancestors": ancestors, "credited_pids": sorted({r["pid"] for r in held})}
    except Exception:
        return 0, {"ancestors": [], "credited_pids": []}


def build_readback(
    rows: list, now: float, *, pid: int, run: str, command_key: str, ancestors: list, credited_pids: list,
    own_rows: list, need_bytes: int, status: MemoryStatus, credited_bytes: int,
) -> dict:
    """The typed refusal readback over ``_holdings`` ``rows``; additive data, never changes a verdict.

    ``status`` is the reading already net of reservations. Returns ``caller`` {pid, run, command_key,
    ancestry}, ``contributors`` [{source, class, gib}] (every row holding bytes that
    ``_counts_toward_admission``; class ``own``, ``credited-ancestor`` or ``foreign``), ``charged_gib``
    (their sum less ``credited_bytes``), ``need_gib`` and ``free_gib``.
    """
    contributors, total = [], 0
    for r in rows:
        if r["bytes"] <= 0 or not _counts_toward_admission(r, now):
            continue
        if r in own_rows:
            kind = "own"
        elif r["pid"] in credited_pids and _row_matches_key(r, command_key):
            kind = "credited-ancestor"
        else:
            kind = "foreign"
        total += r["bytes"]
        holder = "grant" if r["pid"] is None else f"pid={r['pid']}"
        contributors.append({
            "source": f"{r.get('session_id')} {r.get('run')} {holder}", "class": kind,
            "gib": round(r["bytes"] / GIB, 2),
        })
    return {
        "caller": {"pid": pid, "run": run, "command_key": command_key, "ancestry": list(ancestors)},
        "contributors": contributors,
        "charged_gib": round(max(0, total - credited_bytes) / GIB, 2),
        "need_gib": round(need_bytes / GIB, 2),
        "free_gib": round(status.avail_phys / GIB, 2),
    }


@contextlib.contextmanager
def admission_lock(admission_path):
    """Exclusive cross-process lock on ``<admission>.lock`` (blocking, no deadline: a hung holder stalls every admit) for one check-and-reserve section."""
    path = Path(admission_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_name(path.name + ".lock"), "a+b") as fh:
        if sys.platform == "win32":
            import msvcrt

            fh.seek(0)
            while True:
                try:
                    msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
                    break
                except OSError:
                    continue
            try:
                yield
            finally:
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def admit_and_register(
    admission_path,
    key: str,
    pid: int,
    peak_gib: float,
    status: MemoryStatus,
    *,
    cushion_pct: float = 25.0,
    commit_limit: int | None = None,
    cores: int = 1,
    cpu_budget: int | None = None,
    credit_own: bool = False,
    owner_create_time: float | None = None,
    **reserved_kwargs,
) -> tuple[AdmitVerdict, int]:
    """Read reservations, decide and write the START line under one lock; returns (verdict, reserved bytes).

    ``owner_create_time`` is stamped on the START line as the owner's birth instead of reading it from ``pid``.

    Two concurrent callers serialize, so the second sees the first's reservation. ``cores`` is the
    leg's declared cores (undeclared = 1) and ``cpu_budget`` the box budget (None = ``default_cpu_budget()``);
    the verdict holds when declared plus already-reserved cores exceed it.

    ``credit_own`` makes ``pid`` the owner of a default-mode reservation: its own live rows under the same
    ``key`` are not subtracted from the headroom it asks for, and on ADMIT they are ended so the new START replaces them.
    """
    import time

    liveness = {k: v for k, v in reserved_kwargs.items() if k in ("alive_fn", "create_time_fn", "image_fn", "now_fn")}
    with admission_lock(admission_path):
        compact_admission(admission_path, locked=True, **liveness)
        own_rows: list = []
        if credit_own:
            rows = _holdings(admission_path, reserved_kwargs.get("rss_fn", tree_rss_mb),
                reserved_kwargs.get("alive_fn", pid_alive), reserved_kwargs.get("create_time_fn", pid_create_time),
                reserved_kwargs.get("image_fn", pid_image), reserved_kwargs.get("now_fn") or time.time,
                **{k: v for k, v in reserved_kwargs.items() if k in _HOLDINGS_SEAM_KEYS})
            own_run = f"{key}:{pid}"
            own_rows = [r for r in rows if r["pid"] == pid and r.get("run") == own_run]
            now = (reserved_kwargs.get("now_fn") or time.time)()
            reserved = sum(r["bytes"] for r in rows if r not in own_rows and _counts_toward_admission(r, now))
        else:
            reserved = decision_reserved_bytes(admission_path, **reserved_kwargs)
        verdict = admit_net_of_reserved(
            int(peak_gib * GIB), status, reserved, cushion_pct=cushion_pct, commit_limit=commit_limit)
        if not is_workflow_process(key):
            verdict = _with_cpu_axis(verdict, cores, reserved_cores(admission_path, exclude_pid=pid, **liveness), cpu_budget)
        if verdict.admit:
            for row in own_rows:
                _append_admission(admission_path, {
                    "phase": "END", "session_id": row["session_id"], "run": row["run"], "pids": [],
                })
            register_command(admission_path, key, pid, peak_gib, cores=cores, create_time=owner_create_time,
                             **{k: v for k, v in liveness.items() if k == "create_time_fn"})
    return verdict, reserved


def _parent_pool_credit(admission_path, rows, selection, peak_mb, pid, reserved_kwargs) -> tuple[int, dict]:
    """Check active linked allocations independently of RSS reads, under admission_lock."""
    import math
    import time

    starts, _ = _ledger_starts(admission_path)
    parent_key = (selection.get("pool_session_id"), selection.get("pool_run"))
    own_key = (selection.get("session_id"), selection.get("run"))
    if not all(isinstance(value, str) and value for value in (*parent_key, *own_key)) or parent_key == own_key:
        raise ValueError("invalid parent pool identity")
    alive = reserved_kwargs.get("alive_fn", pid_alive)
    birth = reserved_kwargs.get("create_time_fn", pid_create_time)
    image = reserved_kwargs.get("image_fn", pid_image)
    now = reserved_kwargs.get("now_fn", time.time)
    parent = starts.get(parent_key)
    if not isinstance(parent, dict) or not _verified_pool_line(parent, alive, birth, image, now):
        raise ValueError("parent pool has no active START with reliable PID birth evidence")
    if parent.get("pool_session_id") or parent.get("pool_run"):
        raise ValueError("nested parent pools are not supported")
    capacity = _num(parent.get("declared_peak_mb"))
    if capacity is None or not math.isfinite(capacity) or not 0 < capacity <= 1048576:
        raise ValueError("parent pool registered peak is invalid")
    validator = selection.get("validate_parent_peak")
    if not callable(validator):
        raise ValueError("parent pool grant validator is missing")
    validator(capacity)
    allocated = 0
    for key, line in starts.items():
        linked = (line.get("pool_session_id"), line.get("pool_run")) == parent_key
        if key == own_key and not linked:
            raise ValueError("child run is already registered outside this selected parent pool")
        if not linked:
            continue
        pids = line.get("pids") or []
        if not any(alive(value) for value in pids):
            continue
        if not _verified_pool_line(line, alive, birth, image, now):
            raise ValueError("active child pool allocation has unreadable or mismatched PID birth evidence")
        size = _num(line.get("declared_peak_mb"))
        if size is None or not math.isfinite(size) or size <= 0:
            raise ValueError("active child pool allocation has an invalid peak")
        if key == own_key:
            if peak_mb < size:
                raise ValueError("existing child allocation cannot shrink without explicit release")
            if pid is not None and line["pids"] != [pid]:
                raise ValueError("child run is already allocated to a different active PID")
            continue  # Rechecking one run replaces its allocation; it never adds it twice.
        allocated += size
    if peak_mb > capacity or allocated + peak_mb > capacity:
        raise ValueError("requested child allocations exceed the parent's registered pool peak")
    parent_rows = [row for row in rows if (row["session_id"], row["run"]) == parent_key and row["pid"] is not None]
    if len(parent_rows) != 1:
        raise ValueError("parent pool reservation/RSS evidence is missing or ambiguous")
    counted = _counts_toward_admission(parent_rows[0], now())
    # invariant: parent-pool credit stays declared peak net of measured RSS, not the RSS reservation
    net = parent_rows[0]["_pool_net_bytes"]
    return min(net, int(peak_mb * 1024**2)) if counted else 0, {
        "pool_session_id": parent_key[0], "pool_run": parent_key[1],
        "pool_peak_mb": capacity, "allocated_peak_mb": allocated + peak_mb,
        "remaining_peak_mb": capacity - allocated - peak_mb,
    }


def grant_fit(
    admission_path, peak_mb: float, status: MemoryStatus, *, session_id: str, run: str,
    issuer_session_id: str | None = None, credit_cap_mb: float | None = None, cushion_pct: float = 25.0,
    commit_limit: int | None = None, rows: list | None = None, report: dict | None = None, **reserved_kwargs,
) -> AdmitVerdict:
    """Memory verdict for ``(session_id, run)`` asking ``peak_mb`` as its own slot grant: the one arithmetic slot-grant issuance and the kernel own-grant admit share.

    Reserved is every counted holding row (``_holdings``, ``_counts_toward_admission``) minus the credit:
    the (session_id, run) grant rows (of ``issuer_session_id`` when given) or, when no issuer is given, that
    lineage's own counted live START rows (a later phase of the same run is not charged against its earlier
    phase's hold); the larger of the two, never their sum, capped at ``credit_cap_mb`` (default ``peak_mb``). ``rows`` reuses holdings the caller already read. ``report``, when a dict,
    receives ``reserved`` and ``credited_bytes``. Memory axes only; the caller layers the CPU axis.
    """
    import time

    now_fn = reserved_kwargs.get("now_fn") or time.time
    if rows is None:
        rows = _holdings(admission_path, reserved_kwargs.get("rss_fn", tree_rss_mb),
            reserved_kwargs.get("alive_fn", pid_alive), reserved_kwargs.get("create_time_fn", pid_create_time),
            reserved_kwargs.get("image_fn", pid_image), now_fn,
            **{k: v for k, v in reserved_kwargs.items() if k in _HOLDINGS_SEAM_KEYS})
    now = now_fn()
    lineage = [row for row in rows if row["session_id"] == session_id and row["run"] == run]
    grant_bytes = sum(row["bytes"] for row in lineage if row["pid"] is None
                      and (issuer_session_id is None or row.get("grant_issuer_session_id") == issuer_session_id))
    start_bytes = 0 if issuer_session_id is not None else sum(
        row["bytes"] for row in lineage if row["pid"] is not None and _counts_toward_admission(row, now))
    cap = peak_mb if credit_cap_mb is None else credit_cap_mb
    credit = min(max(grant_bytes, start_bytes), int(cap * 1024**2))
    reserved = max(0, sum(row["bytes"] for row in rows if _counts_toward_admission(row, now)) - credit)
    if report is not None:
        report.update(reserved=reserved, credited_bytes=credit)
    return admit_net_of_reserved(int(peak_mb * 1024**2), status, reserved, cushion_pct=cushion_pct,
                                 commit_limit=commit_limit)


def admit_selected_reservation(
    admission_path, peak_gib: float, status: MemoryStatus, selector,
    *, key: str | None = None, pid: int | None = None, cushion_pct: float = 25.0,
    commit_limit: int | None = None, cores: int = 1, cpu_budget: int | None = None, **reserved_kwargs,
) -> tuple[AdmitVerdict, int, dict]:
    """Credit one validated caller grant or parent pool during atomic check-and-register.

    ``selector`` is an engine callback, not wire data: it verifies the actual
    caller's grant or native parent lineage in the real settings store while
    this lock is held. Only the explicit selection receives credit; linked child
    peaks remain bounded by the parent's active registered budget. Default
    admission never calls this opt-in path.
    """
    import time

    if (key is None) != (pid is None):
        raise ValueError("selected reservation registration requires both key and pid")
    with admission_lock(admission_path):
        selection = selector()
        if not isinstance(selection, dict) or selection.get("kind") not in ("own-grant", "parent-pool"):
            raise ValueError("invalid reservation selector")
        sid, run = selection.get("session_id"), selection.get("run")
        rows = _holdings(admission_path, reserved_kwargs.get("rss_fn", tree_rss_mb),
            reserved_kwargs.get("alive_fn", pid_alive), reserved_kwargs.get("create_time_fn", pid_create_time),
            reserved_kwargs.get("image_fn", pid_image), reserved_kwargs.get("now_fn", time.time),
            **{k: v for k, v in reserved_kwargs.items() if k in _HOLDINGS_SEAM_KEYS})
        extra = {}
        now = (reserved_kwargs.get("now_fn") or time.time)()
        if selection["kind"] == "own-grant":
            grant = selection.get("grant")
            if not isinstance(grant, dict):
                raise ValueError("validated reservation grant is missing")
            if not sid or not run or grant.get("grantee_session_id") != sid or grant.get("run") != run:
                raise ValueError("reservation selector does not match its grant")
            fit: dict = {}
            verdict = grant_fit(
                admission_path, peak_gib * 1024, status, session_id=sid, run=run,
                issuer_session_id=grant.get("issuer_session_id"), credit_cap_mb=grant["declared_peak_mb"],
                cushion_pct=cushion_pct, commit_limit=commit_limit, rows=rows, report=fit, **reserved_kwargs,
            )
            credit, reserved = fit["credited_bytes"], fit["reserved"]
        else:
            credit, extra = _parent_pool_credit(admission_path, rows, selection, peak_gib * 1024, pid, reserved_kwargs)
            reserved = max(0, sum(row["bytes"] for row in rows if _counts_toward_admission(row, now)) - credit)
            verdict = admit_net_of_reserved(int(peak_gib * GIB), status, reserved, cushion_pct=cushion_pct,
                                            commit_limit=commit_limit)
        cpu_live = {k: v for k, v in reserved_kwargs.items() if k in ("alive_fn", "create_time_fn", "image_fn", "now_fn")}
        if not is_workflow_process(key or run):
            verdict = _with_cpu_axis(verdict, cores, reserved_cores(admission_path, exclude_key=(sid, run), **cpu_live), cpu_budget)
        if verdict.admit and pid is not None:
            birth = reserved_kwargs.get("create_time_fn", pid_create_time)(pid)
            import math
            if not isinstance(birth, (float, int)) or isinstance(birth, bool) or not math.isfinite(birth) or birth <= 0:
                raise ValueError("selected reservation requires reliable PID birth evidence")
            register_command(admission_path, key, pid, peak_gib,
                create_time_fn=lambda value: birth, reservation_session_id=sid, reservation_run=run, cores=cores,
                **{k: extra[k] for k in ("pool_session_id", "pool_run") if k in extra})
    return verdict, reserved, {"kind": selection["kind"], "session_id": sid, "run": run, "credited_bytes": credit, **extra}


def admit_net_of_reserved(
    peak: int, status: MemoryStatus, reserved: int, *, cushion_pct: float = 25.0, commit_limit: int | None = None,
) -> AdmitVerdict:
    """``admit`` against ``status`` less ``reserved`` bytes, the verdict carrying measured available, reserved and commit headroom as three separate fields.

    ``measured_avail_bytes`` is the host's own reading before any reservation, ``reserved_bytes`` the
    live reservation (measured RSS for a holding START; a slot grant stays its declared peak net of bound RSS), ``commit_headroom_bytes`` the commit
    limit less measured commit use; only ``commit_ok`` is judged against commit.
    """
    import dataclasses

    adjusted = dataclasses.replace(
        status, avail_phys=max(0, status.avail_phys - reserved), commit_used=status.commit_used + reserved,
    )
    limit = status.commit_limit if commit_limit is None else commit_limit
    return dataclasses.replace(
        admit(peak, adjusted, cushion_pct=cushion_pct, commit_limit=commit_limit),
        measured_avail_bytes=status.avail_phys, reserved_bytes=reserved,
        commit_headroom_bytes=limit - status.commit_used,
    )


def admit(
    peak: int,
    status: MemoryStatus,
    cushion_pct: float = 25.0,
    cushion_cap: int = 8 * GIB,
    commit_limit: int | None = None,
) -> AdmitVerdict:
    """Pure admission check; need is peak + min(cushion_pct of peak, cushion_cap) against ``status.avail_phys``."""
    need_avail = peak + min(peak * cushion_pct / 100, cushion_cap)
    avail_ok = need_avail <= status.avail_phys
    commit_ok = status.commit_used + peak <= (status.commit_limit if commit_limit is None else commit_limit)
    return AdmitVerdict(
        admit=avail_ok and commit_ok,
        need_avail=need_avail,
        avail_ok=avail_ok,
        commit_ok=commit_ok,
    )
