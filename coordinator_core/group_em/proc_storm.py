"""Windows process-storm sampler for the group-em watch: what short-lived processes cost in one window.

One `NtQuerySystemInformation` read per poll; each new process is opened once and its handle kept, so
its final CPU time is readable after it exits. Spawns nothing.
"""

from __future__ import annotations

import os
import re
import struct
import time
from typing import Callable, Optional

from coordinator_core.group_em import box_load

_IS_WINDOWS = os.name == "nt"
_KINDS_MAX = 5
_FILETIME_EPOCH_OFFSET = 116444736000000000
_TICKS_PER_S = 1e7
# SYSTEM_PROCESS_INFORMATION (x64): next 0; create 32, user 40, kernel 48; image 56; pid 80, ppid 88.
_SPI = struct.Struct("<I28xqqqHHxxxxQ8xQQ")
_STATUS_INFO_LENGTH_MISMATCH = 0xC0000004
_SC_MANAGER_ENUMERATE_SERVICE = 0x4
_SC_ENUM_PROCESS_INFO = 0
_SERVICE_WIN32 = 0x30
_SERVICE_STATE_ALL = 0x3
_ERROR_MORE_DATA = 234
_GIT_VALUE_OPTIONS = ("-c", "-C", "--git-dir", "--work-tree", "--namespace")
_GIT_SUBCOMMAND = re.compile(r"^[a-z][a-z0-9-]*$")
_SCRIPT_SUFFIXES = (".py", ".pyw", ".js", ".mjs", ".cjs", ".ts", ".sh", ".ps1", ".cmd", ".bat")
_PYTHON = re.compile(r"^(python[\d.]*w?|py)$")
_SHELLS = ("bash", "sh")
_POWERSHELLS = ("pwsh", "powershell")
_LAUNCHERS = ("node", "hook-run", "cmd", *_SHELLS, *_POWERSHELLS)
#: Options whose value is the next argument, by launcher family.
_VALUE_OPTIONS = {
    "python": ("-W", "-X"),
    "node": ("-r", "--require", "--import", "--loader", "--experimental-loader", "--title"),
    "bash": ("-o", "-O", "--rcfile", "--init-file"),
    "pwsh": ("-executionpolicy", "-ep", "-ex", "-windowstyle", "-w", "-workingdirectory", "-wd",
             "-inputformat", "-outputformat", "-configurationname", "-version", "-v"),
}
_ARG = re.compile(r'(?:"[^"]*"|[^\s"])+')
_MODULE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*$")
_CHAIN_DEPTH = 6
_EXITED = "(exited)"


def _parse_table(buf, base: int, names: dict) -> list:
    """Rows `(pid, ppid, create_s, cpu_s, image)` from a SystemProcessInformation buffer at `base`.

    `names` caches `(cpu ticks, row)` by `(pid, create ticks)` across polls.
    """
    view = memoryview(buf).cast("B")
    size = len(view)
    rows = []
    off = 0
    while off + _SPI.size <= size:
        nxt, create, user, kernel, name_len, _max, name_ptr, pid, ppid = _SPI.unpack_from(view, off)
        key = (pid, create)
        ticks = user + kernel
        held = names.get(key)
        if held is None:
            image = ""
            start = name_ptr - base
            if name_ptr and name_len and 0 <= start and start + name_len <= size:
                image = bytes(view[start : start + name_len]).decode("utf-16-le", "replace")
            create_s = (create - _FILETIME_EPOCH_OFFSET) / _TICKS_PER_S if create else 0.0
            held = names[key] = (ticks, (pid, ppid, create_s, ticks / _TICKS_PER_S, image))
        elif held[0] != ticks or held[1][1] != ppid:
            _pid, _ppid, create_s, _cpu, image = held[1]
            held = names[key] = (ticks, (pid, ppid, create_s, ticks / _TICKS_PER_S, image))
        rows.append(held[1])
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

    def service_pids() -> dict:
        class _ServiceStatus(ctypes.Structure):
            _fields_ = [
                ("name", ctypes.c_wchar_p), ("display", ctypes.c_wchar_p), ("type", wintypes.DWORD),
                ("state", wintypes.DWORD), ("controls", wintypes.DWORD), ("win32_exit", wintypes.DWORD),
                ("service_exit", wintypes.DWORD), ("checkpoint", wintypes.DWORD), ("wait_hint", wintypes.DWORD),
                ("pid", wintypes.DWORD), ("flags", wintypes.DWORD)]

        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        advapi32.OpenSCManagerW.restype = ctypes.c_void_p
        advapi32.OpenSCManagerW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p, wintypes.DWORD]
        advapi32.CloseServiceHandle.argtypes = [ctypes.c_void_p]
        advapi32.EnumServicesStatusExW.argtypes = [
            ctypes.c_void_p, ctypes.c_int, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD),
            ctypes.c_wchar_p]
        manager = advapi32.OpenSCManagerW(None, None, _SC_MANAGER_ENUMERATE_SERVICE)
        if not manager:
            raise OSError("OpenSCManagerW failed")
        try:
            buf = ctypes.create_string_buffer(1 << 18)
            needed, count, resume = wintypes.DWORD(), wintypes.DWORD(), wintypes.DWORD()
            found: dict = {}
            while True:
                done = advapi32.EnumServicesStatusExW(
                    manager, _SC_ENUM_PROCESS_INFO, _SERVICE_WIN32, _SERVICE_STATE_ALL, buf, len(buf),
                    ctypes.byref(needed), ctypes.byref(count), ctypes.byref(resume), None)
                if not done and (ctypes.get_last_error() != _ERROR_MORE_DATA or not count.value):
                    raise OSError("EnumServicesStatusExW failed")
                for entry in (_ServiceStatus * count.value).from_buffer(buf):
                    found[entry.name] = entry.pid
                if done:
                    break
        finally:
            advapi32.CloseServiceHandle(manager)
        hosted: dict = {}
        for pid in found.values():
            if pid:
                hosted[pid] = hosted.get(pid, 0) + 1
        return {name: (pid, hosted.get(pid, 0)) for name, pid in found.items()}

    return {
        "table": table,
        "service_pids": service_pids,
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


def _inline_code(family: str, option: str) -> bool:
    """True for a combined or abbreviated spelling after which the arguments are code, not a script."""
    if family == "pwsh":
        return option.startswith("-com")
    if option.startswith(("--", "-W", "-X", "-O", "-o")) or not option.startswith("-"):
        return False
    letters = {"bash": "cs", "python": "cm"}.get(family, "")
    return any(letter in option[1:] for letter in letters)


def _script(program: str, args: list) -> Optional[str]:
    """The argument in `program`'s script position, or None; only interpreters and launchers have one.

    `program` is the lower-cased image name without `.exe`.
    """
    if _PYTHON.match(program):
        family, ends = "python", ("-c", "-m", "-")
    elif program in _SHELLS:
        family, ends = "bash", ("-c", "-s")
    elif program in _POWERSHELLS:
        family, ends = "pwsh", ("-c", "-command", "-commandwithargs", "-cwa", "-encodedcommand", "-enc", "-e")
    elif program in _LAUNCHERS:
        family, ends = program, ("-e", "-p", "--eval", "--print", "-") if program == "node" else ()
    else:
        return None
    rest = iter(args)
    for arg in rest:
        option = arg.lower() if family in ("pwsh", "cmd") else arg
        if family == "cmd":
            if option in ("/c", "/k"):
                return next(rest, None)
            if not option.startswith("/"):
                return None
        elif family == "pwsh" and option in ("-file", "-f"):
            return next(rest, None)
        elif option in ends or _inline_code(family, option):
            return None
        elif option in _VALUE_OPTIONS.get(family, ()):
            next(rest, None)
        elif not arg.startswith("-"):
            return arg
    return None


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
    base = _basename(_script(name.lower().removesuffix(".exe"), args) or "")
    # Whitespace or a shell operator marks a command string (`cmd /c echo>x.cmd`), not a script.
    if base.lower().endswith(_SCRIPT_SUFFIXES) and not any(c.isspace() or c in "<>|&" for c in base):
        return f"{name} {base}"
    return name


def _label(image: str, cmdline: Optional[str]) -> str:
    """An ancestor's name: `<image> -m <module>` for a Python run of a plain module, else its kind."""
    if image.lower().startswith("python"):
        args = iter([a.strip('"') for a in _ARG.findall(cmdline or "")][1:])
        for arg in args:
            if arg == "-m":
                module = next(args, "")
                if _MODULE.match(module):
                    return f"{image} -m {module}"
                break
            if arg in ("-W", "-X"):
                next(args, None)
            elif arg == "-" or _inline_code("python", arg) or not arg.startswith("-"):
                break  # what follows belongs to the script, not the interpreter
    return _kind(image, cmdline)


def _listed_services(r: dict) -> Optional[dict]:
    try:
        return {name.lower(): held for name, held in r["service_pids"]().items()}
    except Exception:
        return None


def _service_pid(name: str, before: Optional[dict], after: Optional[dict]) -> tuple:
    if before is None or after is None:
        return None, "the service list could not be read"
    ends = [listing.get(name.lower(), (0, 0)) for listing in (before, after)]
    (pid0, _), (pid1, _) = ends
    if not pid0 and not pid1:
        return None, "the service is not running"
    if pid0 != pid1:
        return None, "its pid changed during the window"
    if any(hosted > 1 for _pid, hosted in ends):
        return None, "its process also hosts other services"
    return pid0, None


def _service_rows(procs: list, before: Optional[dict], after: Optional[dict]) -> dict:
    def row(match: Callable[[int, str], bool], missing: Optional[Callable[[int, str], bool]] = None) -> dict:
        if not any((missing or match)(pid, image) for pid, image, _cpu in procs):
            return {"unmeasured": "no process with that image was seen"}
        return {"cpu_s": round(sum(cpu for pid, image, cpu in procs if match(pid, image)), 3)}

    def image_row(name: str) -> dict:
        return row(lambda _pid, image: image == name)

    inventory, inventory_why = _service_pid("InventorySvc", before, after)
    wmi, wmi_why = _service_pid("Winmgmt", before, after)
    return {
        "Defender": image_row("msmpeng.exe"),
        "InventorySvc": {"unmeasured": inventory_why} if inventory_why else row(lambda pid, _image: pid == inventory),
        "WMI": {"unmeasured": wmi_why} if wmi_why else row(
            lambda pid, image: pid == wmi or image == "wmiprvse.exe", lambda pid, _image: pid == wmi),
        "System": row(lambda pid, _image: pid == 4),
        "csrss": image_row("csrss.exe"),
    }


def _sample(
    window_s: float, poll_s: float, cpu_budget_s: float, r: dict, seen: Optional[list],
    kinds_max: Optional[int], short_s: float, chains: Optional[Callable[[str], bool]], services: bool,
) -> dict:
    cpu0 = r["thread_clock"]()
    handles: list = []
    new: dict = {}  # (pid, create_s) -> {"pid", "handle", "kind", "image", "cpu", "first", "last"}
    base: dict = {}  # (pid, create_s) -> [first cpu_s, last cpu_s]
    images: dict = {}
    parents: dict = {}  # pid -> (create_s, ppid, image), latest holder of the pid
    labels: dict = {}  # (pid, create_s) -> ancestor name; only filled when `chains` is set
    lineages: dict = {}  # (kind, chain) -> count
    try:
        services_before = _listed_services(r) if services else None
        t0 = r["clock"]()
        sys0 = r["system_times"]()
        for pid, ppid, create, cpu, image in r["table"]():
            if pid:
                base[(pid, create)] = [cpu, cpu]
                images[(pid, create)] = image
                parents[pid] = (create, ppid, image)

        def open_read(pid: int, create: float) -> tuple:
            """`(handle, command line)` of the process `(pid, create)`; `(None, None)` if it is not there."""
            handle = r["open"](pid)
            if handle is None:
                return None, None
            handles.append(handle)
            opened = r["times"](handle)
            if opened is None or abs(opened[0] - create) > 0.001:
                return None, None  # the pid was reused before the open
            return handle, r["cmdline"](handle)

        def ancestors(create: float, ppid: int) -> tuple:
            """Names of the processes above a child born at `create`, nearest first."""
            chain: list = []
            while ppid and len(chain) < _CHAIN_DEPTH:
                held = parents.get(ppid)
                if held is None or held[0] > create:
                    chain.append(_EXITED)
                    break
                create, up, image = held
                key = (ppid, create)
                if key not in labels:
                    labels[key] = _label(image, open_read(ppid, create)[1])
                chain.append(labels[key])
                ppid = up
            return tuple(chain)

        def poll() -> set:
            present = set()
            born = []
            now = r["clock"]()
            for pid, ppid, create, cpu, image in r["table"]():
                if not pid:
                    continue
                key = (pid, create)
                present.add(key)
                parents[pid] = (create, ppid, image)
                if key in base:
                    base[key][1] = cpu
                    continue
                entry = new.get(key)
                if entry is not None:
                    entry["cpu"] = cpu
                    entry["last"] = now
                    continue
                born.append((key, ppid, cpu, image))
            for key, ppid, cpu, image in born:
                pid, create = key
                if seen is not None:
                    seen.append(key)
                handle, line = open_read(pid, create)
                if chains is not None:
                    labels[key] = _label(image, line)
                new[key] = {
                    "pid": pid, "handle": handle, "kind": _kind(image, line), "image": image, "cpu": cpu,
                    "first": now, "last": now}
            # A second pass: a parent born in the same poll must be named before its child looks it up.
            if chains is not None:
                for key, ppid, _cpu, _image in born:
                    kind = new[key]["kind"]
                    if chains(kind):
                        lineage = (kind, ancestors(key[1], ppid))
                        lineages[lineage] = lineages.get(lineage, 0) + 1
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
        short_lived_starts = 0
        for key, entry in new.items():
            final = r["times"](entry["handle"]) if entry["handle"] is not None else None
            if final is None:
                ended = key not in present
                life = entry["last"] - entry["first"]  # unopenable: only the observed span is known
            else:
                ended = final[1] != 0
                life = final[1] - final[0]
                entry["cpu"] = final[2]
            observed += entry["cpu"]
            if ended and life <= short_s:
                short_lived += entry["cpu"]
                short_lived_starts += 1
        service_rows = None
        if services:
            procs = [(key[0], images[key].lower(), max(0.0, last - first)) for key, (first, last) in base.items()]
            procs += [(key[0], entry["image"].lower(), entry["cpu"]) for key, entry in new.items()]
            service_rows = _service_rows(procs, services_before, _listed_services(r))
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
        for pid, (create, ppid, _image) in parents.items()
        if ppid not in parents or parents[ppid][0] <= create
    }
    groups: dict = {}
    for proc in box_load.attribute(list(new.values()), ppid_map, r["sessions"]()):
        group = groups.setdefault((proc["kind"], proc["session"], proc["repo"]), [0, 0.0])
        group[0] += 1
        group[1] += proc["cpu"]
    top = sorted(groups.items(), key=lambda g: (g[1][1], g[1][0]), reverse=True)[:kinds_max]
    kinds = [
        {"kind": kind, "count": count, "cpu_pct": pct(cpu), "session": session, "repo": repo}
        for (kind, session, repo), (count, cpu) in top
    ]
    out = {
        "window_s": round(window, 2),
        "polls": polls,
        "starts": len(new),
        "starts_per_s": round(len(new) / window, 1),
        "short_lived_pct": pct(short_lived),
        "short_lived_starts": short_lived_starts,
        "busy_pct": pct(busy),
        "kernel_pct": pct(kernel),
        "unattributed_pct": pct(max(0.0, busy - observed)),
        "probe_cpu_s": round(r["thread_clock"]() - cpu0, 3),
        "kinds": kinds,
    }
    if chains is not None:
        out["chains"] = [
            {"kind": kind, "chain": list(chain), "count": count}
            for (kind, chain), count in sorted(lineages.items(), key=lambda row: row[1], reverse=True)
        ]
    if service_rows is not None:
        out["services"] = service_rows
    return out


def live_pids() -> set:
    """Pids running now; Windows only, raises on failure."""
    return {row[0] for row in _windows_readers()["table"]()}


def sample(
    window_s: float = 3.0,
    poll_s: float = 0.05,
    cpu_budget_s: float = 0.4,
    *,
    readers: Optional[dict] = None,
    seen: Optional[list] = None,
    kinds_max: Optional[int] = _KINDS_MAX,
    short_s: float = 3.0,
    chains: Optional[Callable[[str], bool]] = None,
    services: bool = False,
) -> Optional[dict]:
    """Watch process starts for `window_s` and report what they cost; None off Windows or on failure.

    Returns `{"window_s", "polls", "starts", "starts_per_s", "short_lived_pct", "short_lived_starts",
    "busy_pct", "kernel_pct", "unattributed_pct", "probe_cpu_s",
    "kinds": [{"kind", "count", "cpu_pct", "session", "repo"}]}`. `kinds` holds the `kinds_max`
    costliest groups, all of them when None. A process is short-lived when it has ended and its
    exit minus create (its observed span when it could not be opened) is at most `short_s`.
    Percentages are shares of the whole box (cores x window). `starts` is a lower bound: a process
    living between two polls is missed. Polling stops early once it has used `cpu_budget_s` of
    thread CPU, and `window_s` in the result is the elapsed time. `seen`, when a list, receives
    `(pid, create time in epoch seconds)` for each new process.

    `chains`, when set, is a predicate over kind names and adds `"chains": [{"kind", "chain", "count"}]`
    to the result: for each new process of a matching kind, up to 6 ancestor names nearest first,
    `(exited)` where an ancestor was never seen or its pid was reused. Names only, no command line.

    `services=True` adds `"services": {name: {"cpu_s": x} | {"unmeasured": reason}}` for Defender
    (`MsMpEng.exe`), InventorySvc (its hosting process), WMI (the Winmgmt process plus `WmiPrvSE.exe`),
    System (pid 4) and csrss. `cpu_s` is CPU seconds used in the window, ended processes included.
    A service is unmeasured when the service list cannot be read, it is not running, its process
    hosts other services, its pid changed during the window, or no such process was seen.

    `readers` overrides any of: `table() -> [(pid, ppid, create_s, cpu_s, image)]`,
    `open(pid) -> handle|None`, `times(handle) -> (create_s, exit_s or 0, cpu_s)|None`,
    `cmdline(handle)`, `close(handle)`, `system_times() -> (idle, kernel, user)` in 100 ns ticks
    with kernel including idle, `sessions()`, `cores()`, `clock()`, `thread_clock()`, `sleep(s)`,
    `service_pids() -> {service name: (pid or 0, services in that process)}` (called only when
    `services` is set).
    Never raises.
    """
    if readers is None and not _IS_WINDOWS:
        return None
    try:
        merged = _windows_readers() if _IS_WINDOWS else {}
        merged.update(readers or {})
        return _sample(window_s, poll_s, cpu_budget_s, merged, seen, kinds_max, short_s, chains, services)
    except Exception:
        return None
