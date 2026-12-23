"""Windows process-storm sampler for the group-em watch: what short-lived processes cost in one window.

One `NtQuerySystemInformation` read per poll; each new process is opened once and its handle kept, so
its final CPU time is readable after it exits. Spawns nothing.
"""

from __future__ import annotations

import os
import re
import struct
import time
from typing import Optional

from coordinator_core.group_em import box_load

_IS_WINDOWS = os.name == "nt"
_KINDS_MAX = 5
_FILETIME_EPOCH_OFFSET = 116444736000000000
_TICKS_PER_S = 1e7
# SYSTEM_PROCESS_INFORMATION (x64): next 0; create 32, user 40, kernel 48; image 56; pid 80, ppid 88.
_SPI = struct.Struct("<I28xqqqHHxxxxQ8xQQ")
_STATUS_INFO_LENGTH_MISMATCH = 0xC0000004
_GIT_VALUE_OPTIONS = ("-c", "-C", "--git-dir", "--work-tree", "--namespace")
_GIT_SUBCOMMAND = re.compile(r"^[a-z][a-z0-9-]*$")
_SCRIPT_SUFFIXES = (".py", ".pyw", ".js", ".mjs", ".cjs", ".ts", ".sh", ".ps1", ".cmd", ".bat")
_ARG = re.compile(r'(?:"[^"]*"|[^\s"])+')


def _parse_table(buf, base: int, names: dict) -> list:
    """Rows `(pid, ppid, create_s, cpu_s, image)` from a SystemProcessInformation buffer at `base`.

    `names` caches the decoded image name by `(pid, create ticks)` across polls.
    """
    view = memoryview(buf).cast("B")
    size = len(view)
    rows = []
    off = 0
    while off + _SPI.size <= size:
        nxt, create, user, kernel, name_len, _max, name_ptr, pid, ppid = _SPI.unpack_from(view, off)
        image = names.get((pid, create))
        if image is None:
            image = ""
            start = name_ptr - base
            if name_ptr and name_len and 0 <= start and start + name_len <= size:
                image = bytes(view[start : start + name_len]).decode("utf-16-le", "replace")
            names[(pid, create)] = image
        create_s = (create - _FILETIME_EPOCH_OFFSET) / _TICKS_PER_S if create else 0.0
        rows.append((pid, ppid, create_s, (user + kernel) / _TICKS_PER_S, image))
        if nxt == 0:
            break
        off += nxt
    return rows


def _windows_readers() -> dict:
    """The ctypes-backed `readers` of `sample`. Windows x64 only; raises OSError elsewhere."""
    import ctypes
    from ctypes import wintypes

    if struct.calcsize("P") != 8:
        raise OSError("proc_storm requires a 64-bit interpreter")

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    ntdll = ctypes.WinDLL("ntdll")
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.GetProcessTimes.argtypes = [ctypes.c_void_p] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    ntdll.NtQuerySystemInformation.restype = ctypes.c_long
    ntdll.NtQuerySystemInformation.argtypes = [
        ctypes.c_ulong, ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong)]
    ntdll.NtQueryInformationProcess.restype = ctypes.c_long
    ntdll.NtQueryInformationProcess.argtypes = [
        ctypes.c_void_p, ctypes.c_ulong, ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong)]

    class _UnicodeString(ctypes.Structure):
        _fields_ = [("Length", ctypes.c_ushort), ("MaximumLength", ctypes.c_ushort), ("Buffer", ctypes.c_void_p)]

    state = {"buf": ctypes.create_string_buffer(1 << 20)}
    names: dict = {}

    def table() -> list:
        for _ in range(8):
            buf = state["buf"]
            needed = ctypes.c_ulong()
            status = ntdll.NtQuerySystemInformation(5, buf, len(buf), ctypes.byref(needed)) & 0xFFFFFFFF
            if status == 0:
                return _parse_table(buf, ctypes.addressof(buf), names)
            if status != _STATUS_INFO_LENGTH_MISMATCH:
                break
            state["buf"] = ctypes.create_string_buffer(max(needed.value, len(buf)) * 2)
        raise OSError("NtQuerySystemInformation failed")

    def open_process(pid: int) -> Optional[int]:
        return kernel32.OpenProcess(0x1000, 0, pid) or None  # PROCESS_QUERY_LIMITED_INFORMATION

    def times(handle) -> Optional[tuple]:
        created, exited, kernel, user = (wintypes.FILETIME() for _ in range(4))
        if not kernel32.GetProcessTimes(handle, created, exited, kernel, user):
            return None
        create, exit_, ktime, utime = (
            (f.dwHighDateTime << 32) | f.dwLowDateTime for f in (created, exited, kernel, user))
        return (
            (create - _FILETIME_EPOCH_OFFSET) / _TICKS_PER_S,
            (exit_ - _FILETIME_EPOCH_OFFSET) / _TICKS_PER_S if exit_ else 0.0,
            (ktime + utime) / _TICKS_PER_S,
        )

    def cmdline(handle) -> Optional[str]:
        size = 2048
        for _ in range(2):
            buf = ctypes.create_string_buffer(size)
            needed = ctypes.c_ulong()
            status = ntdll.NtQueryInformationProcess(handle, 60, buf, size, ctypes.byref(needed))
            if status == 0:
                text = ctypes.cast(buf, ctypes.POINTER(_UnicodeString)).contents
                return ctypes.wstring_at(text.Buffer, text.Length // 2) if text.Buffer else ""
            size = max(needed.value, size * 2)
        return None

    return {
        "table": table,
        "open": open_process,
        "times": times,
        "cmdline": cmdline,
        "close": kernel32.CloseHandle,
        "system_times": box_load._windows_system_times,
        "sessions": box_load.read_sessions,
        "cores": box_load.core_count,
        "clock": time.monotonic,
        "thread_clock": time.thread_time,
        "sleep": time.sleep,
    }


def _basename(arg: str) -> str:
    return arg.replace("\\", "/").rsplit("/", 1)[-1]


def _kind(image: str, cmdline: Optional[str]) -> str:
    """Image name plus the git subcommand or the script basename; never the command line itself."""
    name = image or "?"
    args = [a.strip('"') for a in _ARG.findall(cmdline or "")][1:]
    if name.lower() in ("git.exe", "git"):
        skip = False
        for arg in args:
            if skip:
                skip = False
            elif arg.startswith("-"):
                skip = arg in _GIT_VALUE_OPTIONS
            else:
                return f"{name} {arg}" if _GIT_SUBCOMMAND.match(arg) else name
        return name
    for arg in args:
        base = _basename(arg)
        # A base holding whitespace is a quoted command string (`cmd /c "... run.cmd"`), not a script.
        if base.lower().endswith(_SCRIPT_SUFFIXES) and not any(c.isspace() for c in base):
            return f"{name} {base}"
    return name


def _sample(window_s: float, poll_s: float, cpu_budget_s: float, r: dict, seen: Optional[list]) -> dict:
    cpu0 = r["thread_clock"]()
    handles: list = []
    new: dict = {}  # (pid, create_s) -> {"pid", "handle", "kind", "cpu"}
    base: dict = {}  # (pid, create_s) -> [first cpu_s, last cpu_s]
    parents: dict = {}  # pid -> (create_s, ppid), latest holder of the pid
    try:
        t0 = r["clock"]()
        sys0 = r["system_times"]()
        for pid, ppid, create, cpu, _image in r["table"]():
            if pid:
                base[(pid, create)] = [cpu, cpu]
                parents[pid] = (create, ppid)

        def poll() -> set:
            present = set()
            for pid, ppid, create, cpu, image in r["table"]():
                if not pid:
                    continue
                key = (pid, create)
                present.add(key)
                parents[pid] = (create, ppid)
                if key in base:
                    base[key][1] = cpu
                    continue
                entry = new.get(key)
                if entry is not None:
                    entry["cpu"] = cpu
                    continue
                if seen is not None:
                    seen.append(key)
                line = None
                handle = r["open"](pid)
                if handle is not None:
                    handles.append(handle)
                    opened = r["times"](handle)
                    if opened is None or abs(opened[0] - create) > 0.001:
                        handle = None  # the pid was reused before the open
                    else:
                        line = r["cmdline"](handle)
                new[key] = {"pid": pid, "handle": handle, "kind": _kind(image, line), "cpu": cpu}
            return present

        polls = 0
        cost = 0.0
        while True:
            elapsed = r["clock"]() - t0
            used = r["thread_clock"]() - cpu0
            # Two polls of headroom: this one and the final one.
            if elapsed >= window_s or used + 2 * cost >= cpu_budget_s:
                break
            delay = poll_s
            if used > cpu_budget_s * elapsed / window_s:
                delay = max(poll_s, used * window_s / cpu_budget_s - elapsed)
            r["sleep"](min(delay, window_s - elapsed))
            if r["clock"]() - t0 >= window_s:
                break
            before = r["thread_clock"]()
            poll()
            cost = r["thread_clock"]() - before
            polls += 1

        present = poll()
        polls += 1
        sys1 = r["system_times"]()
        window = max(r["clock"]() - t0, 1e-3)

        observed = sum(max(0.0, last - first) for first, last in base.values())
        short_lived = 0.0
        for key, entry in new.items():
            final = r["times"](entry["handle"]) if entry["handle"] is not None else None
            if final is None:
                ended = key not in present
            else:
                ended = final[1] != 0
                entry["cpu"] = final[2]
            observed += entry["cpu"]
            if ended:
                short_lived += entry["cpu"]
    finally:
        for handle in handles:
            try:
                r["close"](handle)
            except Exception:
                pass

    idle = sys1[0] - sys0[0]
    kernel = max(0.0, (sys1[1] - sys0[1] - idle) / _TICKS_PER_S)
    busy = max(0.0, (sys1[1] - sys0[1] + sys1[2] - sys0[2] - idle) / _TICKS_PER_S)
    capacity = r["cores"]() * window

    def pct(seconds: float) -> float:
        return round(100.0 * seconds / capacity, 1)

    ppid_map = {
        pid: ppid
        for pid, (create, ppid) in parents.items()
        if ppid not in parents or parents[ppid][0] <= create
    }
    groups: dict = {}
    for proc in box_load.attribute(list(new.values()), ppid_map, r["sessions"]()):
        group = groups.setdefault((proc["kind"], proc["session"], proc["repo"]), [0, 0.0])
        group[0] += 1
        group[1] += proc["cpu"]
    top = sorted(groups.items(), key=lambda g: (g[1][1], g[1][0]), reverse=True)[:_KINDS_MAX]
    kinds = [
        {"kind": kind, "count": count, "cpu_pct": pct(cpu), "session": session, "repo": repo}
        for (kind, session, repo), (count, cpu) in top
    ]
    return {
        "window_s": round(window, 2),
        "polls": polls,
        "starts": len(new),
        "starts_per_s": round(len(new) / window, 1),
        "short_lived_pct": pct(short_lived),
        "kernel_pct": pct(kernel),
        "unattributed_pct": pct(max(0.0, busy - observed)),
        "probe_cpu_s": round(r["thread_clock"]() - cpu0, 3),
        "kinds": kinds,
    }


def sample(
    window_s: float = 3.0,
    poll_s: float = 0.05,
    cpu_budget_s: float = 0.4,
    *,
    readers: Optional[dict] = None,
    seen: Optional[list] = None,
) -> Optional[dict]:
    """Watch process starts for `window_s` and report what they cost; None off Windows or on failure.

    Returns `{"window_s", "polls", "starts", "starts_per_s", "short_lived_pct", "kernel_pct",
    "unattributed_pct", "probe_cpu_s", "kinds": [{"kind", "count", "cpu_pct", "session", "repo"}]}`.
    Percentages are shares of the whole box (cores x window). `starts` is a lower bound: a process
    living between two polls is missed. Polling stops early once it has used `cpu_budget_s` of
    thread CPU, and `window_s` in the result is the elapsed time. `seen`, when a list, receives
    `(pid, create time in epoch seconds)` for each new process.

    `readers` overrides any of: `table() -> [(pid, ppid, create_s, cpu_s, image)]`,
    `open(pid) -> handle|None`, `times(handle) -> (create_s, exit_s or 0, cpu_s)|None`,
    `cmdline(handle)`, `close(handle)`, `system_times() -> (idle, kernel, user)` in 100 ns ticks
    with kernel including idle, `sessions()`, `cores()`, `clock()`, `thread_clock()`, `sleep(s)`.
    Never raises.
    """
    if readers is None and not _IS_WINDOWS:
        return None
    try:
        merged = _windows_readers() if _IS_WINDOWS else {}
        merged.update(readers or {})
        return _sample(window_s, poll_s, cpu_budget_s, merged, seen)
    except Exception:
        return None
