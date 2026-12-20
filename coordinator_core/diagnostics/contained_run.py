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
from dataclasses import dataclass, replace
from typing import Any, Callable, Literal

from coordinator_core.temp_layout import managed_tempdir

IS_WINDOWS = sys.platform == "win32"

TIMEOUT_RC = 124

GENERATES: list = []

RECEIPT_DRAIN_POLL_S = 0.05
RECEIPT_DRAIN_TIMEOUT_S = 2.0


@dataclass(frozen=True)
class CapUnsupported:
    """One requested cap this host did not enforce: `limit` names the kind, `requested` the value asked for.

    `limit` is `"active_process_limit"` or `"job_memory_limit_bytes"`; `platform` is `sys.platform`.
    """

    limit: Literal["active_process_limit", "job_memory_limit_bytes"]
    requested: int
    platform: str


def cap_unsupported_for(
    active_process_limit: int | None, job_memory_limit_bytes: int | None
) -> tuple[CapUnsupported, ...]:
    """The caps this host cannot enforce among those requested (None = not requested); empty on Windows."""
    if IS_WINDOWS:
        return ()
    found = []
    if active_process_limit is not None:
        found.append(CapUnsupported("active_process_limit", int(active_process_limit), sys.platform))
    if job_memory_limit_bytes is not None:
        found.append(CapUnsupported("job_memory_limit_bytes", int(job_memory_limit_bytes), sys.platform))
    return tuple(found)


@dataclass(frozen=True)
class ContainedRunReceipt:
    """Teardown evidence from the Job (Windows) or process group (POSIX) `run_contained_with_receipt` owns.

    `active_processes` None means unknown (query failed or skipped) and is never coerced to 0.
    POSIX cannot count a group's members without external enumeration, so a non-empty group at the
    drain timeout reads 1 (at least one member).

    `executed` False means the child was refused before it ran any code and `failure` names the
    step (one of `FAIL_CLOSED_STEPS`, suffixed `+terminate` when the suspended child could not be
    terminated). `executed` `EXECUTED_UNKNOWN` means a resume failed after at least one thread
    resumed, so the child may have run code; it is never coerced to False and `clean()` is False.
    `pid` and `birth_time` (process creation time, integer ns since the Unix epoch)
    identify the child; `birth_time` None means the OS gave no creation time.

    `limits` is `(active_process_limit, job_memory_limit_bytes)` read back from the live Job before
    release, in the units `job_limits` was requested in; None when no limits were requested, the
    host has no per-group cap (POSIX), or the readback failed.

    `job_affinity` is the Job-level cpu mask (`JOBOBJECT_BASIC_LIMIT_INFORMATION.Affinity`) read back
    from the live Job, which bounds every descendant; None when no mask was requested, the host has no
    Job-level affinity (POSIX), or the readback failed.

    `cap_unsupported` lists each explicitly requested cap the host did not enforce (POSIX only;
    empty when none was requested and on Windows). `requested_active_process_limit` and
    `requested_job_memory_limit_bytes` carry the asked-for values, None when not requested
    (lifecycle-only); `limits` stays the Windows readback only. Nothing here measures memory: POSIX
    sampled tree RSS is neither per-process address space nor Windows Job commit.
    """

    platform: str
    enrolled_pids: tuple[int, ...]
    total_processes: int | None
    active_processes: int | None
    query_ok: bool
    queried_before_release: bool
    executed: bool | Literal["unknown"] = True
    failure: str | None = None
    pid: int | None = None
    birth_time: int | None = None
    limits: tuple[int, int] | None = None
    job_affinity: int | None = None
    cap_unsupported: tuple[CapUnsupported, ...] = ()
    requested_active_process_limit: int | None = None
    requested_job_memory_limit_bytes: int | None = None

    def caps_enforced(self) -> bool:
        """True only when the host reports none unsupported and the Job readback is present and equals every requested value recorded.

        A caller whose placement requires a cap must test this, never `executed`: a lifecycle-only
        POSIX run executes fine and reads False here.
        """
        if self.cap_unsupported or self.limits is None:
            return False
        requested = (self.requested_active_process_limit, self.requested_job_memory_limit_bytes)
        return all(want is None or want == got for want, got in zip(requested, self.limits))

    def clean(self) -> bool:
        return (
            self.executed is True
            and self.query_ok
            and self.queried_before_release
            and self.active_processes == 0
        )


FAIL_CLOSED_STEPS = (
    "job-assign",
    "job-membership",
    "affinity-apply",
    "affinity-readback",
    "job-affinity-readback",
    "birth-time",
    "pre-dispatch-hook",
    "resume",
    "resume-openthread",
    "resume-resumethread",
    "resume-not-suspended",
    "resume-still-suspended",
    "resume-probe",
    "resume-closehandle",
)

EXECUTED_UNKNOWN = "unknown"

_THREAD_OP_FAILED = 0xFFFFFFFF


class ResumeStepError(OSError):
    """A resume step failed; `step` names it and `resumed_threads` counts threads already running."""

    def __init__(self, step: str, resumed_threads: int, detail: str = "") -> None:
        super().__init__(f"{step}: {detail}" if detail else step)
        self.step = step
        self.resumed_threads = resumed_threads


def _resume_threads(thread_ids, open_thread, resume_thread, suspend_thread, close_handle) -> int:
    """Resume each suspended thread and probe it; returns the verified-resumed count.

    Raises `ResumeStepError` naming the failing step, with `resumed_threads` the count already
    running. A thread counts as resumed only when its previous suspend count was 1. The probe
    suspends and resumes a thread that is already running child code. An unexpected exception
    once any thread has resumed is raised as `ResumeStepError("resume-probe", ...)`.
    """
    resumed = 0
    seen = 0
    for tid in thread_ids:
        seen += 1
        try:
            handle = open_thread(tid)
        except Exception as err:
            if resumed == 0:
                raise
            raise ResumeStepError("resume-openthread", resumed, f"thread {tid}: {err!r}") from err
        if not handle:
            raise ResumeStepError("resume-openthread", resumed, f"thread {tid}")
        failure: BaseException | None = None
        try:
            previous = resume_thread(handle)
            if previous == _THREAD_OP_FAILED:
                raise ResumeStepError("resume-resumethread", resumed, f"thread {tid}")
            if previous != 1:
                running = resumed + 1 if previous == 0 else resumed
                raise ResumeStepError(
                    "resume-not-suspended", running, f"thread {tid} previous count {previous}"
                )
            resumed += 1
            probe = suspend_thread(handle)
            if probe == _THREAD_OP_FAILED:
                raise ResumeStepError("resume-probe", resumed, f"thread {tid}")
            if probe > 0:
                raise ResumeStepError("resume-still-suspended", resumed, f"thread {tid}")
            if resume_thread(handle) != 1:
                raise ResumeStepError("resume-probe", resumed, f"thread {tid} probe undo")
        except ResumeStepError as err:
            failure = err
        except Exception as err:
            failure = (
                err
                if resumed == 0
                else ResumeStepError("resume-probe", resumed, f"thread {tid}: {err!r}")
            )
        try:
            close_handle(handle)
        except Exception as err:
            if failure is None and resumed > 0:
                failure = ResumeStepError(
                    "resume-closehandle", resumed, f"thread {tid}: {err!r}"
                )
                failure.__cause__ = err
        if failure is not None:
            raise failure
    if seen == 0:
        raise ResumeStepError("resume", 0, "no threads found")
    return resumed

CREATE_NO_WINDOW = 0x08000000
CREATE_SUSPENDED = 0x00000004

if IS_WINDOWS:
    import ctypes.wintypes as wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    JobObjectExtendedLimitInformation = 9
    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
    JOB_OBJECT_LIMIT_AFFINITY = 0x00000010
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

    _kernel32.SuspendThread.argtypes = [wintypes.HANDLE]
    _kernel32.SuspendThread.restype = wintypes.DWORD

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

    _kernel32.IsProcessInJob.argtypes = [wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL)]
    _kernel32.IsProcessInJob.restype = wintypes.BOOL
    _kernel32.GetProcessTimes.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
    ]
    _kernel32.GetProcessTimes.restype = wintypes.BOOL
    _kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _kernel32.TerminateProcess.restype = wintypes.BOOL

    _FILETIME_UNIX_EPOCH_100NS = 116444736000000000

    def _popen_suspended(
        cmd, cwd=None, stdin_pipe=False, env=None, stdout=None, stderr=None
    ) -> "subprocess.Popen":
        """Start `cmd` CREATE_SUSPENDED; stdout/stderr are piped unless a file object is given (and stdin when `stdin_pipe`)."""
        return subprocess.Popen(
            cmd,
            cwd=cwd,
            env=env,
            stdin=subprocess.PIPE if stdin_pipe else None,
            stdout=subprocess.PIPE if stdout is None else stdout,
            stderr=subprocess.PIPE if stderr is None else stderr,
            creationflags=CREATE_NO_WINDOW | CREATE_SUSPENDED,
        )

    def _verify_in_job(job, process_handle) -> bool:
        """True when the process is a member of `job`: IsProcessInJob, else the Job's pid list."""
        result = wintypes.BOOL()
        if _kernel32.IsProcessInJob(process_handle, job, ctypes.byref(result)):
            return bool(result.value)
        pid = _kernel32.GetProcessId(process_handle)
        return bool(pid) and int(pid) in _job_pids(job)

    def _apply_hard_affinity(process_handle, mask: int) -> None:
        if not _kernel32.SetProcessAffinityMask(process_handle, int(mask)):
            raise ctypes.WinError(ctypes.get_last_error())

    def _apply_job_affinity(job, mask: int) -> None:
        """Set the Job's affinity limit to `mask`, keeping every limit the Job already carries."""
        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        if not _kernel32.QueryInformationJobObject(
            job,
            JobObjectExtendedLimitInformation,
            ctypes.byref(info),
            ctypes.sizeof(info),
            None,
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        info.BasicLimitInformation.LimitFlags |= JOB_OBJECT_LIMIT_AFFINITY
        info.BasicLimitInformation.Affinity = int(mask)
        if not _kernel32.SetInformationJobObject(
            job,
            JobObjectExtendedLimitInformation,
            ctypes.byref(info),
            ctypes.sizeof(info),
        ):
            raise ctypes.WinError(ctypes.get_last_error())

    def _read_job_affinity(job) -> int:
        """The Job's enforced affinity mask; raises when the limit flag is unset or the query fails."""
        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        if not _kernel32.QueryInformationJobObject(
            job,
            JobObjectExtendedLimitInformation,
            ctypes.byref(info),
            ctypes.sizeof(info),
            None,
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        if not int(info.BasicLimitInformation.LimitFlags) & JOB_OBJECT_LIMIT_AFFINITY:
            raise OSError("the Job carries no affinity limit")
        return int(info.BasicLimitInformation.Affinity)

    def _read_affinity(process_handle) -> int:
        proc_mask = ctypes.c_size_t()
        sys_mask = ctypes.c_size_t()
        if not _kernel32.GetProcessAffinityMask(
            process_handle, ctypes.byref(proc_mask), ctypes.byref(sys_mask)
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        return int(proc_mask.value)

    def _process_birth_time(process_handle) -> int:
        """Process creation time as integer ns since the Unix epoch (FILETIME is 100ns since 1601)."""
        created, exited, kernel, user = (wintypes.FILETIME() for _ in range(4))
        if not _kernel32.GetProcessTimes(
            process_handle,
            ctypes.byref(created),
            ctypes.byref(exited),
            ctypes.byref(kernel),
            ctypes.byref(user),
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        ticks = (int(created.dwHighDateTime) << 32) | int(created.dwLowDateTime)
        return (ticks - _FILETIME_UNIX_EPOCH_100NS) * 100

    def _terminate_suspended(process_handle) -> None:
        if not _kernel32.TerminateProcess(process_handle, TIMEOUT_RC):
            raise ctypes.WinError(ctypes.get_last_error())

    def _terminate_job(job, exit_code: int) -> None:
        _kernel32.TerminateJobObject(job, exit_code)

    def _close_handle(handle) -> None:
        _kernel32.CloseHandle(handle)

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
            raise ResumeStepError("resume", 0, "thread snapshot failed")
        try:
            entry = _THREADENTRY32()
            entry.dwSize = ctypes.sizeof(_THREADENTRY32)
            thread_ids: list[int] = []
            ok = _kernel32.Thread32First(snap, ctypes.byref(entry))
            while ok:
                if entry.th32OwnerProcessID == pid:
                    thread_ids.append(int(entry.th32ThreadID))
                ok = _kernel32.Thread32Next(snap, ctypes.byref(entry))
        finally:
            _kernel32.CloseHandle(snap)
        _resume_threads(
            thread_ids,
            lambda tid: _kernel32.OpenThread(THREAD_SUSPEND_RESUME, False, tid),
            _kernel32.ResumeThread,
            _kernel32.SuspendThread,
            _kernel32.CloseHandle,
        )

    _kernel32.GetProcessId.argtypes = [wintypes.HANDLE]
    _kernel32.GetProcessId.restype = wintypes.DWORD

else:

    def _win32_only(*_args, **_kwargs) -> None:
        raise OSError("Windows Job Object API is unavailable on this host")

    _create_kill_on_close_job = _win32_only
    _assign_to_job = _win32_only
    _resume_suspended_process = _win32_only
    _popen_suspended = _win32_only
    _verify_in_job = _win32_only
    _apply_hard_affinity = _win32_only
    _read_affinity = _win32_only
    _apply_job_affinity = _win32_only
    _read_job_affinity = _win32_only
    _process_birth_time = _win32_only
    _terminate_suspended = _win32_only
    _terminate_job = _win32_only
    _close_handle = _win32_only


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
POSIX_BACKGROUND_NICE = 10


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
    """A background leg's cpu set: `configured_leg_cpus()` when the key is set, else None (no mask, the full allowed set)."""
    allowed = _allowed_cpus()
    if allowed is None:
        return None
    return configured_leg_cpus(allowed)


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
            # trap: Darwin's `nice` utility reaches 20, where os.nice raises; 19 and 20 are already the floor.
            if sys.platform != "darwin" or os.getpriority(os.PRIO_PROCESS, 0) < 19:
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
_PROC_STAT_STARTTIME_FIELD = 19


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
    active_process_limit: int | None = None,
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

    `active_process_limit` None means `DEFAULT_ACTIVE_PROCESS_LIMIT` on Windows and not requested
    on POSIX.

    Trap: POSIX takes no process or memory cap here (the new session plus killpg bounds lifetime
    only). RLIMIT_NPROC is deliberately not used: it counts per user, so one runner's cap would
    refuse fork for every peer session of the same user. A cap passed explicitly on POSIX is not
    refused; `close.cap_unsupported` is the tuple of `CapUnsupported` for each one given (empty
    otherwise, and always empty on Windows), so a caller that needs a cap reads it before relying on one.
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
        close_posix.cap_unsupported = cap_unsupported_for(active_process_limit, job_memory_limit_bytes)
        return proc, close_posix

    if active_process_limit is None:
        active_process_limit = DEFAULT_ACTIVE_PROCESS_LIMIT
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
    close_windows.cap_unsupported = ()
    return proc, close_windows


def run_contained(cmd, timeout, cwd=None, stdin_data=None) -> tuple[int, bytes, bytes]:
    rc, stdout, stderr, _receipt = run_contained_with_receipt(
        cmd, timeout, cwd=cwd, stdin_data=stdin_data
    )
    return rc, stdout, stderr


def run_contained_with_receipt(
    cmd,
    timeout,
    cwd=None,
    stdin_data=None,
    *,
    affinity_mask: int | None = None,
    on_pre_dispatch: Callable[[int, int], None] | None = None,
    job_limits: tuple[int, int] | None = None,
    env: dict | None = None,
    stdout_path: str | None = None,
    stderr_path: str | None = None,
    popen_suspended: Callable[..., Any] | None = None,
    on_cap_unsupported: Callable[[tuple[CapUnsupported, ...]], None] | None = None,
) -> tuple[int, bytes, bytes, ContainedRunReceipt]:
    """Run `cmd` contained; returns `(rc, stdout, stderr, ContainedRunReceipt)`.

    The receipt comes from the Job handle (Windows) or process group (POSIX) this call owns,
    queried before that handle or group is released. A failed query reads `active_processes` None.

    Fail-closed start: the child is created held (suspended on Windows, gated before exec on POSIX)
    and released only after (1) it is enrolled in the runner-owned Job or group and membership is
    verified, (2) `affinity_mask` (a cpu bit mask) is applied and read back equal when given (on
    Windows also set as the Job's own affinity limit and read back, so descendants cannot widen it), and
    (3) `on_pre_dispatch(pid, birth_time)` returned when given. Any failure terminates the held
    child, never releases it, and returns `(TIMEOUT_RC, b"", b"", receipt)` with
    `receipt.executed` False (`EXECUTED_UNKNOWN` when a resume failed after a thread resumed) and
    `receipt.failure` one of `FAIL_CLOSED_STEPS`.

    `job_limits=(active_process_limit, job_memory_limit_bytes)` makes the Windows Job a capped one
    (`create_capped_job`; limit >= 2) and `receipt.limits` the readback taken before release; POSIX
    has no per-group cap, so it runs lifecycle-only, never refuses, records `limits` None and puts one
    `CapUnsupported` per requested limit in `receipt.cap_unsupported` (requested values in
    `receipt.requested_*`). `on_cap_unsupported(entries)` is called with those entries before the child
    is spawned, only when there are any, so an admission caller that requires a cap can decline before
    any payload work; a placement that needs a cap tests `receipt.caps_enforced()`. `env` replaces the
    child environment when given. `stdout_path`/`stderr_path` send that stream to a file the runner
    opens and closes; the returned bytes for such a stream are b"".

    `popen_suspended` (Windows only) replaces `_popen_suspended` as the creator of the held child;
    it takes `_popen_suspended`'s arguments and returns a suspended process object. Every admission
    step is unchanged. On POSIX a non-None value raises ValueError before any spawn.
    """
    if popen_suspended is not None and not IS_WINDOWS:
        raise ValueError("popen_suspended is Windows-only")
    extra = {}
    if popen_suspended is not None:
        extra["popen_suspended"] = popen_suspended
    if job_limits is not None:
        extra["job_limits"] = job_limits
        if on_cap_unsupported is not None:
            unsupported = cap_unsupported_for(*job_limits)
            if unsupported:
                on_cap_unsupported(unsupported)
    if env is not None:
        extra["env"] = env
    if stdout_path is not None:
        extra["stdout_path"] = stdout_path
    if stderr_path is not None:
        extra["stderr_path"] = stderr_path
    runner = _run_contained_windows if IS_WINDOWS else _run_contained_posix
    return runner(
        cmd,
        timeout,
        cwd=cwd,
        stdin_data=stdin_data,
        affinity_mask=affinity_mask,
        on_pre_dispatch=on_pre_dispatch,
        **extra,
    )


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

    def _job_limits_readback(job) -> tuple[int, int] | None:
        """`(active_process_limit, job_memory_limit_bytes)` the live Job enforces, else None.

        The stored ActiveProcessLimit is one below the request (see `create_capped_job`), so the
        reported figure adds it back; None when either limit flag is unset or the query fails.
        """
        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        ok = _kernel32.QueryInformationJobObject(
            job,
            JobObjectExtendedLimitInformation,
            ctypes.byref(info),
            ctypes.sizeof(info),
            None,
        )
        if not ok:
            return None
        flags = int(info.BasicLimitInformation.LimitFlags)
        if not (flags & JOB_OBJECT_LIMIT_ACTIVE_PROCESS and flags & JOB_OBJECT_LIMIT_JOB_MEMORY):
            return None
        return int(info.BasicLimitInformation.ActiveProcessLimit) + 1, int(info.JobMemoryLimit)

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

else:

    def _job_accounting(job) -> tuple[int | None, int | None]:
        return None, None

    def _job_pids(job) -> set[int]:
        return set()

    def _job_limits_readback(job) -> tuple[int, int] | None:
        return None

    def _drain_job(job) -> tuple[int | None, int | None]:
        return _job_accounting(job)


def _close_pipes(proc) -> None:
    for pipe in (proc.stdout, proc.stderr, proc.stdin):
        if pipe is not None:
            try:
                pipe.close()
            except Exception:
                pass


def _admit_windows(job, proc, affinity_mask, on_pre_dispatch) -> tuple[str | None, int | None, bool | Literal["unknown"]]:
    """Steps 2-5 for a suspended `proc`: `(failed_step_or_None, birth_time, executed_state)`.

    `executed_state` is True on success, `EXECUTED_UNKNOWN` when a resume failed after a thread
    already resumed, and False for every failure before any thread ran. The caller still
    terminates the child and the Job on failure.
    """
    step = "job-assign"
    birth = None
    handle = int(proc._handle)
    try:
        _assign_to_job(job, handle)
        step = "job-membership"
        if not _verify_in_job(job, handle):
            raise OSError("child is not a member of the runner Job")
        if affinity_mask is not None:
            step = "affinity-apply"
            _apply_hard_affinity(handle, affinity_mask)
            step = "affinity-readback"
            if _read_affinity(handle) != affinity_mask:
                raise OSError("affinity readback differs from the requested mask")
            step = "job-affinity-readback"
            _apply_job_affinity(job, affinity_mask)
            if _read_job_affinity(job) != affinity_mask:
                raise OSError("job affinity readback differs from the requested mask")
        step = "birth-time"
        try:
            birth = _process_birth_time(handle)
        except OSError:
            birth = None
        if birth is None and on_pre_dispatch is not None:
            raise OSError("no process birth time to bind")
        if on_pre_dispatch is not None:
            step = "pre-dispatch-hook"
            on_pre_dispatch(proc.pid, birth)
        step = "resume"
        _resume_suspended_process(proc.pid)
    except ResumeStepError as err:
        state = EXECUTED_UNKNOWN if err.resumed_threads > 0 else False
        return err.step, birth, state
    except Exception:
        return step, birth, False
    return None, birth, True


def _open_output_files(stdout_path, stderr_path) -> tuple[list, dict]:
    """Open the requested output files; `(opened, popen_kwargs)` with only the streams given."""
    opened: list = []
    kwargs: dict = {}
    try:
        for key, path in (("stdout", stdout_path), ("stderr", stderr_path)):
            if path is not None:
                handle = open(path, "wb")
                opened.append(handle)
                kwargs[key] = handle
    except BaseException:
        for handle in opened:
            handle.close()
        raise
    return opened, kwargs


def _bytes_or_empty(data) -> bytes:
    return b"" if data is None else data


def _run_contained_windows(
    cmd,
    timeout,
    cwd=None,
    stdin_data=None,
    affinity_mask=None,
    on_pre_dispatch=None,
    job_limits=None,
    env=None,
    stdout_path=None,
    stderr_path=None,
    popen_suspended=None,
) -> tuple:
    opened, out_kwargs = _open_output_files(stdout_path, stderr_path)
    try:
        return _run_contained_windows_job(
            cmd,
            timeout,
            cwd,
            stdin_data,
            affinity_mask,
            on_pre_dispatch,
            job_limits,
            env,
            out_kwargs,
            popen_suspended,
        )
    finally:
        for handle in opened:
            handle.close()


def _run_contained_windows_job(
    cmd,
    timeout,
    cwd,
    stdin_data,
    affinity_mask,
    on_pre_dispatch,
    job_limits,
    env,
    out_kwargs,
    popen_suspended=None,
) -> tuple:
    if job_limits is None:
        job = _create_kill_on_close_job()
    else:
        job = create_capped_job(int(job_limits[0]), int(job_limits[1]))
    proc = None
    pids: set[int] = set()

    requested_fields = (
        {}
        if job_limits is None
        else {
            "requested_active_process_limit": int(job_limits[0]),
            "requested_job_memory_limit_bytes": int(job_limits[1]),
        }
    )

    def read_limits() -> tuple[int, int] | None:
        if job_limits is None:
            return None
        try:
            return _job_limits_readback(job)
        except Exception:
            return None

    def read_job_affinity() -> int | None:
        if affinity_mask is None:
            return None
        try:
            return int(_read_job_affinity(job))
        except Exception:
            return None

    try:
        popen_kwargs = dict(out_kwargs)
        if env is not None:
            popen_kwargs["env"] = env
        spawn = _popen_suspended if popen_suspended is None else popen_suspended
        proc = spawn(
            cmd, cwd=cwd, stdin_pipe=stdin_data is not None, **popen_kwargs
        )
        failed, birth, executed_state = _admit_windows(job, proc, affinity_mask, on_pre_dispatch)
        if failed is not None:
            terminate_failed = False
            try:
                _terminate_suspended(int(proc._handle))
            except Exception:
                terminate_failed = True
            if failed != "job-assign":
                try:
                    pids |= _job_pids(job)
                except Exception:
                    pass
            if terminate_failed:
                _close_pipes(proc)
            else:
                try:
                    proc.communicate(timeout=5)
                except Exception:
                    _close_pipes(proc)
            try:
                active, total = _drain_job(job)
            except Exception:
                active, total = None, None
            receipt = ContainedRunReceipt(
                platform="win32-job",
                enrolled_pids=tuple(sorted(pids)),
                total_processes=total,
                active_processes=active,
                query_ok=active is not None,
                queried_before_release=True,
                executed=executed_state,
                failure=failed + ("+terminate" if terminate_failed else ""),
                pid=proc.pid,
                birth_time=birth,
                limits=read_limits(),
                job_affinity=read_job_affinity(),
                **requested_fields,
            )
            return TIMEOUT_RC, b"", b"", receipt
        pids |= _job_pids(job)
        rc = None
        try:
            stdout, stderr = proc.communicate(input=stdin_data, timeout=timeout)
            rc = proc.returncode
        except subprocess.TimeoutExpired:
            pids |= _job_pids(job)
            _terminate_job(job, TIMEOUT_RC)
            try:
                stdout, stderr = proc.communicate(timeout=5)
            except Exception:
                stdout, stderr = b"", b""
                _close_pipes(proc)
            rc = TIMEOUT_RC
        pids |= _job_pids(job)
        _terminate_job(job, TIMEOUT_RC)
        active, total = _drain_job(job)
        receipt = ContainedRunReceipt(
            platform="win32-job",
            enrolled_pids=tuple(sorted(pids)),
            total_processes=total,
            active_processes=active,
            query_ok=active is not None,
            queried_before_release=True,
            pid=proc.pid,
            birth_time=birth,
            limits=read_limits(),
            job_affinity=read_job_affinity(),
            **requested_fields,
        )
        return rc, _bytes_or_empty(stdout), _bytes_or_empty(stderr), receipt
    finally:
        _close_handle(job)
        if proc is not None and proc.poll() is None:
            try:
                _kill_child(proc)
            except Exception:
                pass


def _pgroup_active(pgid: int) -> int | None:
    """0 when group `pgid` is empty (ESRCH), 1 when it still has a member (including EPERM), None when the probe errs."""
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return 0
    except PermissionError:
        return 1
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


# invariant: CPython's POSIX Popen returns only after the child execs, so the hold cannot be a
# preexec_fn that waits on the parent; the child execs this trampoline and execs the command
# only on the go byte.
_GATE_GO = b"g"
_GATE_SRC = (
    "import os, sys\n"
    "fd = int(sys.argv[1])\n"
    "cmd = sys.argv[2:]\n"
    "try:\n"
    "    byte = os.read(fd, 1)\n"
    "except OSError:\n"
    "    byte = b''\n"
    f"if byte != {_GATE_GO!r}:\n"
    f"    os._exit({TIMEOUT_RC})\n"
    "os.close(fd)\n"
    "os.execvp(cmd[0], cmd)\n"
)


def _posix_birth_time(pid: int) -> int | None:
    """Process creation time in integer ns since the Unix epoch: /proc on Linux, psutil elsewhere, else None."""
    try:
        with open(f"/proc/{pid}/stat", "rb") as fh:
            rest = fh.read().rsplit(b")", 1)[1].split()
        start_ticks = int(rest[_PROC_STAT_STARTTIME_FIELD])
        with open("/proc/stat", "rb") as fh:
            btime = next(int(line.split()[1]) for line in fh if line.startswith(b"btime "))
        return btime * 10**9 + start_ticks * 10**9 // os.sysconf("SC_CLK_TCK")
    except (OSError, IndexError, ValueError, StopIteration):
        pass
    try:
        import psutil

        return int(psutil.Process(pid).create_time() * 1e9)
    except Exception:
        return None


def _mask_cpus(mask: int) -> set[int]:
    return {i for i in range(max(int(mask), 0).bit_length()) if mask >> i & 1}


def _admit_posix(pid, affinity_mask, on_pre_dispatch) -> tuple[str | None, int | None]:
    """Steps 2-4 for the gated child `pid`: `(failed_step_or_None, birth_time)`; never releases the gate."""
    step = "job-membership"
    birth = None
    try:
        if os.getpgid(pid) != pid:
            raise OSError("child is not the leader of its own process group")
        if affinity_mask is not None:
            step = "affinity-apply"
            if not (hasattr(os, "sched_setaffinity") and hasattr(os, "sched_getaffinity")):
                raise OSError("this host cannot set cpu affinity")
            cpus = _mask_cpus(affinity_mask)
            os.sched_setaffinity(pid, cpus)
            step = "affinity-readback"
            if set(os.sched_getaffinity(pid)) != cpus:
                raise OSError("affinity readback differs from the requested mask")
        step = "birth-time"
        birth = _posix_birth_time(pid)
        if birth is None and on_pre_dispatch is not None:
            raise OSError("no process birth time to bind")
        if on_pre_dispatch is not None:
            step = "pre-dispatch-hook"
            on_pre_dispatch(pid, birth)
    except Exception:
        return step, birth
    return None, birth


def _run_contained_posix(
    cmd,
    timeout,
    cwd=None,
    stdin_data=None,
    affinity_mask=None,
    on_pre_dispatch=None,
    env=None,
    stdout_path=None,
    stderr_path=None,
    job_limits=None,
) -> tuple:
    opened, out_kwargs = _open_output_files(stdout_path, stderr_path)
    try:
        rc, stdout, stderr, receipt = _run_contained_posix_group(
            cmd, timeout, cwd, stdin_data, affinity_mask, on_pre_dispatch, env, out_kwargs
        )
        if job_limits is not None:
            active_limit, memory_limit = job_limits
            receipt = replace(
                receipt,
                cap_unsupported=cap_unsupported_for(active_limit, memory_limit),
                requested_active_process_limit=int(active_limit),
                requested_job_memory_limit_bytes=int(memory_limit),
            )
    finally:
        for handle in opened:
            handle.close()
    return rc, _bytes_or_empty(stdout), _bytes_or_empty(stderr), receipt


def _run_contained_posix_group(
    cmd, timeout, cwd, stdin_data, affinity_mask, on_pre_dispatch, env, out_kwargs
) -> tuple:
    import shutil

    from coordinator_core.win_portability import no_console_creationflags

    probe = str(cmd[0])
    if cwd is not None and os.sep in probe and not os.path.isabs(probe):
        probe = os.path.join(cwd, probe)
    if shutil.which(probe) is None:
        raise FileNotFoundError(f"contained command not found: {cmd[0]!r}")
    gate_r, gate_w = os.pipe()
    try:
        proc = subprocess.Popen(
            [sys.executable, "-I", "-S", "-c", _GATE_SRC, str(gate_r), *cmd],
            cwd=cwd,
            env=env,
            stdin=subprocess.PIPE if stdin_data is not None else None,
            stdout=out_kwargs.get("stdout", subprocess.PIPE),
            stderr=out_kwargs.get("stderr", subprocess.PIPE),
            start_new_session=True,
            pass_fds=(gate_r,),
            **no_console_creationflags(),
        )
    except BaseException:
        os.close(gate_w)
        raise
    finally:
        os.close(gate_r)
    # invariant: the new session makes pgid == proc.pid; read it now, since getpgid fails once communicate reaps the leader.
    pgid = proc.pid
    try:
        failed, birth = _admit_posix(proc.pid, affinity_mask, on_pre_dispatch)
        if failed is None:
            try:
                os.write(gate_w, _GATE_GO)
            except OSError:
                failed = "resume"
        os.close(gate_w)
        gate_w = -1
        if failed is not None:
            try:
                _killpg_guarded(pgid)
            except OSError:
                pass
            try:
                proc.communicate(timeout=5)
            except Exception:
                _close_pipes(proc)
            active = _drain_pgroup(pgid)
            receipt = ContainedRunReceipt(
                platform="posix-pgroup",
                enrolled_pids=(pgid,),
                total_processes=None,
                active_processes=active,
                query_ok=active is not None,
                queried_before_release=True,
                executed=False,
                failure=failed,
                pid=proc.pid,
                birth_time=birth,
            )
            return TIMEOUT_RC, b"", b"", receipt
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
            pid=proc.pid,
            birth_time=birth,
        )
        return rc, stdout, stderr, receipt
    finally:
        if gate_w >= 0:
            os.close(gate_w)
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

        marker = os.path.join(managed_tempdir(), f"diag-fail-closed-{uuid.uuid4().hex}")

        def refuse(_pid: int, _birth: int) -> None:
            raise RuntimeError("self-test pre-dispatch refusal")

        _rc, _out, _err, refused = run_contained_with_receipt(
            [sys.executable, "-c", f"open({marker!r}, 'w').close()"],
            timeout=10,
            on_pre_dispatch=refuse,
        )
        time.sleep(0.5)
        results["fail_closed_receipt"] = refused
        results["fail_closed_ok"] = (
            refused.executed is False
            and refused.failure == "pre-dispatch-hook"
            and not os.path.exists(marker)
        )
        try:
            os.remove(marker)
        except OSError:
            pass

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
            and results["fail_closed_ok"]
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
    refused = results["fail_closed_receipt"]
    print(
        f"{'fail-closed':<12} {'holds' if results['fail_closed_ok'] else 'BROKEN'} "
        f"executed {refused.executed} failure {refused.failure}"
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
