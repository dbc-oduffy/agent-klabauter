"""Process-tree-containing subprocess runner, self-falsifying by construction.

Spec backlink: `state/audits/2026-08-07-windows-shakedown-cruise-measurements.md`
sect M1 (Process-tree containment: the bound does not bind). Measured directly on
this box: a parent -> child -> grandchild tree under a 3s
`subprocess.run(timeout=)` bound left **2 of 3 processes alive** — Windows
`timeout=` kills only the direct child, descendants are orphaned and keep
running, and the caller's `TimeoutExpired` handler reports the operation
stopped while it did not. `taskkill /PID <pid> /T /F` and a Win32 Job Object
with `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE` both measured 0 survivors. This
module exists because `coordinator_core` had zero occurrences of
`taskkill`/`CreateJobObject`/`AssignProcessToJobObject`/any `JOB_OBJECT_*`
constant at the time of that measurement — nothing in the engine contained a
tree. `run_contained` is a new, standalone isolated-test-area primitive; it
does not replace or modify `coordinator_core/testing/run.py`.

negative-spec:
    Do NOT replace the Job Object (Windows) / process-group kill (POSIX) path
    below with a bare `subprocess.run(timeout=)`. That form was measured on
    this box to orphan 2 of 3 processes in a parent -> child -> grandchild
    tree — the direct child dies, descendants are silently left running, and
    the caller believes the operation stopped. The entire purpose of this
    module is that it does not do that. If you find yourself "simplifying"
    `run_contained` back to a bare `subprocess.run(timeout=...)`, stop: that
    is the exact regression this file was written to prevent.
"""

from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import tempfile
import textwrap
import time
import uuid
from dataclasses import dataclass
from typing import Callable

from coordinator_core.temp_layout import managed_tempdir

IS_WINDOWS = sys.platform == "win32"

TIMEOUT_RC = 124

GENERATES: list = []

RECEIPT_DRAIN_POLL_S = 0.05
RECEIPT_DRAIN_TIMEOUT_S = 2.0


@dataclass(frozen=True)
class ContainedRunReceipt:
    """Teardown evidence from the Job (Windows) or process group (POSIX) `run_contained_with_receipt` owns.

    `active_processes` None means unknown (query failed or skipped) and is never coerced to 0.
    POSIX cannot count a group's members without external enumeration, so a non-empty group at the
    drain timeout reads 1 (at least one member).
    """

    platform: str
    enrolled_pids: tuple[int, ...]
    total_processes: int | None
    active_processes: int | None
    query_ok: bool
    queried_before_release: bool

    def clean(self) -> bool:
        return self.query_ok and self.queried_before_release and self.active_processes == 0

if IS_WINDOWS:
    import ctypes.wintypes as wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    JobObjectExtendedLimitInformation = 9
    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
    CREATE_NO_WINDOW = 0x08000000
    CREATE_SUSPENDED = 0x00000004
    TH32CS_SNAPTHREAD = 0x00000004
    THREAD_SUSPEND_RESUME = 0x0002

    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_ulonglong),
            ("WriteOperationCount", ctypes.c_ulonglong),
            ("OtherOperationCount", ctypes.c_ulonglong),
            ("ReadTransferCount", ctypes.c_ulonglong),
            ("WriteTransferCount", ctypes.c_ulonglong),
            ("OtherTransferCount", ctypes.c_ulonglong),
        ]

    class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", _IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    class _THREADENTRY32(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ThreadID", wintypes.DWORD),
            ("th32OwnerProcessID", wintypes.DWORD),
            ("tpBasePri", ctypes.c_long),
            ("tpDeltaPri", ctypes.c_long),
            ("dwFlags", wintypes.DWORD),
        ]

    _kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    _kernel32.CreateJobObjectW.restype = wintypes.HANDLE

    _kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.LPVOID,
        wintypes.DWORD,
    ]
    _kernel32.SetInformationJobObject.restype = wintypes.BOOL

    _kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _kernel32.AssignProcessToJobObject.restype = wintypes.BOOL

    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL

    JobObjectBasicAccountingInformation = 1
    JobObjectBasicProcessIdList = 3
    _PID_LIST_CAPACITY = 64

    class _JOBOBJECT_BASIC_ACCOUNTING_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("TotalUserTime", ctypes.c_int64),
            ("TotalKernelTime", ctypes.c_int64),
            ("ThisPeriodTotalUserTime", ctypes.c_int64),
            ("ThisPeriodTotalKernelTime", ctypes.c_int64),
            ("TotalPageFaultCount", wintypes.DWORD),
            ("TotalProcesses", wintypes.DWORD),
            ("ActiveProcesses", wintypes.DWORD),
            ("TotalTerminatedProcesses", wintypes.DWORD),
        ]

    class _JOBOBJECT_BASIC_PROCESS_ID_LIST(ctypes.Structure):
        _fields_ = [
            ("NumberOfAssignedProcesses", wintypes.DWORD),
            ("NumberOfProcessIdsInList", wintypes.DWORD),
            ("ProcessIdList", ctypes.c_size_t * _PID_LIST_CAPACITY),
        ]

    _kernel32.QueryInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    _kernel32.QueryInformationJobObject.restype = wintypes.BOOL

    _kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _kernel32.TerminateJobObject.restype = wintypes.BOOL

    _kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    _kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE

    _kernel32.Thread32First.argtypes = [wintypes.HANDLE, ctypes.POINTER(_THREADENTRY32)]
    _kernel32.Thread32First.restype = wintypes.BOOL

    _kernel32.Thread32Next.argtypes = [wintypes.HANDLE, ctypes.POINTER(_THREADENTRY32)]
    _kernel32.Thread32Next.restype = wintypes.BOOL

    _kernel32.OpenThread.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenThread.restype = wintypes.HANDLE

    _kernel32.ResumeThread.argtypes = [wintypes.HANDLE]
    _kernel32.ResumeThread.restype = wintypes.DWORD

    def _create_kill_on_close_job():
        job = _kernel32.CreateJobObjectW(None, None)
        if not job:
            raise ctypes.WinError(ctypes.get_last_error())
        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        ok = _kernel32.SetInformationJobObject(
            job,
            JobObjectExtendedLimitInformation,
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        if not ok:
            _kernel32.CloseHandle(job)
            raise ctypes.WinError(ctypes.get_last_error())
        return job

    JOB_OBJECT_LIMIT_ACTIVE_PROCESS = 0x00000008
    JOB_OBJECT_LIMIT_JOB_MEMORY = 0x00000200
    CREATE_BREAKAWAY_FROM_JOB = 0x01000000

    def create_capped_job(active_process_limit: int, job_memory_limit_bytes: int):
        """Kill-on-close Job Object that also bounds live process count and committed memory.

        A fork bomb inside the job fails at CreateProcess instead of exhausting the box.
        """
        if int(active_process_limit) < 2:
            raise ValueError(f"active_process_limit must be >= 2, got {active_process_limit}")
        job = _kernel32.CreateJobObjectW(None, None)
        if not job:
            raise ctypes.WinError(ctypes.get_last_error())
        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = (
            JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            | JOB_OBJECT_LIMIT_ACTIVE_PROCESS
            | JOB_OBJECT_LIMIT_JOB_MEMORY
        )
        # TRAP: the kernel admits one process past ActiveProcessLimit (measured: limit N lets N+1 live),
        # so the stored limit is N-1 and the tree never exceeds the N the caller asked for.
        # N=1 is unrepresentable (stored 1 admits 2), hence the refusal above.
        info.BasicLimitInformation.ActiveProcessLimit = int(active_process_limit) - 1
        info.JobMemoryLimit = int(job_memory_limit_bytes)
        ok = _kernel32.SetInformationJobObject(
            job,
            JobObjectExtendedLimitInformation,
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        if not ok:
            err = ctypes.get_last_error()
            _kernel32.CloseHandle(job)
            raise ctypes.WinError(err)
        return job

    def _assign_to_job(job, process_handle) -> None:
        ok = _kernel32.AssignProcessToJobObject(job, process_handle)
        if not ok:
            raise ctypes.WinError(ctypes.get_last_error())

    BELOW_NORMAL_PRIORITY_CLASS = 0x00004000

    _kernel32.GetCurrentProcess.argtypes = []
    _kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    _kernel32.GetProcessAffinityMask.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(ctypes.c_size_t),
        ctypes.POINTER(ctypes.c_size_t),
    ]
    _kernel32.GetProcessAffinityMask.restype = wintypes.BOOL
    _kernel32.SetProcessAffinityMask.argtypes = [wintypes.HANDLE, ctypes.c_size_t]
    _kernel32.SetProcessAffinityMask.restype = wintypes.BOOL

    def _current_affinity_cpus() -> list[int]:
        proc_mask = ctypes.c_size_t()
        sys_mask = ctypes.c_size_t()
        if not _kernel32.GetProcessAffinityMask(
            _kernel32.GetCurrentProcess(), ctypes.byref(proc_mask), ctypes.byref(sys_mask)
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        return [i for i in range(ctypes.sizeof(ctypes.c_size_t) * 8) if proc_mask.value >> i & 1]

    def _apply_background_affinity(process_handle, cpus) -> None:
        """Pin the (still suspended) child to `cpus` (from `background_leg_cpus`); descendants inherit the mask."""
        mask = 0
        for cpu in cpus or ():
            mask |= 1 << cpu
        if mask and not _kernel32.SetProcessAffinityMask(process_handle, mask):
            raise ctypes.WinError(ctypes.get_last_error())

    def _resume_suspended_process(pid: int) -> None:
        """Resume every thread of a CREATE_SUSPENDED process by pid.

        Closes the TOCTOU window between
        `Popen` and job assignment. The child is created suspended, assigned
        to the job while it cannot yet run any code (so it cannot spawn a
        grandchild that escapes membership), then resumed here.

        `subprocess.Popen` closes its own thread handle immediately after
        `CreateProcess` returns (a CPython internal detail on the Windows
        code path), so the suspended thread cannot be resumed via the Popen
        object itself. Re-open it via a Toolhelp32 snapshot instead. There
        is exactly one thread at this point — the child has not executed any
        code yet, so it cannot have created more.
        """
        snap = _kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPTHREAD, 0)
        invalid = ctypes.c_void_p(-1).value
        if not snap or snap == invalid:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            entry = _THREADENTRY32()
            entry.dwSize = ctypes.sizeof(_THREADENTRY32)
            found = False
            ok = _kernel32.Thread32First(snap, ctypes.byref(entry))
            while ok:
                if entry.th32OwnerProcessID == pid:
                    found = True
                    hthread = _kernel32.OpenThread(
                        THREAD_SUSPEND_RESUME, False, entry.th32ThreadID
                    )
                    if hthread:
                        try:
                            _kernel32.ResumeThread(hthread)
                        finally:
                            _kernel32.CloseHandle(hthread)
                ok = _kernel32.Thread32Next(snap, ctypes.byref(entry))
            if not found:
                raise RuntimeError(f"no threads found for suspended pid {pid}")
        finally:
            _kernel32.CloseHandle(snap)


def derive_worker_cap() -> int:
    from coordinator_core.telemetry import host_sampler

    avail = host_sampler.avail_mb()[0]
    try:
        import psutil

        physical_cores = psutil.cpu_count(logical=False) or os.cpu_count() or 2
        cap = physical_cores / 2
    except ImportError:
        logical_cores = os.cpu_count() or 2
        cap = logical_cores // 2
    if avail is not None:
        cap = min(cap, avail / 150)

    return max(1, int(cap))


DEFAULT_ACTIVE_PROCESS_LIMIT = 50
BACKGROUND_CPU_DIVISOR = 3
POSIX_BACKGROUND_NICE = 10


def background_cpus(allowed) -> list[int]:
    """Lowest `max(1, len(allowed) // BACKGROUND_CPU_DIVISOR)` of the allowed cpu ids: a background leg's share."""
    allowed = sorted(allowed)
    return allowed[: max(1, len(allowed) // BACKGROUND_CPU_DIVISOR)]


TEST_AFFINITY_KEY = "engine.test_affinity"


class LegAffinityError(ValueError):
    """`engine.test_affinity` is unparseable or names no cpu this process may use."""


def parse_cpu_list(text: str) -> set[int]:
    """`"0-15"`, `"0,2,4-6"` -> the cpu ids; raises `LegAffinityError` naming `TEST_AFFINITY_KEY` on anything else."""
    cpus: set[int] = set()
    for part in str(text).split(","):
        lo, sep, hi = part.strip().partition("-")
        try:
            first = int(lo)
            last = int(hi) if sep else first
        except ValueError:
            first, last = 0, -1
        if first < 0 or last < first:
            raise LegAffinityError(
                f"{TEST_AFFINITY_KEY}={text!r} is not a cpu list (e.g. '0-15' or '0,2,4-6')"
            )
        cpus.update(range(first, last + 1))
    return cpus


def _allowed_cpus() -> list[int] | None:
    """The cpus this process may run on; None where the OS exposes no affinity (macOS)."""
    if IS_WINDOWS:
        return _current_affinity_cpus()
    if hasattr(os, "sched_getaffinity") and hasattr(os, "sched_setaffinity"):
        return sorted(os.sched_getaffinity(0))
    return None


def configured_leg_cpus(allowed=None) -> list[int] | None:
    """`engine.test_affinity` as a sorted cpu list, or None when the key is unset or the OS cannot pin.

    Read in-process from the machine-local registry (no spawn). The result is the configured set
    intersected with `allowed` (default: this process's own affinity); an empty intersection raises
    `LegAffinityError`. Engine test-leg spawn sites apply it so the leg and its descendants inherit it.
    """
    from coordinator_core.machine_resolver import registry_get

    value = (registry_get(TEST_AFFINITY_KEY) or "").strip()
    if not value:
        return None
    wanted = parse_cpu_list(value)
    allowed = _allowed_cpus() if allowed is None else list(allowed)
    if allowed is None:
        return None
    usable = sorted(wanted & set(allowed))
    if not usable:
        raise LegAffinityError(
            f"{TEST_AFFINITY_KEY}={value!r} names no cpu this process may use (allowed: {sorted(allowed)})"
        )
    return usable


def background_leg_cpus() -> list[int] | None:
    """A background leg's cpu set: `configured_leg_cpus()` when the key is set, else `background_cpus` of the allowed set."""
    allowed = _allowed_cpus()
    if allowed is None:
        return None
    return configured_leg_cpus(allowed) or background_cpus(allowed)


def _background_env(env) -> dict:
    """`env` (default: this process's) with each BLAS pool capped at one thread unless the caller set it."""
    from coordinator_core.testing.spawn_depth import BLAS_THREAD_KEYS

    out = dict(os.environ if env is None else env)
    for key in BLAS_THREAD_KEYS:
        out.setdefault(key, "1")
    return out


def _posix_background_preexec(prior) -> "Callable[[], None]":
    cpus = set(background_leg_cpus() or ())

    def preexec() -> None:
        if prior is not None:
            prior()
        try:
            os.nice(POSIX_BACKGROUND_NICE)
        except PermissionError:
            # At Darwin nice 19, lowering priority further is already a no-op.
            if sys.platform != "darwin" or os.getpriority(os.PRIO_PROCESS, 0) != 19:
                raise
        if cpus:
            os.sched_setaffinity(0, cpus)

    return preexec


_MIN_JOB_MEMORY_BYTES = 512 * 1024 * 1024
# Steady-state private commit (not RSS, not sessionstart) of one pytest process on a heavy
# suite: collecting 80 dispatch_emit files peaks ~860 MiB per process; 8 workers died under a
# 6.5 GiB job cap (<740 MiB each) after ~2.5 min while 4 workers fit 1.3 GiB each. Also covers an
# uncapped-BLAS child (~790 MiB at sessionstart).
PER_PROCESS_COMMIT_BYTES = 1536 * 1024 * 1024


def default_process_count() -> int:
    """Expected live processes of one pytest run: `derive_worker_cap` xdist workers plus the controller."""
    try:
        return derive_worker_cap() + 1
    except Exception:
        return 1


def default_job_memory_limit_bytes(process_count: int | None = None) -> int:
    """Job commit cap: `PER_PROCESS_COMMIT_BYTES` x `process_count` (default `default_process_count`).

    Commit, not RSS and not a share of available RAM: an 8-worker xdist run died with
    MemoryError at sessionstart under a one-runner share. Never below `_MIN_JOB_MEMORY_BYTES`.
    """
    count = default_process_count() if process_count is None else int(process_count)
    return max(_MIN_JOB_MEMORY_BYTES, PER_PROCESS_COMMIT_BYTES * max(1, count))


def _refuses_kill(pid: int) -> bool:
    """True when `pid` is this process or an ancestor; every kill below refuses such a target."""
    from coordinator_core.box_memory.orphan_reap import is_self_or_ancestor

    return is_self_or_ancestor(pid)


def _killpg_guarded(pgid: int) -> bool:
    """SIGKILL process group `pgid` unless it is our own pid, an ancestor, or our own group."""
    import signal

    if _refuses_kill(pgid) or pgid == os.getpgrp():
        return False
    os.killpg(pgid, signal.SIGKILL)
    return True


def _kill_child(proc) -> bool:
    """`proc.kill()` unless the pid is this process or an ancestor."""
    if _refuses_kill(proc.pid):
        return False
    proc.kill()
    return True


_PROC_STAT_SESSION_FIELD = 3
_PROC_STAT_UTIME_FIELD = 11


def _session_cpu_seconds(sid: int) -> float | None:
    """Summed utime+stime of every live process in session `sid`, read from /proc with no spawn; None where
    /proc is absent. Exited members drop out of the sum, so a caller compares for change, not growth."""
    try:
        names = os.listdir("/proc")
        ticks = os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError):
        return None
    total = 0
    for name in names:
        if not name.isdigit():
            continue
        try:
            with open(f"/proc/{name}/stat", "rb") as fh:
                rest = fh.read().rsplit(b")", 1)[1].split()
            if int(rest[_PROC_STAT_SESSION_FIELD]) == sid:
                total += int(rest[_PROC_STAT_UTIME_FIELD]) + int(rest[_PROC_STAT_UTIME_FIELD + 1])
        except (OSError, IndexError, ValueError):
            continue
    return total / ticks


def spawn_in_capped_job(
    argv,
    *,
    popen_kwargs=None,
    active_process_limit: int = DEFAULT_ACTIVE_PROCESS_LIMIT,
    job_memory_limit_bytes=None,
    process_count: int | None = None,
    background: bool = False,
) -> tuple:
    """Start `argv` inside a process-count- and memory-capped tree; returns `(proc, close)`.

    `background=True` makes the tree a low-priority test leg: BelowNormal priority (nice +10 on
    POSIX), affinity of the lowest `max(1, cpus // 3)` allowed cpus where the OS supports it
    (applied before the child runs), and BLAS pools at one thread unless the caller's env sets
    them. Default off: `private_engine` stays Normal.

    `process_count` is how many processes the caller expects live (e.g. xdist workers + 1); the
    default memory cap is that many x `PER_PROCESS_COMMIT_BYTES`. Ignored when
    `job_memory_limit_bytes` is given.

    `close()` is idempotent and ends the whole tree: a Job Object close on Windows, a killpg of
    the new session on POSIX. Windows spawns CREATE_SUSPENDED, assigns, then resumes, so the
    child cannot fork before it is a job member.

    `close.tree_cpu_s()` returns the tree's cumulative CPU seconds (Windows: job basic accounting;
    Linux: the session's /proc stat sum), or None when unreadable (macOS, a closed job). It spawns
    nothing; compare successive reads for change.

    Trap: POSIX takes no process or memory cap here (the new session plus killpg bounds lifetime
    only). RLIMIT_NPROC is deliberately not used: it counts per user, so one runner's cap would
    refuse fork for every peer session of the same user.
    """
    kwargs = dict(popen_kwargs or {})
    leg_cpus = None
    if background:
        leg_cpus = background_leg_cpus()
        kwargs["env"] = _background_env(kwargs.get("env"))
    if not IS_WINDOWS:
        kwargs["start_new_session"] = True
        if background:
            kwargs["preexec_fn"] = _posix_background_preexec(kwargs.get("preexec_fn"))
        from coordinator_core.win_portability import no_console_creationflags

        proc = subprocess.Popen(argv, **no_console_creationflags(), **kwargs)

        def close_posix() -> None:
            try:
                _killpg_guarded(proc.pid)
            except OSError:
                pass

        close_posix.tree_cpu_s = lambda: _session_cpu_seconds(proc.pid)
        return proc, close_posix

    if job_memory_limit_bytes is None:
        job_memory_limit_bytes = default_job_memory_limit_bytes(process_count)
    job = create_capped_job(active_process_limit, job_memory_limit_bytes)
    base_flags = kwargs.pop("creationflags", CREATE_NO_WINDOW) | CREATE_SUSPENDED
    if background:
        base_flags |= BELOW_NORMAL_PRIORITY_CLASS
    proc = None
    try:
        proc = subprocess.Popen(argv, creationflags=base_flags, **kwargs)
        try:
            _assign_to_job(job, int(proc._handle))
        except OSError:
            # Parent already in a job that forbids nesting assignment: retry once, broken away.
            _kill_child(proc)
            # Never create a replacement while the suspended original might
            # still exist. Timeout propagates through the job cleanup below.
            proc.wait(timeout=2)
            proc = subprocess.Popen(
                argv, creationflags=base_flags | CREATE_BREAKAWAY_FROM_JOB, **kwargs
            )
            _assign_to_job(job, int(proc._handle))
        if background:
            _apply_background_affinity(int(proc._handle), leg_cpus)
        _resume_suspended_process(proc.pid)
    except BaseException:
        if proc is not None and proc.poll() is None:
            try:
                _kill_child(proc)
            except OSError:
                pass
        _kernel32.CloseHandle(job)
        raise
    state = {"job": job}

    def close_windows() -> None:
        if state["job"] is not None:
            _kernel32.CloseHandle(state["job"])
            state["job"] = None
        try:
            _kill_child(proc)
        except OSError:
            pass

    def tree_cpu_s() -> float | None:
        if state["job"] is None:
            return None
        try:
            from coordinator_core.benchmarks.process_time import _windows_query_job_accounting

            info = _windows_query_job_accounting(state["job"])
        except OSError:
            return None
        return (info.TotalUserTime + info.TotalKernelTime) / 1e7

    close_windows.tree_cpu_s = tree_cpu_s
    return proc, close_windows


def run_contained(cmd, timeout, cwd=None, stdin_data=None) -> tuple[int, bytes, bytes]:
    rc, stdout, stderr, _receipt = run_contained_with_receipt(
        cmd, timeout, cwd=cwd, stdin_data=stdin_data
    )
    return rc, stdout, stderr


def run_contained_with_receipt(
    cmd, timeout, cwd=None, stdin_data=None
) -> tuple[int, bytes, bytes, ContainedRunReceipt]:
    """Run `cmd` contained; returns `(rc, stdout, stderr, ContainedRunReceipt)`.

    The receipt comes from the Job handle (Windows) or process group (POSIX) this call owns,
    queried before that handle or group is released. A failed query reads `active_processes` None.
    """
    if IS_WINDOWS:
        return _run_contained_windows(cmd, timeout, cwd=cwd, stdin_data=stdin_data)
    return _run_contained_posix(cmd, timeout, cwd=cwd, stdin_data=stdin_data)


if IS_WINDOWS:

    def _job_accounting(job) -> tuple[int | None, int | None]:
        """`(ActiveProcesses, TotalProcesses)` from a successful query on `job`, else `(None, None)`."""
        info = _JOBOBJECT_BASIC_ACCOUNTING_INFORMATION()
        ok = _kernel32.QueryInformationJobObject(
            job,
            JobObjectBasicAccountingInformation,
            ctypes.byref(info),
            ctypes.sizeof(info),
            None,
        )
        if not ok:
            return None, None
        return int(info.ActiveProcesses), int(info.TotalProcesses)

    def _job_pids(job) -> set[int]:
        """Pids the Job currently lists; empty when the query fails (a sample, not the receipt's verdict)."""
        info = _JOBOBJECT_BASIC_PROCESS_ID_LIST()
        ok = _kernel32.QueryInformationJobObject(
            job,
            JobObjectBasicProcessIdList,
            ctypes.byref(info),
            ctypes.sizeof(info),
            None,
        )
        if not ok:
            return set()
        return {int(info.ProcessIdList[i]) for i in range(info.NumberOfProcessIdsInList)}

    def _drain_job(job) -> tuple[int | None, int | None]:
        """Poll `job` until ActiveProcesses reads 0 or the drain timeout; the last reading stands."""
        deadline = time.monotonic() + RECEIPT_DRAIN_TIMEOUT_S
        while True:
            active, total = _job_accounting(job)
            if active is None or active == 0 or time.monotonic() >= deadline:
                return active, total
            time.sleep(RECEIPT_DRAIN_POLL_S)


def _run_contained_windows(cmd, timeout, cwd=None, stdin_data=None) -> tuple:
    job = _create_kill_on_close_job()
    proc = None
    pids: set[int] = set()
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=cwd,
            stdin=subprocess.PIPE if stdin_data is not None else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=CREATE_NO_WINDOW | CREATE_SUSPENDED,
        )
        try:
            _assign_to_job(job, int(proc._handle))
        finally:
            _resume_suspended_process(proc.pid)
        pids |= _job_pids(job)
        rc = None
        try:
            stdout, stderr = proc.communicate(input=stdin_data, timeout=timeout)
            rc = proc.returncode
        except subprocess.TimeoutExpired:
            pids |= _job_pids(job)
            _kernel32.TerminateJobObject(job, TIMEOUT_RC)
            try:
                stdout, stderr = proc.communicate(timeout=5)
            except Exception:
                stdout, stderr = b"", b""
                for pipe in (proc.stdout, proc.stderr, proc.stdin):
                    if pipe is not None:
                        try:
                            pipe.close()
                        except Exception:
                            pass
            rc = TIMEOUT_RC
        pids |= _job_pids(job)
        _kernel32.TerminateJobObject(job, TIMEOUT_RC)
        active, total = _drain_job(job)
        receipt = ContainedRunReceipt(
            platform="win32-job",
            enrolled_pids=tuple(sorted(pids)),
            total_processes=total,
            active_processes=active,
            query_ok=active is not None,
            queried_before_release=True,
        )
        return rc, stdout, stderr, receipt
    finally:
        _kernel32.CloseHandle(job)
        if proc is not None and proc.poll() is None:
            try:
                _kill_child(proc)
            except Exception:
                pass


def _pgroup_active(pgid: int) -> int | None:
    """0 when group `pgid` is empty (ESRCH), 1 when it still has a member, None when the probe errs."""
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return 0
    except OSError:
        return None
    return 1


def _drain_pgroup(pgid: int) -> int | None:
    """Probe `pgid` until empty or the drain timeout; a non-empty or erring last probe stands."""
    deadline = time.monotonic() + RECEIPT_DRAIN_TIMEOUT_S
    while True:
        active = _pgroup_active(pgid)
        if active is None or active == 0 or time.monotonic() >= deadline:
            return active
        time.sleep(RECEIPT_DRAIN_POLL_S)


def _run_contained_posix(cmd, timeout, cwd=None, stdin_data=None) -> tuple:
    from coordinator_core.win_portability import no_console_creationflags

    proc = subprocess.Popen(
        cmd,
        cwd=cwd,
        stdin=subprocess.PIPE if stdin_data is not None else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
        **no_console_creationflags(),
    )
    # invariant: the new session makes pgid == proc.pid; read it now, since getpgid fails once communicate reaps the leader.
    pgid = proc.pid
    try:
        try:
            stdout, stderr = proc.communicate(input=stdin_data, timeout=timeout)
            rc = proc.returncode
        except subprocess.TimeoutExpired:
            rc = TIMEOUT_RC
            if _pgroup_active(pgid) != 0:
                try:
                    _killpg_guarded(pgid)
                except OSError:
                    pass
            try:
                stdout, stderr = proc.communicate(timeout=5)
            except Exception:
                stdout, stderr = b"", b""
        # invariant: SIGKILL only after a probe finds members; a pgid cannot be recycled while a member holds it.
        if _pgroup_active(pgid) != 0:
            try:
                _killpg_guarded(pgid)
            except OSError:
                pass
        active = _drain_pgroup(pgid)
        receipt = ContainedRunReceipt(
            platform="posix-pgroup",
            enrolled_pids=(pgid,),
            total_processes=None,
            active_processes=active,
            query_ok=active is not None,
            queried_before_release=True,
        )
        return rc, stdout, stderr, receipt
    finally:
        if proc.poll() is None:
            try:
                _kill_child(proc)
            except Exception:
                pass


_SPAWN_SCRIPT_BODY = textwrap.dedent(
    """
    import subprocess
    import sys
    import time

    def main():
        tag = sys.argv[1]
        depth = int(sys.argv[2])
        hard_expiry = float(sys.argv[3])
        start = time.time()
        if depth > 0:
            subprocess.Popen(
                [sys.executable, sys.argv[0], tag, str(depth - 1), str(hard_expiry)]
            )
        while time.time() - start < hard_expiry:
            time.sleep(0.2)

    if __name__ == "__main__":
        main()
    """
)


def _write_spawn_script() -> str:
    fd, path = tempfile.mkstemp(prefix="diag-spawn-", suffix=".py", dir=managed_tempdir())
    with os.fdopen(fd, "w", newline="\n") as f:
        f.write(_SPAWN_SCRIPT_BODY)
    return path


def _count_tagged_survivors(tag: str) -> int:
    try:
        import psutil

        count = 0
        for p in psutil.process_iter(["cmdline"]):
            try:
                cmdline = p.info.get("cmdline") or []
            except Exception:
                continue
            if any(tag in part for part in cmdline):
                count += 1
        return count
    except ImportError:
        pass

    try:
        from coordinator_core.win_portability import (
            leaf_spawn_creationflags,
            no_console_creationflags,
        )

        if IS_WINDOWS:
            out = subprocess.run(
                ["wmic", "process", "get", "commandline"],
                capture_output=True,
                text=True,
                timeout=15,
                **no_console_creationflags(),
            ).stdout
        else:
            out = subprocess.run(
                ["ps", "-eo", "args"],
                capture_output=True,
                text=True,
                timeout=15,
                **leaf_spawn_creationflags(),
            ).stdout
        return sum(1 for line in out.splitlines() if tag in line)
    except Exception:
        return -1


def self_test(hard_expiry: float = 25.0) -> dict:
    results = {"hard_expiry": hard_expiry}
    script_path = _write_spawn_script()
    try:
        from coordinator_core.win_portability import no_console_creationflags

        naive_tag = f"diag-naive-{uuid.uuid4().hex}"
        naive_proc = subprocess.Popen(
            [sys.executable, script_path, naive_tag, "2", str(hard_expiry)],
            # DEVNULL, explicitly: this control's output is genuinely not
            # wanted (the verdict comes from the survivor count below, not
            # from anything the child prints). Saying so beats leaving the
            # streams unspecified, which on Windows discards them by accident
            # -- CREATE_NO_WINDOW with no stream kwarg binds the child to the
            # window-less console the flag allocates. Same observable
            # behaviour, but now it reads as a decision.
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            **no_console_creationflags(),
        )
        try:
            naive_proc.communicate(timeout=3)
        except subprocess.TimeoutExpired:
            _kill_child(naive_proc)
        time.sleep(1.0)
        naive_survivors = _count_tagged_survivors(naive_tag)
        results["naive_survivors"] = naive_survivors
        results["naive_leaked"] = naive_survivors > 0

        contained_tag = f"diag-contained-{uuid.uuid4().hex}"
        rc, _out, _err, receipt = run_contained_with_receipt(
            [sys.executable, script_path, contained_tag, "2", str(hard_expiry)],
            timeout=3,
        )
        time.sleep(1.0)
        contained_survivors = _count_tagged_survivors(contained_tag)
        results["receipt"] = receipt
        results["contained_rc"] = rc
        results["contained_survivors"] = contained_survivors
        results["contained_leaked"] = contained_survivors > 0

        # negative-spec: an UNCOUNTABLE result is not a CLEAN one. Both counters
        # return -1 when neither psutil nor the platform text-enumeration fallback
        # can answer, and `-1 > 0` is False -- so a failed enumeration would render
        # as "contained" on the contained row. Today the naive control happens to
        # catch that (it too reads as not-leaking, which fails falsification), so the
        # verdict is correct only as a side effect of the control. Depending on that
        # is exactly the manufactured green this module exists to detect. Make the
        # uncountable case its own explicit, loud state instead.
        enumeration_failed = naive_survivors < 0 or contained_survivors < 0
        results["enumeration_failed"] = enumeration_failed
        results["falsified"] = (
            not enumeration_failed
            and bool(results["naive_leaked"])
            and not results["contained_leaked"]
            and receipt.clean()
        )

        time.sleep(hard_expiry + 2)
    finally:
        try:
            os.remove(script_path)
        except OSError:
            pass

    return results


def _verdict_cell(survivors: int, leaked: bool) -> str:
    if survivors < 0:
        return "UNCOUNTABLE"
    return "LEAKS" if leaked else "contains"


def _print_table(results: dict) -> None:
    print(f"{'strategy':<12} {'survivors':>10}  verdict")
    print(
        f"{'naive':<12} {results['naive_survivors']:>10}  "
        f"{_verdict_cell(results['naive_survivors'], results['naive_leaked'])}"
    )
    print(
        f"{'contained':<12} {results['contained_survivors']:>10}  "
        f"{_verdict_cell(results['contained_survivors'], results['contained_leaked'])}"
    )
    receipt = results["receipt"]
    print(
        f"{'receipt':<12} platform {receipt.platform} "
        f"active_processes {receipt.active_processes} "
        f"total_processes {receipt.total_processes} "
        f"query_ok {receipt.query_ok} "
        f"queried_before_release {receipt.queried_before_release} "
        f"enrolled_pids {list(receipt.enrolled_pids)}"
    )
    print()
    if results.get("enumeration_failed"):
        print(
            "SELF-TEST INCONCLUSIVE: process enumeration failed (neither psutil nor "
            "the platform fallback could answer), so a survivor count of -1 means "
            "NOT LOOKED, never NOT LEAKED. This is not a pass and not a failure of "
            "containment -- install psutil and re-run before trusting any verdict."
        )
        return
    if results["falsified"]:
        print("SELF-TEST PASSED: naive path leaked, contained path did not.")
    else:
        print(
            "SELF-TEST FAILED TO FALSIFY: could not demonstrate naive-leaks / "
            "contained-holds. Do not trust this harness until this is fixed."
        )


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if "--self-test" in argv:
        results = self_test()
        _print_table(results)
        return 0 if results["falsified"] else 1
    print("usage: python -m coordinator_core.diagnostics.contained_run --self-test")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
