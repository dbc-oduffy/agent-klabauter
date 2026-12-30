"""Ends the processes a pytest session started and that outlive it, and names the test that started each.

A process is the session's when its environment carries the session's mark (a detached child keeps the mark, whoever
started it), or when its folder or a word of its command line lies under the session's basetemp. Only processes of the
same user that are younger than the session are looked at, and never this process, its ancestors or its xdist workers.
Ending is terminate, then kill; `process_starts` calls this once per session, in the controller, and fails the
session for each process ended here.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import List, Optional, Sequence, Set, Tuple

try:
    import psutil
except ImportError:  # pragma: no cover - psutil is a declared dependency
    psutil = None

# How long a process that outlives the session may take to go by itself.
GRACE_S = 1.0

__all__ = [
    "end_leftovers",
    "is_worker",
    "get_basetemp",
    "is_under_basetemp",
    "collect_ancestor_pids",
    "find_orphans",
    "reap_processes",
]


def is_worker(config) -> bool:
    return getattr(config, "workerinput", None) is not None


def get_basetemp(config) -> Optional[str]:
    factory = getattr(config, "_tmp_path_factory", None)
    if factory is None:
        return None
    basetemp = getattr(factory, "_basetemp", None)
    if basetemp is None:
        return None
    return str(basetemp)


def is_under_basetemp(path_str: Optional[str], basetemp_parts: Sequence[str]) -> bool:
    if not path_str:
        return False
    try:
        parts = Path(path_str).parts
    except Exception:
        return False
    n = len(basetemp_parts)
    if n == 0:
        return False
    return parts[:n] == tuple(basetemp_parts)


def collect_ancestor_pids(pid: int) -> set:
    """Every ancestor pid of `pid`. Fails closed: a `psutil.Error` propagates,
    because a partial set could let `find_orphans` target the shell or CI runner
    that launched pytest; `pytest_sessionfinish` then skips the whole reap."""
    ancestors: set = set()
    if psutil is None:
        return ancestors
    for anc in psutil.Process(pid).parents():
        ancestors.add(anc.pid)
    return ancestors


def _windows_start_times() -> Optional[dict]:
    """pid -> create_time for every process from one NtQuerySystemInformation
    call; None off Windows or on any failure. `psutil.Process(pid)` costs ~3ms
    per process there (OpenProcess), ~2.7s across a loaded box."""
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        import struct

        if ctypes.sizeof(ctypes.c_void_p) != 8:
            return None
        nt = ctypes.WinDLL("ntdll")
        size = 1 << 20
        for _attempt in range(8):
            buf = ctypes.create_string_buffer(size)
            ret = ctypes.c_ulong()
            status = nt.NtQuerySystemInformation(5, buf, size, ctypes.byref(ret))
            if status == 0:
                break
            if ctypes.c_ulong(status).value != 0xC0000004:
                return None
            size = ret.value + (1 << 16)
        else:
            return None
        raw = buf.raw
        starts: dict = {}
        off = 0
        while True:
            nxt = struct.unpack_from("<I", raw, off)[0]
            filetime = struct.unpack_from("<q", raw, off + 32)[0]
            pid = struct.unpack_from("<Q", raw, off + 80)[0]
            starts[pid] = filetime / 1e7 - 11644473600
            if not nxt:
                return starts
            off += nxt
    except Exception:
        return None


def _newer_processes(session_start_time: float, exclude_pids: set) -> list:
    """Processes created at or after `session_start_time`, excluding `exclude_pids`;
    `create_time` is filtered before any per-process handle is opened."""
    starts = _windows_start_times()
    if starts is not None:
        procs = []
        for pid, created in starts.items():
            if pid in exclude_pids or created < session_start_time:
                continue
            try:
                procs.append(psutil.Process(pid))
            except (psutil.Error, OSError):
                continue
        return procs
    procs = []
    for proc in psutil.process_iter(["create_time"]):
        created = proc.info.get("create_time")
        if proc.pid in exclude_pids or created is None or created < session_start_time:
            continue
        procs.append(proc)
    return procs


def find_orphans(
    basetemp: str,
    own_pid: int,
    session_start_time: float,
    own_username: Optional[str],
) -> List["psutil.Process"]:
    if psutil is None:
        return []
    if own_username is None:
        # Unfiltered, `create_time()` on every other user's process takes psutil's slow AccessDenied path (~2.6s over ~700 processes).
        try:
            own_username = psutil.Process(own_pid).username()
        except psutil.Error:
            own_username = None
    basetemp_parts = Path(basetemp).parts
    exclude_pids = collect_ancestor_pids(own_pid) | {own_pid}

    survivors = []
    for proc in _newer_processes(session_start_time, exclude_pids):
        if own_username is not None:
            try:
                if proc.username() != own_username:
                    continue
            except (psutil.Error, OSError):
                continue
        survivors.append(proc)

    orphans = []
    for proc in survivors:
        try:
            cwd = proc.cwd()
        except (psutil.Error, OSError):
            cwd = None
        try:
            cmdline = proc.cmdline()
        except (psutil.Error, OSError):
            cmdline = []
        matched = is_under_basetemp(cwd, basetemp_parts) or any(
            is_under_basetemp(tok, basetemp_parts) for tok in cmdline
        )
        if matched:
            orphans.append(proc)
    return orphans


def _environment(proc: "psutil.Process") -> dict:
    try:
        return proc.environ()
    except (psutil.Error, OSError):
        return {}


def _is_worker_of(proc: "psutil.Process", own_pid: int) -> bool:
    try:
        return proc.ppid() == own_pid and any("sys.stdin.readline()" in token for token in proc.cmdline())
    except (psutil.Error, OSError):
        return True  # it is gone, or not ours to look at


#: Pids that `end_leftovers` has shown to be the session's own and is ending. The suite's kill guard knows a process by its
#: parents, and one that was left behind has lost them.
ending: Set[int] = set()


def end_leftovers(session, mark: Tuple[str, str] = ("", "")) -> List[str]:
    """End what the session left running; one line for each process ended, with its test.

    `mark` is a variable of the session's environment and its value. A process on its way out gets a second to go.
    A scan that fails ends nothing: a partial list of ancestors could name the shell that launched pytest.
    """
    config = session.config
    if is_worker(config) or psutil is None:
        return []
    basetemp = get_basetemp(config)
    try:
        own = psutil.Process()
        ours = {p.pid: p for p in find_orphans(basetemp, own.pid, own.create_time(), None)} if basetemp else {}
        if mark[1]:
            exclude = collect_ancestor_pids(own.pid) | {own.pid, *ours}
            for proc in _newer_processes(own.create_time(), exclude):
                if _environment(proc).get(mark[0]) == mark[1] and not _is_worker_of(proc, own.pid):
                    ours[proc.pid] = proc
        _gone, alive = psutil.wait_procs(list(ours.values()), timeout=GRACE_S)
        tests = {proc.pid: _environment(proc).get("PYTEST_CURRENT_TEST", "a test") for proc in alive}
        ending.update(tests)
        ended = reap_processes(alive)
    except (psutil.Error, OSError):
        return []
    finally:
        ending.clear()
    lines = [f"{tests[pid]} left a process running: pid={pid} {' '.join(argv)[:200]}" for pid, argv in ended]
    for line in lines:
        print(f"[orphan-reaper] {line}", file=sys.stderr)
    return lines


def reap_processes(procs: Sequence["psutil.Process"]) -> List[Tuple[int, List[str]]]:
    """Terminate-then-kill `procs`; return only those confirmed gone.

    A process whose terminate/kill was refused (AccessDenied) and that is still
    alive after the kill wait is omitted, so the caller never reports a reap
    that did not happen."""
    if psutil is None:
        return []
    procs = list(procs)
    argvs: dict = {}
    for proc in procs:
        try:
            argvs[proc.pid] = proc.cmdline()
        except psutil.Error:
            argvs[proc.pid] = []
        try:
            proc.terminate()
        except psutil.Error:
            pass
    gone, alive = psutil.wait_procs(procs, timeout=1)
    if alive:
        for proc in alive:
            try:
                proc.kill()
            except psutil.Error:
                pass
        killed, _survivors = psutil.wait_procs(alive, timeout=1)
        gone = list(gone) + list(killed)
    return [(proc.pid, argvs[proc.pid]) for proc in gone]
