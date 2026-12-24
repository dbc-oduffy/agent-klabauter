#!/usr/bin/env python3
"""Read-only audit of the Unimatrix sessions registry: proxy/transport records of gone peers, held faces, routers, idle CPU.

Prints one JSON object. Never writes, kills or prunes anything.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

BIN_DIR = Path(__file__).resolve().parent
if str(BIN_DIR) not in sys.path:
    sys.path.insert(0, str(BIN_DIR))

from _unimatrix import proc as _proc  # noqa: E402
from _unimatrix import paths as _paths  # noqa: E402
from _unimatrix import session_role as _session_role  # noqa: E402

ROUTER_SCRIPT = "unimatrix-peer-router.py"
ROUTER_SUBCOMMANDS = ("face", "send", "discovery-stats")
ROUTER_VENDORS = ("agy", "mistral", "transport", "grok", "codex")
TAGGED_ENTRY = re.compile(r"^(\d+)\.[0-9a-f]{16}\.json$")


def _no_window() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0)


def sessions_dir() -> Path:
    """The registry directory the roster reads."""
    return _paths.sessions_dir()


def _run(argv) -> str:
    try:
        out = subprocess.run(argv, capture_output=True, text=True, timeout=30, creationflags=_no_window())
    except (OSError, subprocess.SubprocessError):
        return ""
    return out.stdout


def _win_process_table() -> list:
    """[(pid, command line)] for python processes via a Toolhelp snapshot and the argv reader in _unimatrix.proc."""
    import ctypes
    from ctypes import wintypes

    class Entry(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_void_p),
            ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wintypes.DWORD), ("szExeFile", ctypes.c_wchar * 260),
        ]

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    for fn in (k32.Process32FirstW, k32.Process32NextW):
        fn.argtypes = [wintypes.HANDLE, ctypes.POINTER(Entry)]
        fn.restype = wintypes.BOOL
    snap = k32.CreateToolhelp32Snapshot(0x2, 0)
    if snap in (None, wintypes.HANDLE(-1).value):
        return []
    table = []
    try:
        entry = Entry()
        entry.dwSize = ctypes.sizeof(Entry)
        ok = k32.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            if "python" in entry.szExeFile.lower():
                argv = _proc._process_argv(entry.th32ProcessID)
                if argv:
                    table.append((entry.th32ProcessID, " ".join(argv)))
            ok = k32.Process32NextW(snap, ctypes.byref(entry))
    finally:
        k32.CloseHandle(snap)
    return table


def _win_cpu_seconds(pid) -> float | None:
    """Kernel plus user CPU seconds of `pid` from GetProcessTimes."""
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.windll.kernel32
    k32.OpenProcess.restype = wintypes.HANDLE
    handle = k32.OpenProcess(0x1000, False, int(pid))
    if not handle:
        return None
    times = [wintypes.FILETIME() for _ in range(4)]
    ok = k32.GetProcessTimes(handle, *[ctypes.byref(t) for t in times])
    k32.CloseHandle(handle)
    if not ok:
        return None
    return sum(((t.dwHighDateTime << 32) | t.dwLowDateTime) for t in times[2:]) / 1e7


def _process_table() -> list:
    """[(pid, command line)] for every process the platform lists."""
    if sys.platform == "win32":
        return _win_process_table()
    table = []
    for line in _run(["ps", "-axo", "pid=,command="]).splitlines():
        head, _, rest = line.strip().partition(" ")
        if head.isdigit():
            table.append((int(head), rest.strip()))
    return table


def _option(argv, flag) -> str | None:
    for i, token in enumerate(argv):
        if token == flag and i + 1 < len(argv):
            return argv[i + 1]
        if token.startswith(flag + "="):
            return token.split("=", 1)[1]
    return None


def parse_router_argv(argv) -> dict | None:
    """The router serve invocation in `argv` as {state_dir, sessions_dir}, or None when it is not a serving router."""
    index = next((i for i, t in enumerate(argv) if os.path.basename(t.replace("\\", "/")) == ROUTER_SCRIPT), None)
    if index is None or index > 2:
        return None
    if index and "python" not in os.path.basename(argv[0].replace("\\", "/")).lower():
        return None
    rest = argv[index + 1:]
    if (rest and rest[0] in ROUTER_SUBCOMMANDS) or "--restart" in rest or "-h" in rest or "--help" in rest:
        return None
    return {"state_dir": _option(rest, "--state-dir"), "sessions_dir": _option(rest, "--sessions-dir")}


def find_routers(table=None, argv_fn=None) -> list:
    """Processes that run the peer router in serve mode: [{pid, state_dir, sessions_dir, cmdline}]."""
    routers = []
    for pid, cmdline in (_process_table() if table is None else table):
        if ROUTER_SCRIPT not in cmdline or pid == os.getpid():
            continue
        argv = (argv_fn or _proc._process_argv)(pid)
        if not argv:
            try:
                argv = shlex.split(cmdline, posix=sys.platform != "win32")
            except ValueError:
                argv = cmdline.split()
        parsed = parse_router_argv(argv)
        if parsed is not None:
            routers.append({"pid": pid, **parsed, "cmdline": cmdline})
    return routers


def _cpu_text_seconds(text: str) -> float | None:
    """Seconds from ps cputime ([dd-]hh:mm:ss or mm:ss.ss); None when unparseable."""
    text = text.strip()
    days = 0
    if "-" in text:
        d, _, text = text.partition("-")
        if not d.isdigit():
            return None
        days = int(d)
    try:
        total = 0.0
        for part in text.split(":"):
            total = total * 60 + float(part)
    except ValueError:
        return None
    return days * 86400 + total


def cpu_seconds_many(pids) -> dict:
    """{pid: cumulative CPU seconds, or None when unreadable} for every pid asked; at most one process start."""
    if sys.platform == "win32":
        return {pid: _win_cpu_seconds(pid) for pid in pids}
    found = dict.fromkeys(pids)
    if not found:
        return found
    listing = _run(["ps", "-o", "pid=,time=", "-p", ",".join(str(int(pid)) for pid in found)])
    for line in listing.splitlines():
        head, _, rest = line.strip().partition(" ")
        if head.isdigit() and int(head) in found:
            found[int(head)] = _cpu_text_seconds(rest)
    return found


def _int(value) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def owner_router_pid(name, rec, router_pids) -> int | None:
    """The router pid that wrote `rec`, or None when the record is not router-written."""
    if not isinstance(rec, dict) or not rec.get("peerProtocol"):
        return None
    stamped = _int(rec.get("unimatrixRouterPid"))
    if stamped:
        return stamped
    pid = _int(rec.get("pid"))
    if pid and (pid in router_pids or TAGGED_ENTRY.match(name)):
        return pid
    if pid and rec.get("vendor") in ROUTER_VENDORS and not rec.get("farPid"):
        return pid
    return None


def is_transport_record(rec) -> bool:
    return rec.get("vendor") == "transport" or str(rec.get("name", "")).startswith("unimatrix-transport-")


def peer_gone(name, rec, router_pids, *, pid_alive_fn=None, proc_start_fn=None, exists_fn=None) -> bool | None:
    """True on a positive death witness for the record's actual peer, None when nothing is witnessed either way.

    Witnesses: the owning router pid is gone or is a different process (orphan); a grok hostPid with matching
    hostProcStart is gone; the face's local socket path no longer exists. No recency window is consulted.
    Owner detection here (`owner_router_pid`) is a wider heuristic than `_unimatrix.registry_liveness.router_owned`
    that the pruner uses, so counts here can exceed what the router actually prunes.
    """
    owner = owner_router_pid(name, rec, router_pids)
    if owner is None:
        return None
    exists = exists_fn or os.path.exists
    start = rec.get("unimatrixRouterStart") or rec.get("procStart")
    if owner not in router_pids:
        if _proc.holder_proven_dead({"pid": owner, "procStart": start}, pid_alive_fn, proc_start_fn):
            return True
    host = _int(rec.get("hostPid"))
    if host and _proc.holder_proven_dead({"pid": host, "procStart": rec.get("hostProcStart")}, pid_alive_fn, proc_start_fn):
        return True
    endpoint = rec.get("messagingSocketPath")
    if (sys.platform != "win32" and isinstance(endpoint, str) and endpoint.startswith("/") and not exists(endpoint)):
        return True
    return None


def audit_records(directory, router_pids, **fns) -> dict:
    """Count the registry records under `directory` against the live router pids."""
    counts = {"total_records": 0, "session_records": 0, "proxy_records": 0, "transport_records": 0,
              "gone_peer_proxy_records": 0, "gone_peer_transport_records": 0, "unverified_peer_records": 0,
              "delivered_faces_held": 0, "records_by_owner_pid": {}, "unparseable_records": 0}
    for path in sorted(Path(directory).glob("*.json")):
        counts["total_records"] += 1
        try:
            rec = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            counts["unparseable_records"] += 1
            continue
        owner = owner_router_pid(path.name, rec, router_pids)
        if owner is None:
            counts["session_records"] += 1
            continue
        counts["proxy_records"] += 1
        key = str(owner)
        counts["records_by_owner_pid"][key] = counts["records_by_owner_pid"].get(key, 0) + 1
        transport = is_transport_record(rec)
        counts["transport_records"] += transport
        verdict = peer_gone(path.name, rec, router_pids, **fns)
        if verdict:
            counts["gone_peer_transport_records" if transport else "gone_peer_proxy_records"] += 1
        else:
            counts["unverified_peer_records"] += 1
            counts["delivered_faces_held"] += transport
    return counts


def sample_cpu(pids, seconds: float) -> dict:
    """CPU cores each pid used over `seconds` of wall time (CPU-time delta / wall)."""
    before = cpu_seconds_many(pids)
    start = time.monotonic()
    time.sleep(max(seconds, 0))
    wall = time.monotonic() - start
    after = cpu_seconds_many(pids)
    return {pid: (round((after[pid] - before[pid]) / wall, 4)
                  if before[pid] is not None and after[pid] is not None and wall > 0 else None) for pid in pids}


CHILD_MARKS = _session_role.WORKER_MARKS
HOLDER_GONE_LINE = re.compile(r"^\S+\s+holder-gone\s+(\S+)")


def peers_file() -> Path:
    """The peers.json the router reads, under the settings home."""
    return _paths.state_dir() / "peers.json"


def router_log_path() -> Path:
    """The router log under the settings home's unimatrix state directory."""
    return _paths.state_dir() / "unimatrix-peer-router.log"


def audit_peer_roles(path) -> dict:
    """Count peers.json rows that are not EMs: a role other than "em", or no role plus a child mark. Role-less rows without a child mark are counted apart."""
    out = {"peer_rows": 0, "non_em_rows": 0, "non_em_names": [], "roleless_rows": 0}
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return out
    rows = data.get("peers") if isinstance(data, dict) else data
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        out["peer_rows"] += 1
        role = row.get("role")
        child = any(row.get(k) for k in CHILD_MARKS)
        if role is None:
            out["roleless_rows"] += 1
        if (role is not None and role != "em") or (role is None and child):
            out["non_em_rows"] += 1
            out["non_em_names"].append(str(row.get("name", "")))
    return out


def audit_holder_flips(path) -> dict:
    """holder-gone lines per face name in the router log; a missing log counts zero."""
    flips: dict = {}
    try:
        with open(path, encoding="utf-8", errors="replace") as stream:
            for line in stream:
                m = HOLDER_GONE_LINE.match(line)
                if m:
                    flips[m.group(1)] = flips.get(m.group(1), 0) + 1
    except OSError:
        pass
    return {"holder_flips": flips, "holder_flips_total": sum(flips.values())}


def run_audit(directory=None, sample_seconds: float = 30.0, peers_path=None, log_path=None) -> dict:
    """The full audit result as a JSON-ready dict."""
    directory = Path(directory) if directory else sessions_dir()
    routers = find_routers()
    pids = [r["pid"] for r in routers]
    counts = audit_records(directory, set(pids))
    cpu = sample_cpu(pids, sample_seconds) if pids else {}
    for r in routers:
        r["idle_cpu_cores"] = cpu.get(r["pid"])
        r["records_owned"] = counts["records_by_owner_pid"].get(str(r["pid"]), 0)
    known = [v for v in cpu.values() if v is not None]
    return {"sessions_dir": str(directory), **counts, "router_processes": len(routers), "router_pids": pids,
            "routers": routers, "router_idle_cpu_cores": round(sum(known), 4) if known else None,
            "sample_seconds": sample_seconds,
            **audit_peer_roles(peers_path or peers_file()), **audit_holder_flips(log_path or router_log_path())}


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--sample-seconds", type=float, default=30.0, help="wall seconds over which router CPU is sampled")
    p.add_argument("--sessions-dir", default=None, help="registry directory (default: the roster's)")
    p.add_argument("--peers-file", default=None, help="peers.json (default: under the settings home)")
    p.add_argument("--router-log", default=None, help="router log (default: under the settings home)")
    a = p.parse_args(argv)
    print(json.dumps(run_audit(a.sessions_dir, a.sample_seconds, a.peers_file, a.router_log), sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
