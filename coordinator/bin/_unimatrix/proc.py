"""Cross-platform process liveness, parent-pid, and host-session holder checks.

Stdlib-only and inert on import.
- macOS: ctypes libproc `proc_pidinfo(PROC_PIDTBSDINFO)` (offset 16 = pbi_ppid, offset 120 = pbi_start_tvsec).
- Linux: /proc/<pid>/stat + /proc/stat.
- Windows: kernel32 OpenProcess/GetProcessTimes/GetExitCodeProcess/CreateToolhelp32Snapshot.
"""
from __future__ import annotations

import calendar
import functools
import json
import os
import re
import struct
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from _unimatrix import transport as _transport_mod
from _unimatrix.paths import box_id, local_box, settings_home, state_dir

CACHE_NAME = "autolink-boxes.json"
CACHE_MAX_AGE = 24 * 3600
BACKOFF_BASE = 60
BACKOFF_CAP = 3600
KEYLESS_CAP = 6 * 3600
ROLES = ("bridge", "inbox")
STILL_ACTIVE = 259
_PROC_PIDTBSDINFO = 3
_BSDINFO_SIZE = 136
_BSDINFO_PPID_OFFSET = 16
_BSDINFO_TVSEC_OFFSET = 120
AGY_SESSION_GRACE_SECONDS = 60
CODEX_FACE_GRACE_SECONDS = 600


def _render_start(t) -> str:
    return time.strftime("%a %b ", t) + f"{t.tm_mday:2d}" + time.strftime(" %H:%M:%S %Y", t)


def _lstart(epoch) -> str:
    return _render_start(time.localtime(epoch))


def _utc_as_local_start(stamp) -> "str | None":
    """The local rendering of the instant `stamp` names when read as a UTC lstart; None when it is not one."""
    try:
        epoch = calendar.timegm(time.strptime(stamp, "%a %b %d %H:%M:%S %Y"))
        return _lstart(epoch) if _render_start(time.gmtime(epoch)) == stamp else None
    except (TypeError, ValueError, OverflowError, OSError):
        return None


@functools.lru_cache(maxsize=1)
def _darwin_libproc() -> "ctypes.CDLL":
    """Load libproc once; find_library re-walks the dyld cache on every call."""
    import ctypes
    import ctypes.util
    return ctypes.CDLL(ctypes.util.find_library("proc") or "/usr/lib/libproc.dylib", use_errno=True)


def _darwin_bsdinfo(pid) -> bytes:
    import ctypes
    lib = _darwin_libproc()
    buf = ctypes.create_string_buffer(_BSDINFO_SIZE)
    got = lib.proc_pidinfo(
        ctypes.c_int(pid), ctypes.c_int(_PROC_PIDTBSDINFO), ctypes.c_uint64(0),
        buf, ctypes.c_int(_BSDINFO_SIZE),
    )
    if got != _BSDINFO_SIZE:
        raise OSError(f"proc_pidinfo({pid}) returned {got}")
    return buf.raw


def _darwin_start_epoch(pid) -> int:
    raw = _darwin_bsdinfo(pid)
    (sec,) = struct.unpack_from("<Q", raw, _BSDINFO_TVSEC_OFFSET)
    return sec


def _darwin_start(pid) -> str:
    return _lstart(_darwin_start_epoch(pid))


def process_start_epoch(pid) -> int:
    """Whole-second process birth used by the engine's external host registry."""
    if sys.platform == "darwin":
        return _darwin_start_epoch(pid)
    if sys.platform == "win32":
        return int(_win_filetime(pid)) // 10_000_000 - 11_644_473_600
    with open("/proc/stat", encoding="ascii") as fh:
        boot = next(int(line.split()[1]) for line in fh if line.startswith("btime "))
    return boot + int(_linux_start(pid)) // os.sysconf("SC_CLK_TCK")


def claude_worker(d, *, remote=False):
    """Exclude proven child sessions without assigning the role of a namesake or remote PID."""
    if not isinstance(d, dict) or any(d.get(k) not in (None, "claude", "unknown") for k in ("vendor", "unimatrixVendor")):
        return False
    worker_roles = ("worker", "reviewer", "workflow-agent")
    if (any(isinstance(d.get(key), str) and d[key].strip() for key in ("agentId", "agent_id"))
            or d.get("isSidechain") is True or d.get("role") in worker_roles
            or any(d.get(key) in worker_roles for key in ("agentRole", "coordinatorAgentRole"))):
        return True
    kind, entry = d.get("kind"), d.get("entrypoint")
    if any(isinstance(v, str) and v.startswith("sdk") for v in (kind, entry)):
        return True
    if remote or any(d.get(key) for key in ("macSocketPath", "unimatrixRemote", "unimatrixMirror", "unimatrixRouterPid")):
        return False
    sid, pid = d.get("sessionId"), d.get("pid")
    if (not isinstance(sid, str) or not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", sid)
            or type(pid) is not int or pid <= 0):
        return False
    box = d.get("unimatrixBox") or d.get("box")
    if box and box_id(box) != local_box():
        return False
    try:
        path = settings_home() / "host-sessions" / "claude" / (sid + ".json")
        row = json.loads(path.read_bytes())
        return (isinstance(row, dict) and row.get("schema_version") == 1 and row.get("provider") == "claude"
                and row.get("role") in worker_roles and row.get("session_id") == sid and "ended_at" not in row
                and type(row.get("pid")) is int and row["pid"] == pid and type(row.get("start_epoch")) is int
                and process_start_epoch(pid) == row["start_epoch"])
    except (OSError, ValueError, StopIteration):
        return False


def _darwin_parent_pid(pid) -> int | None:
    try:
        raw = _darwin_bsdinfo(pid)
        (ppid,) = struct.unpack_from("<I", raw, _BSDINFO_PPID_OFFSET)
        return int(ppid) if ppid > 0 else None
    except OSError:
        return None


def _linux_start(pid) -> str:
    """Raw /proc/<pid>/stat starttime ticks: the procStart Claude Code records on Linux."""
    with open(f"/proc/{pid}/stat", encoding="utf-8", errors="replace") as fh:
        stat = fh.read()
    return str(int(stat[stat.rindex(")") + 2:].split()[19]))


def linux_pid_domain() -> str:
    """`linux:<machine-id>:<pid namespace>`; bare `linux` when either part cannot be read."""
    machine_id = ""
    for path in ("/etc/machine-id", "/var/lib/dbus/machine-id"):
        try:
            with open(path, encoding="utf-8") as fh:
                machine_id = fh.read().strip()
        except OSError:
            continue
        if machine_id:
            break
    try:
        ns = os.readlink("/proc/self/ns/pid")
    except OSError:
        ns = ""
    return f"linux:{machine_id}:{ns}" if machine_id and ns else "linux"


def _transport():
    return _transport_mod


def _win_filetime(pid) -> str:
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.windll.kernel32
    k32.OpenProcess.restype = wintypes.HANDLE
    h = k32.OpenProcess(0x1000, False, pid)
    if not h:
        raise OSError(f"cannot open pid {pid}")
    times = [wintypes.FILETIME() for _ in range(4)]
    ok = k32.GetProcessTimes(h, *[ctypes.byref(t) for t in times])
    k32.CloseHandle(h)
    if not ok:
        raise OSError(f"GetProcessTimes failed for pid {pid}")
    return str((times[0].dwHighDateTime << 32) | times[0].dwLowDateTime)


def _parent_pid_windows(pid) -> int | None:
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
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    snap = k32.CreateToolhelp32Snapshot(0x2, 0)
    if snap in (None, wintypes.HANDLE(-1).value):
        return None
    try:
        entry = Entry()
        entry.dwSize = ctypes.sizeof(Entry)
        ok = k32.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            if entry.th32ProcessID == pid:
                return entry.th32ParentProcessID or None
            ok = k32.Process32NextW(snap, ctypes.byref(entry))
    finally:
        k32.CloseHandle(snap)
    return None


def parent_pid(pid, platform=None) -> int | None:
    """Spawn-free parent PID of `pid`, else None (macOS libproc, Linux /proc, Windows Toolhelp)."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return None
    plat = platform or sys.platform
    if plat == "win32" or os.name == "nt":
        return _parent_pid_windows(pid)
    if plat == "darwin":
        return _darwin_parent_pid(pid)
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        ppid = int(stat.rsplit(")", 1)[1].split()[1])
        return ppid if ppid > 0 else None
    except (OSError, ValueError, IndexError):
        return None


def proc_start(pid, platform=None) -> str:
    """Start stamp of `pid` (win32 FILETIME, linux ticks, darwin local lstart); raises OSError when unreadable."""
    plat = platform or sys.platform
    try:
        if plat == "win32":
            return _win_filetime(pid)
        if plat == "darwin":
            return _darwin_start(pid)
        return _linux_start(pid)
    except (ValueError, StopIteration, IndexError, AttributeError, struct.error) as ex:
        raise OSError(f"cannot read start of pid {pid}: {type(ex).__name__}") from ex


def pid_alive(pid) -> bool:
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.windll.kernel32
        k32.OpenProcess.restype = wintypes.HANDLE
        h = k32.OpenProcess(0x1000, False, pid)
        if not h:
            return False
        code = wintypes.DWORD()
        ok = k32.GetExitCodeProcess(h, ctypes.byref(code))
        k32.CloseHandle(h)
        return bool(ok) and code.value == STILL_ACTIVE
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def start_matches(pid, recorded, proc_start_fn=None) -> bool:
    """True when `recorded` is a rendering of the start of `pid`'s current process; raises OSError when unreadable.

    macOS has two renderings, local (our tools) and UTC (the Claude harness); elsewhere the match is exact."""
    actual = (proc_start_fn or proc_start)(pid)
    if actual == recorded:
        return True
    return sys.platform == "darwin" and actual is not None and _utc_as_local_start(recorded) == actual


def supervisor_live(rec) -> bool:
    """True when the recorded pid is alive and is the same process that was started."""
    pid = rec.get("pid") if isinstance(rec, dict) else None
    if not isinstance(pid, int) or isinstance(pid, bool) or not pid_alive(pid):
        return False
    try:
        return start_matches(pid, rec.get("procStart"))
    except OSError:
        return False


def holder_proven_dead(d, pid_alive_fn=None, proc_start_fn=None) -> bool:
    """True only on proof the row's holder is gone: no int pid, a dead pid, or a live pid whose start
    does not `start_matches` the recorded procStart. A missing or unreadable start is not proof."""
    pid = d.get("pid") if isinstance(d, dict) else None
    if not isinstance(pid, int) or isinstance(pid, bool) or not (pid_alive_fn or pid_alive)(pid):
        return True
    recorded = d.get("procStart")
    if not isinstance(recorded, str) or not recorded:
        return False
    try:
        return not start_matches(pid, recorded, proc_start_fn)
    except OSError:
        return False


def entry_live(d, pid_alive_fn=None, proc_start_fn=None) -> bool:
    """True when the entry's pid is alive and, if it records a procStart, is still that process."""
    return not holder_proven_dead(d, pid_alive_fn, proc_start_fn)


def stamp_fresh(d, field, max_age_seconds, now=None) -> bool:
    """True when `d[field]` is an epoch-millisecond stamp no older than `max_age_seconds`."""
    stamp = d.get(field) if isinstance(d, dict) else None
    if not isinstance(stamp, int) or isinstance(stamp, bool):
        return False
    clock_ms = int((time.time() if now is None else now) * 1000)
    return 0 <= clock_ms - stamp <= max_age_seconds * 1000


def _safe_conversation(conversation) -> bool:
    return (isinstance(conversation, str) and bool(conversation) and "/" not in conversation
            and "\\" not in conversation and conversation not in (".", ".."))


def agy_presence_dir() -> Path:
    """Where agy keeps one presence lock per live conversation: next to its brain root (AGY_BRAIN_DIR)."""
    brain = os.environ.get("AGY_BRAIN_DIR")
    if brain:
        return Path(brain).parent / "presence"
    env = os.environ.get("ANTIGRAVITY_APP_DATA_DIR")
    return (Path(env) if env else Path.home() / ".gemini" / "antigravity-cli") / "presence"


def agy_presence_held(conversation, presence_dir=None) -> bool:
    """True while another process holds the conversation's presence lock."""
    if not _safe_conversation(conversation):
        return False
    path = Path(presence_dir if presence_dir is not None else agy_presence_dir()) / f"{conversation}.lock"
    try:
        file = open(path, "r+b" if sys.platform == "win32" else "rb")
    except OSError:
        return False
    with file:
        try:
            if not _transport_mod.lock_file(file):
                return True
            _transport_mod.unlock_file(file)
        except (OSError, ImportError):
            return False
    return False


def _agy_record_age_origin(conversation, rec, home) -> float | None:
    for field in ("startedAt", "ts"):
        stamp = rec.get(field)
        if isinstance(stamp, (int, float)) and not isinstance(stamp, bool) and stamp > 0:
            return stamp / 1000 if stamp > 1e11 else float(stamp)
    if _safe_conversation(conversation):
        try:
            return (state_dir(home) / "agy-legs" / f"{conversation}.json").stat().st_mtime
        except OSError:
            return None
    return None


def agy_leg_held(rec) -> bool:
    """True for a leg record with no `agy_pid` (a router-started leg) whose own `pid` is still its process.

    That leg serves a conversation with no agy process, so its own liveness replaces the agy-session
    test; it exits itself when its conversation reads dead. The spawning router's pid is never read:
    a leg outlives its parent."""
    if not isinstance(rec, dict) or rec.get("agy_pid") is not None:
        return False
    pid = rec.get("pid")
    if not isinstance(pid, int) or isinstance(pid, bool):
        return False
    start = rec.get("procStart")
    return entry_live({"pid": pid, "procStart": start} if isinstance(start, str) and start else {"pid": pid})


def agy_pending_owner_state(rec):
    if (not isinstance(rec, dict) or rec.get("mode") != "pending"
            or rec.get("spooled") is not True or "pid" in rec or "agy_pid" not in rec):
        return None
    owner = rec.get("agy_pid")
    stamp = rec.get("agy_proc_start")
    if type(owner) is not int or owner <= 0 or not isinstance(stamp, str) or not stamp:
        return "unknown"
    if not pid_alive(owner):
        return "dead"
    try:
        if proc_start(owner) != stamp:
            return "dead"
    except OSError:
        return "unknown"
    if rec.get("presence_bound") is True and not agy_presence_held(rec.get("conversation")):
        return "dead"
    return "live"


_SERVED_TAIL_BYTES = 256 * 1024


def agy_pending_served(rec, home=None) -> bool:
    """True when a spooled pending leg's owner agy session is live and its leg log holds a `hook PreToolUse` or `hook PreInvocation` line.

    Either line proves agy runs a hook that drains the spool; one stat and a bounded
    tail read, no spawn. `home` is the settings home's `unimatrix` parent as `state_dir` takes it."""
    if agy_pending_owner_state(rec) != "live":
        return False
    conversation = rec.get("conversation")
    if not _safe_conversation(conversation):
        return False
    try:
        with open(state_dir(home) / "agy-legs" / f"{conversation}.log", "rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - _SERVED_TAIL_BYTES))
            tail = fh.read()
            return b" hook PreToolUse" in tail or b" hook PreInvocation" in tail
    except OSError:
        return False


def agy_session_state(conversation, rec, home=None, now=None) -> str:
    """'live' | 'dead' | 'unknown' for a conversation's agy session."""
    pending = agy_pending_owner_state(rec)
    if pending is not None:
        return pending
    if agy_presence_held(conversation) or agy_leg_held(rec):
        return "live"
    rec = rec if isinstance(rec, dict) else {}
    agy_pid = rec.get("agy_pid")
    if isinstance(agy_pid, int) and not isinstance(agy_pid, bool):
        recorded = rec.get("agy_proc_start")
        probe = {"pid": agy_pid, "procStart": recorded} if isinstance(recorded, str) and recorded else {"pid": agy_pid}
        return "live" if entry_live(probe) else "dead"
    origin = _agy_record_age_origin(conversation, rec, home)
    if origin is None:
        return "unknown"
    return "dead" if (time.time() if now is None else now) - origin > AGY_SESSION_GRACE_SECONDS else "unknown"


def agy_face_unbacked(d, home=None) -> bool:
    """True for a peer-router face of an agy session whose agy process is gone or whose leg is pending."""
    if (not isinstance(d, dict) or d.get("vendor") != "agy" or not d.get("unimatrixRouterPid")
            or d.get("unimatrixMirror") or d.get("macSocketPath") or d.get("unimatrixRemote")):
        return False
    base = state_dir(home)
    try:
        peers = json.loads((base / "peers.json").read_text(encoding="utf-8"))
        row = next((p for p in peers if isinstance(p, dict) and p.get("name") == d.get("name")), None)
    except FileNotFoundError:
        return True
    except (OSError, ValueError, TypeError):
        return False
    if row is None:
        return True
    target = row.get("target")
    if not isinstance(target, str) or not target:
        return True  # a row naming no conversation has no leg record to serve it
    if "/" in target or "\\" in target:
        return True
    try:
        rec = json.loads((base / "agy-legs" / f"{target}.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return True
    except (OSError, ValueError):
        return False
    if not isinstance(rec, dict):
        return False
    if rec.get("mode", "live") != "live":  # a pending leg only spools: its face is not served; absent mode reads live
        pending = agy_pending_owner_state(rec)
        if pending is not None:
            return pending != "live"
        return not agy_leg_held(rec)  # a record held by a live leg stays listed: it spools
    return agy_session_state(target, rec, home) == "dead"


def agy_face_registration_dead(d, home=None) -> bool:
    """True for an agy router face whose peers.json row names a leg record with both holders proven
    gone. No face start stamp spares it: a router restart respawns a face with a fresh one. The
    caller has already judged the face unbacked (`agy_face_unbacked`)."""
    target = next((p.get("target") for p in _peer_rows(state_dir(home) / "peers.json")
                   if p.get("name") == d.get("name")), None)
    return isinstance(target, str) and bool(target) and "/" not in target and "\\" not in target \
        and agy_registration_dead(target, home)


def _peer_rows(peers_file):
    try:
        with open(peers_file, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return []
    rows = data.get("peers") if isinstance(data, dict) else data
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []


def _agy_leg_record(base, target) -> tuple:
    """(exists, rec) for `agy-legs/<target>.json`; rec is None when the file is unreadable."""
    record = base / "agy-legs" / f"{target}.json"
    if not record.exists():
        return False, {}
    try:
        rec = json.loads(record.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return True, None
    return True, rec if isinstance(rec, dict) else None


def _leg_proven_dead(rec) -> bool:
    """True when `rec` carries an int leg `pid` that is dead or no longer the process stamped in `procStart`."""
    pid = rec.get("pid") if isinstance(rec, dict) else None
    return isinstance(pid, int) and not isinstance(pid, bool) and holder_proven_dead(rec)


def agy_registration_dead(target, home=None) -> bool:
    """True when `target`'s leg record exists and both holders are proven gone: its leg pid is dead
    (or replaced) and its agy session reads dead. A missing or unreadable record is not proof."""
    exists, rec = _agy_leg_record(state_dir(home), target)
    if agy_pending_owner_state(rec) == "dead":
        return True
    return bool(exists and rec is not None and _leg_proven_dead(rec)
                and agy_session_state(target, rec, home) == "dead")


def agy_peer_rows_orphaned(home=None) -> list:
    """[(name, target)] for agy peers.json rows whose leg is gone and whose agy session is not live.

    Leg gone: `agy-legs/<target>.json` does not exist, or it records an int `pid` that is dead or no
    longer the process that stamped `procStart` (pid reused: the leg was replaced). A record that
    is unreadable or carries no pid is not proof of death and keeps its row. A live agy session
    (presence lock held, or its recorded agy pid alive) keeps the row whatever its leg."""
    base = state_dir(home)
    rows = _peer_rows(base / "peers.json")

    def orphaned(target) -> bool:
        exists, rec = _agy_leg_record(base, target)
        if agy_pending_owner_state(rec) == "dead":
            return True
        if exists and (rec is None or not _leg_proven_dead(rec)):
            return False
        return agy_session_state(target, rec or {}, home) != "live"

    return [
        (r.get("name"), r["target"]) for r in rows
        if r.get("vendor") == "agy" and isinstance(r.get("target"), str) and r["target"]
        and "/" not in r["target"] and "\\" not in r["target"]
        and orphaned(r["target"])
    ]


def _win_lock_holder_pids(path) -> "list[int] | None":
    """Pids with `path` open, asked of the file itself (FileProcessIdsUsingFileInformation): one syscall, no box-wide
    process enumeration. The caller's own pid is dropped because the probe handle is always counted.

    trap: Restart Manager (RmGetList) enumerates every process on the box per call; a router refresh over 18 held
    Codex locks cost ~4s CPU, continuously (2026-11-28)."""
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    ntdll = ctypes.WinDLL("ntdll")
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.CreateFileW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                     wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    ntdll.NtQueryInformationFile.restype = ctypes.c_long
    ntdll.NtQueryInformationFile.argtypes = (wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p, wintypes.ULONG,
                                             ctypes.c_int)
    handle = kernel32.CreateFileW(str(path), 0x80, 0x7, None, 3, 0x02000000, None)  # READ_ATTRIBUTES, share all
    if handle in (None, wintypes.HANDLE(-1).value):
        return None
    try:
        iosb = (ctypes.c_void_p * 2)()
        size = 4096
        for _ in range(4):
            buf = ctypes.create_string_buffer(size)
            status = ntdll.NtQueryInformationFile(handle, iosb, buf, size, 47)  # FileProcessIdsUsingFileInformation
            if status == 0:
                count = ctypes.c_ulong.from_buffer(buf).value
                offset = ctypes.sizeof(ctypes.c_void_p)  # ULONG count, then ULONG_PTR list at pointer alignment
                ids = (ctypes.c_size_t * count).from_buffer(buf, offset) if count else ()
                own = os.getpid()
                return [int(pid) for pid in ids if int(pid) != own]
            if status & 0xFFFFFFFF != 0xC0000004:  # STATUS_INFO_LENGTH_MISMATCH
                return None
            size *= 4
        return None
    finally:
        kernel32.CloseHandle(handle)


def _linux_lock_holders(targets):
    try:
        names = os.listdir("/proc")
    except OSError:
        return None
    holders = {target: [] for target in targets}
    for name in names:
        if not name.isdigit():
            continue
        try:
            with open(f"/proc/{name}/comm", encoding="utf-8", errors="replace") as fh:
                if fh.read().strip() not in ("codex", "node"):
                    continue
            matched = set()
            for fd in os.listdir(f"/proc/{name}/fd"):
                try:
                    target = os.readlink(f"/proc/{name}/fd/{fd}")
                except OSError:
                    continue
                if target in holders and target not in matched:
                    holders[target].append(int(name))
                    matched.add(target)
                    if len(matched) == len(holders):
                        break
        except OSError:
            continue
    return holders


def _mac_lock_holders(targets):
    import ctypes
    lib = _darwin_libproc()
    count = lib.proc_listpids(1, 0, None, 0)  # PROC_ALL_PIDS
    if count <= 0:
        return None
    pids = (ctypes.c_int * (count // 4 + 32))()
    count = lib.proc_listpids(1, 0, pids, ctypes.sizeof(pids))
    if count <= 0:
        return None
    holders = {target: [] for target in targets}
    name = ctypes.create_string_buffer(64)
    info = ctypes.create_string_buffer(1200)
    for pid in pids[:count // 4]:
        if pid <= 0 or lib.proc_name(pid, name, 64) <= 0 or name.value.decode("utf-8", "replace") not in ("codex", "node"):
            continue
        size = lib.proc_pidinfo(pid, 1, 0, None, 0)  # PROC_PIDLISTFDS
        if size <= 0:
            continue
        fds = (ctypes.c_uint32 * (size // 4 + 2))()
        size = lib.proc_pidinfo(pid, 1, 0, fds, ctypes.sizeof(fds))
        matched = set()
        for i in range(max(size, 0) // 8):
            fd, fdtype = fds[2 * i], fds[2 * i + 1]
            if fdtype != 1:  # PROX_FDTYPE_VNODE
                continue
            if lib.proc_pidfdinfo(pid, fd, 2, info, 1200) == 1200:
                target = os.fsdecode(info.raw[176:].split(b"\0", 1)[0])
                if target in holders and target not in matched:
                    holders[target].append(pid)
                    matched.add(target)
                    if len(matched) == len(holders):
                        break
    return holders


def lock_holder_pids(path) -> "list[int] | None":
    """Pids holding `path` open; None when this platform or the caller's rights cannot tell. Never spawns."""
    try:
        return lock_holders_by_path([path])[path]
    except (OSError, ValueError, AttributeError, ImportError):
        return None


# invariant: a Windows holder query walks the system handle table (~40-55ms) and the router and each inbox mirror
# rescan every tick, so a lock's holders are reused for the TTL unless one of them died; a holder exit is seen at
# once. A held lock keeps its holders for _WIN_HOLDERS_HELD_TTL_S (a release by a still-live process is seen within
# it); an unheld one only for _WIN_HOLDERS_TTL_S, so a new attach is seen quickly.
_WIN_HOLDERS: "dict[str, tuple[float, tuple[int, ...]]]" = {}
_WIN_HOLDERS_TTL_S = 15.0
_WIN_HOLDERS_HELD_TTL_S = 300.0


def lock_holders_by_path(paths) -> "dict":
    """Map each requested writer lock to the candidate PIDs holding that exact path open."""
    if sys.platform == "win32":
        results = {}
        now = time.monotonic()
        for path in paths:
            hit = _WIN_HOLDERS.get(str(path))
            ttl = _WIN_HOLDERS_HELD_TTL_S if hit and hit[1] else _WIN_HOLDERS_TTL_S
            if hit is not None and now - hit[0] < ttl and all(pid_alive(p) for p in hit[1]):
                results[path] = list(hit[1])
                continue
            try:
                found = _win_lock_holder_pids(path)
            except (OSError, ValueError, AttributeError, ImportError):
                found = None
            results[path] = found
            if found is not None:
                _WIN_HOLDERS[str(path)] = (now, tuple(found))
        return results
    canonical = {p: os.path.realpath(p) for p in paths}
    if not canonical:
        return {}
    try:
        survey = _mac_lock_holders if sys.platform == "darwin" else _linux_lock_holders
        found = survey(set(canonical.values()))
    except (OSError, ValueError, AttributeError, ImportError):
        found = None
    return {p: found[target] if found is not None else None for p, target in canonical.items()}


def _win_argv(pid) -> "list[str] | None":
    import ctypes
    from ctypes import wintypes
    if ctypes.sizeof(ctypes.c_void_p) != 8:
        return None
    k32, nt = ctypes.WinDLL("kernel32"), ctypes.WinDLL("ntdll")
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.ReadProcessMemory.argtypes = [wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t,
                                      ctypes.POINTER(ctypes.c_size_t)]
    nt.NtQueryInformationProcess.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, ctypes.c_ulong,
                                             ctypes.POINTER(ctypes.c_ulong)]
    handle = k32.OpenProcess(0x0410, False, pid)  # QUERY_INFORMATION | VM_READ
    if not handle:
        return None
    try:
        pbi = (ctypes.c_void_p * 6)()
        if nt.NtQueryInformationProcess(handle, 0, pbi, ctypes.sizeof(pbi), ctypes.byref(ctypes.c_ulong())) != 0:
            return None

        def read(addr, size) -> bytes:
            buf, got = ctypes.create_string_buffer(size), ctypes.c_size_t()
            if not addr or not k32.ReadProcessMemory(handle, addr, buf, size, ctypes.byref(got)) or got.value != size:
                raise OSError("unreadable process memory")
            return buf.raw

        params = struct.unpack("<Q", read(pbi[1], 0x28)[0x20:0x28])[0]
        length, _max, _pad, text_ptr = struct.unpack("<HHIQ", read(params + 0x70, 16))
        text = read(text_ptr, length).decode("utf-16-le")
    except (OSError, struct.error, UnicodeDecodeError):
        return None
    finally:
        k32.CloseHandle(handle)
    import re
    return [a or b for a, b in re.findall(r'"([^"]*)"|(\S+)', text)]


def _mac_argv(pid) -> "list[str] | None":
    import ctypes
    import ctypes.util
    libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
    size = ctypes.c_size_t(1 << 20)
    buf = ctypes.create_string_buffer(size.value)
    mib = (ctypes.c_int * 3)(1, 49, pid)  # CTL_KERN, KERN_PROCARGS2
    if libc.sysctl(mib, 3, buf, ctypes.byref(size), None, 0) != 0:
        return None
    raw = buf.raw[:size.value]
    argc = struct.unpack("<i", raw[:4])[0]
    parts = raw[4:].split(b"\0")
    parts.pop(0)  # exec path
    while parts and not parts[0]:
        parts.pop(0)
    return [p.decode("utf-8", "replace") for p in parts[:max(argc, 0)]]


def _process_argv(pid) -> "list[str] | None":
    try:
        if sys.platform == "win32":
            return _win_argv(pid)
        if sys.platform == "darwin":
            return _mac_argv(pid)
        with open(f"/proc/{pid}/cmdline", "rb") as fh:
            return [p.decode("utf-8", "replace") for p in fh.read().split(b"\0") if p]
    except (OSError, ValueError, AttributeError, ImportError, struct.error):
        return None


def _argv_is_codex_cli(argv) -> bool:
    """True for a `codex` image, or a node launcher of one, whose argv carries no `app-server` token."""
    if not argv or "app-server" in argv[1:]:
        return False
    image = os.path.basename(argv[0].replace("\\", "/")).lower()
    for suffix in (".exe", ".cmd", ".js"):
        if image.endswith(suffix):
            image = image[:-len(suffix)]
    if image == "codex":
        return True
    if image in ("node", "nodejs"):
        script = next((a for a in argv[1:] if not a.startswith("-")), "")
        return "@openai/codex" in script.replace("\\", "/") or os.path.basename(script.replace("\\", "/")).startswith("codex")
    return False


def codex_cli_process(pid) -> bool:
    """True when `pid` is a codex CLI/TUI, not an app-server; any unreadable argv is False."""
    return _argv_is_codex_cli(_process_argv(pid))


def codex_writer_daemon(row, binding, locks_dir) -> "int | None":
    """Return the birth-verified managed daemon if it alone holds this binding's writer lock."""
    if sys.platform not in ("darwin", "win32"):
        return None
    pid = row.get("codexPid")
    birth = row.get("codexProcStart")
    epoch = binding.get("start_epoch")
    daemon = binding.get("pid")
    if (type(pid) is not int or pid <= 0 or not birth or type(daemon) is not int
            or daemon <= 0 or type(epoch) is not int or epoch <= 0):
        return None
    try:
        if pid == daemon:
            if proc_start(pid) != birth:
                return None
        elif sys.platform != "win32" or pid_alive(pid):
            return None
        if process_start_epoch(daemon) != epoch:
            return None
        argv = _process_argv(daemon) or []
        if "app-server" not in argv[1:] or "--managed-daemon" not in argv[1:]:
            return None
        target = row["target"]
        if (agy_presence_held(target, presence_dir=locks_dir)
                and lock_holder_pids(locks_dir / f"{target}.lock") == [daemon]):
            return daemon
    except OSError:
        return None
    return None


def _darwin_tty_pids(device):
    import ctypes

    lib = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
    pids = (ctypes.c_int * 128)()
    size = lib.proc_listpids(3, ctypes.c_uint32(device), pids, ctypes.sizeof(pids))  # PROC_TTY_ONLY
    if not 0 < size < ctypes.sizeof(pids):
        return ()
    return pids[:size // ctypes.sizeof(ctypes.c_int)]


def codex_terminal_snapshot():
    """Read one bounded Terminal tab snapshot for an explicit routing operation."""
    if sys.platform == "win32":
        from _unimatrix import console_title

        try:
            import psutil
        except ImportError:
            return []
        try:
            ports = {}
            for conn in psutil.net_connections(kind="tcp4"):
                if conn.status == psutil.CONN_LISTEN and conn.laddr.ip == "127.0.0.1":
                    ports.setdefault(conn.pid, []).append(conn.laddr.port)
            tabs = []
            for process in psutil.process_iter(["name"]):
                pid = process.pid
                if pid not in ports or (process.info["name"] or "").lower() != "codex.exe":
                    continue
                if not codex_cli_process(pid):
                    continue
                with console_title.CONSOLE_LOCK:
                    title = console_title._read_title(pid)
                if title and process.is_running():
                    tabs.extend((port, title) for port in ports[pid])
            return tabs
        except (OSError, psutil.Error):
            return []
    from _unimatrix.terminal_tabs import terminal_tab_snapshot

    return terminal_tab_snapshot()


def codex_terminal_owns_listener(name, port, tabs=None) -> bool:
    """Whether the exact Terminal tab's foreground native Codex owns the loopback listener."""
    if sys.platform == "win32":
        tabs = codex_terminal_snapshot() if tabs is None else tabs
        return [title.partition(" · ")[0] for bound, title in tabs if bound == port and " · " in title] == [name]
    if sys.platform != "darwin":
        return False
    try:
        import psutil
    except ImportError:
        return False
    tabs = codex_terminal_snapshot() if tabs is None else tabs
    devices = [tty for tty, title in tabs if title.partition(" · ")[:2] == (name, " · ")]
    if len(devices) != 1:
        return False
    try:
        device = os.stat(devices[0]).st_rdev
        pids = _darwin_tty_pids(device)
    except OSError:
        return False
    for pid in pids:
        try:
            raw = _darwin_bsdinfo(pid)
            # proc_bsdinfo: pbi_pgid, pbi_pjobc, e_tdev, e_tpgid.
            group, _, tty, foreground = struct.unpack_from("=4I", raw, 100)
            if not (group == foreground and group and tty == device and codex_cli_process(pid)):
                continue
            if any(c.status == psutil.CONN_LISTEN and c.laddr == ("127.0.0.1", port)
                   for c in psutil.Process(pid).net_connections(kind="tcp")):
                return True
        except (OSError, psutil.Error):
            continue
    return False


def _codex_holder_evidence(row, pid_alive_fn, proc_start_fn, presence_held_fn, argv_fn):
    pid = row.get("codexPid") if isinstance(row, dict) else None
    if not isinstance(pid, int) or isinstance(pid, bool):
        if not (isinstance(row, dict) and row.get("vendor") == "codex" and isinstance(row.get("target"), str)):
            return None
    elif not holder_proven_dead({"pid": pid, "procStart": row.get("codexProcStart")}, pid_alive_fn, proc_start_fn):
        argv = (argv_fn or _process_argv)(pid)
        if not (argv and "app-server" in argv[1:]):
            return True
    target = row.get("target")
    if row.get("vendor") != "codex" or not isinstance(target, str):
        return False
    lock_dir = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "thread-writer-locks"
    if not (presence_held_fn or agy_presence_held)(target, presence_dir=lock_dir):
        return False
    return lock_dir / f"{target}.lock"


def codex_holder_live(row, pid_alive_fn=None, proc_start_fn=None, presence_held_fn=None,
                      lock_pids_fn=None, cli_fn=None, argv_fn=None) -> "bool | None":
    """Liveness of the Codex process a peer row recorded as `codexPid`/`codexProcStart`.

    A recorded holder that is dead, or alive but an app-server, keeps the row live only while a codex CLI/TUI
    holds the thread's writer lock. A pid-less codex row with a thread target is judged by that lock alone;
    None only when the row records no holder and names no codex thread."""
    evidence = _codex_holder_evidence(row, pid_alive_fn, proc_start_fn, presence_held_fn, argv_fn)
    if not isinstance(evidence, Path):
        return evidence
    holders = (lock_pids_fn or lock_holder_pids)(evidence)
    return any((cli_fn or codex_cli_process)(pid) or _is_recorded_shared_daemon(row, pid, proc_start_fn, argv_fn)
               for pid in holders or ())


def _is_recorded_shared_daemon(row, pid, proc_start_fn=None, argv_fn=None, clients_fn=None) -> bool:
    """True when `pid` is the row's recorded app-server daemon, birth-verified, holding its thread lock, and
    either managed or serving an attached codex client."""
    recorded = row.get("codexPid")
    birth = row.get("codexProcStart")
    if type(recorded) is not int or pid != recorded or not birth:
        return False
    if (proc_start_fn or proc_start)(pid) != birth:
        return False
    argv = (argv_fn or _process_argv)(pid) or []
    if "app-server" not in argv[1:]:
        return False
    return "--managed-daemon" in argv[1:] or _daemon_has_attached_client(argv, clients_fn, pid)


def _argv_option(argv, flag) -> "str | None":
    """The value of `--flag VALUE` or `--flag=VALUE` in `argv`, else None."""
    for index, arg in enumerate(argv):
        if arg == flag and index + 1 < len(argv):
            return argv[index + 1]
        if arg.startswith(flag + "="):
            return arg[len(flag) + 1:]
    return None


def _listen_url(url) -> str:
    return (url or "").strip().rstrip("/").lower()


# invariant: client discovery walks the process table, and the router asks once per codex row, so one walk is
# reused for the TTL.
_REMOTE_CLIENTS: "tuple[float, list[str]] | None" = None
_REMOTE_CLIENTS_TTL_S = 3.0


def _remote_client_urls() -> "list[str]":
    """`--remote` endpoints of every live codex client process (`codex`, `codex-coordinator`, ...).

    Reads a command line only for processes whose image name starts with `codex`; fails closed to no clients."""
    global _REMOTE_CLIENTS
    now = time.monotonic()
    if _REMOTE_CLIENTS is not None and now - _REMOTE_CLIENTS[0] < _REMOTE_CLIENTS_TTL_S:
        return list(_REMOTE_CLIENTS[1])
    try:
        import psutil
    except ImportError:
        return []
    urls = []
    try:
        for process in psutil.process_iter(["name"]):
            if not (process.info.get("name") or "").lower().startswith("codex"):
                continue
            try:
                argv = process.cmdline()
            except psutil.Error:
                continue
            # trap: the router's own sends are one-shot `codex --remote <url> queue ...` clients, not attached sessions.
            if not argv or "app-server" in argv[1:] or "queue" in argv[1:]:
                continue
            remote = _argv_option(argv[1:], "--remote")
            if remote:
                urls.append(_listen_url(remote))
    except (OSError, psutil.Error):
        return []
    _REMOTE_CLIENTS = (now, urls)
    return list(urls)


def _established_to_port(pid, port) -> bool:
    """True when `pid` has an ESTABLISHED TCP connection on its listening `port` (a client is attached)."""
    try:
        import psutil
    except ImportError:
        return False
    try:
        process = psutil.Process(pid)
        connections = getattr(process, "net_connections", None) or process.connections
        return any(c.status == psutil.CONN_ESTABLISHED and c.laddr and c.laddr.port == port
                   for c in connections(kind="tcp"))
    except (OSError, psutil.Error):
        return False


def _daemon_has_attached_client(daemon_argv, clients_fn=None, pid=None, established_fn=None) -> bool:
    """True when a live codex client is attached to the daemon's `--listen` endpoint: a codex process whose argv
    carries `--remote <that url>`, or (ws listener) an established TCP connection on the daemon's listen port.

    A daemon that merely retains a disconnected root's lock has neither and is not proof of life."""
    listen = _listen_url(_argv_option(daemon_argv[1:], "--listen"))
    if not listen or listen in ("unix:", "unix://", "stdio://"):
        return False
    if listen in (clients_fn or _remote_client_urls)():
        return True
    if listen.startswith(("ws://", "wss://")) and type(pid) is int:
        try:
            port = int(listen.rsplit(":", 1)[1].split("/")[0])
        except (IndexError, ValueError):
            return False
        return (established_fn or _established_to_port)(pid, port)
    return False


def codex_holders_live(peers) -> dict:
    """Resolve one operation's named rows, surveying only locks still needing holder evidence."""
    if len(peers) <= 1 or sys.platform == "win32":
        return {name: codex_holder_live(peer) for name, peer in peers.items()}
    results = {}
    unresolved = {}
    for name, row in peers.items():
        evidence = _codex_holder_evidence(row, None, None, None, None)
        if isinstance(evidence, Path):
            unresolved.setdefault(evidence, []).append(name)
        else:
            results[name] = evidence
    cli = {}
    for path, pids in lock_holders_by_path(unresolved).items():
        for pid in pids or ():
            if pid not in cli:
                cli[pid] = codex_cli_process(pid)
        for name in unresolved[path]:
            results[name] = any(cli[pid] or _is_recorded_shared_daemon(peers[name], pid) for pid in pids or ())
    return results


def _codex_peer_rows(home=None) -> "list | None":
    """The `peers.json` rows as a list; None when the file is unreadable or not a row list."""
    try:
        data = json.loads((state_dir(home) / "peers.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    rows = data.get("peers") if isinstance(data, dict) else data
    return rows if isinstance(rows, list) else None


def _matching_codex_peers(d, rows):
    target = d.get("target")
    return (r for r in rows or () if isinstance(r, dict) and r.get("vendor") == "codex"
            and (r.get("target") == target if isinstance(target, str) else r.get("name") == d.get("name")))


def _has_recorded_pid(row) -> bool:
    pid = row.get("codexPid") if isinstance(row, dict) else None
    return isinstance(pid, int) and not isinstance(pid, bool)


def codex_face_holder(d, home=None, peers=False) -> "str | None":
    """'live' | 'dead' | 'unknown' | 'lockless' for a local Codex peer face's recorded holder ('lockless': a
    pid-less row whose thread no codex CLI/TUI holds); None when `d` is not
    a local Codex peer face or its `peers.json` row cannot be found or read (nothing provable).
    Trap: reads and parses `peers.json` on every call unless `peers` (a `_codex_peer_rows` result) is given."""
    sid = d.get("sessionId") if isinstance(d, dict) else None
    if (not isinstance(sid, str) or not sid.startswith("peer-") or d.get("vendor") != "codex"
            or d.get("unimatrixMirror") or d.get("macSocketPath") or d.get("unimatrixRemote")):
        return None
    rows = _codex_peer_rows(home) if peers is False else peers
    row = next(_matching_codex_peers(d, rows), None)
    if row is None:
        return "live" if _logged_holder_live(d.get("target"), None, rows) else None
    verdict = codex_holder_live(row)
    if verdict is not True and verdict is not None and _logged_holder_live(row.get("target"), row, rows):
        return "live"
    if verdict is False and not _has_recorded_pid(row):
        return "lockless"
    return "unknown" if verdict is None else ("live" if verdict else "dead")


def _logged_holder_live(thread, row, rows) -> bool:
    """trap: opens the Codex logs db, so reach it only for a face no recorded holder proves live."""
    if not isinstance(thread, str) or not thread:
        return False
    holder = codex_thread_holder(codex_locks_dir().parent, thread)
    pid = holder.get("codexPid")
    if not isinstance(pid, int) or not codex_cli_process(pid):
        return False
    if any(isinstance(r, dict) and r is not row and r.get("vendor") == "codex" and r.get("codexPid") == pid
           and isinstance(r.get("target"), str) and r["target"] != thread for r in rows or ()):
        return False
    return bool(codex_holder_live({"vendor": "codex", "target": thread, **holder}))


def _bound_codex_thread(row):
    thread = row.get("session_id")
    if (type(row.get("address_version")) is int and row["address_version"] == 1
            and isinstance(thread, str) and thread and thread == row.get("target")):
        return thread
    return None


def _codex_peer_index(peers):
    rows = {}
    registered = set()
    for row in peers or ():
        if not isinstance(row, dict) or row.get("vendor") != "codex":
            continue
        thread = _bound_codex_thread(row)
        name = row.get("name")
        if thread and isinstance(name, str):
            registered.add((thread, name))
        for field in ("target", "name"):
            value = row.get(field)
            if not isinstance(value, str):
                continue
            key = (field, value)
            prior = rows.setdefault(key, row)
            if thread and not _bound_codex_thread(prior):
                rows[key] = row
    return rows, registered


def codex_holder_key(d, peers) -> "tuple | None":
    rows, _ = _codex_peer_index(peers)
    return _indexed_holder_key(d, rows)


def _indexed_holder_key(d, rows):
    if (not isinstance(d, dict) or d.get("vendor") != "codex" or d.get("unimatrixMirror") or d.get("macSocketPath")
            or d.get("unimatrixRemote")):
        return None
    target, name = d.get("target"), d.get("name")
    row = {}
    if isinstance(target, str):
        row = rows.get(("target", target), {})
    elif isinstance(name, str):
        row = rows.get(("name", name), {})
    thread = _bound_codex_thread(row)
    if thread:
        return ("target", thread)
    pid = row.get("codexPid")
    if isinstance(pid, int) and not isinstance(pid, bool):
        return ("pid", pid, row.get("codexProcStart"))
    target = d.get("target")
    if isinstance(target, str) and target:
        return ("target", target)
    name = d.get("name")
    return ("name", name) if isinstance(name, str) and name else None


def _face_rank(e) -> tuple:
    """Survivor order: a sessionId face before a `peer-<name>-<pid>` transport face, then least name.

    Neither the pid nor `startedAt` is in it: both change when a face re-registers."""
    sid = e.get("sessionId")
    return (isinstance(sid, str) and sid.startswith("peer-"), str(e.get("name")), str(sid))


def codex_survivors(faces, peers) -> dict:
    """{id(face): surviving face} for every face that shares a holder key with the survivor of its key.

    Prefer a bound address in each group, then the least `_face_rank`, stable across
    re-registration. A face with no pid, thread or name is never collapsed."""
    groups = {}
    rows, registered = _codex_peer_index(peers)
    for e in faces:
        key = _indexed_holder_key(e, rows)
        if key is not None:
            groups.setdefault(key, []).append(e)
    out = {}
    for key, group in groups.items():
        candidates = []
        if key[0] == "target":
            candidates = [face for face in group if (key[1], str(face.get("name"))) in registered]
        best = min(candidates or group, key=_face_rank)
        out.update({id(e): best for e in group if e is not best})
    return out


def codex_superseded_faces(rows, home=None, now=None) -> dict:
    """{id(face): surviving face} for every live, backed local Codex face another face of its holder outranks.

    Reads `peers.json` once for the whole `rows` set."""
    peers = _codex_peer_rows(home)
    return codex_survivors([e for e in rows if entry_live(e)
                            and not codex_holder_unbacked(codex_face_holder(e, home, peers), e, now)], peers)


def codex_holder_unbacked(state, d, now=None) -> bool:
    if state == "dead":
        return True
    started = d.get("startedAt") if isinstance(d, dict) else None
    if state == "lockless" and not (isinstance(started, int) and not isinstance(started, bool)):
        return True
    return (state in ("unknown", "lockless") and isinstance(started, int) and not isinstance(started, bool)
            and not stamp_fresh(d, "startedAt", CODEX_FACE_GRACE_SECONDS, now))


def far_codex_row_unbacked(d, now=None):
    if not isinstance(d, dict) or d.get("vendor") != "codex":
        return False
    holder = d.get("codexHolder")
    return codex_holder_unbacked(holder if holder in ("live", "dead", "unknown") else "unknown", d, now)


def codex_face_unbacked(d, home=None, now=None):
    return codex_holder_unbacked(codex_face_holder(d, home), d, now)


def codex_thread_holder(codex_home, thread_id):
    import re
    import sqlite3
    from contextlib import closing
    best = None
    for db in sorted(Path(codex_home).glob("logs_*.sqlite")):
        try:
            with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.1)) as conn:
                row = conn.execute(
                    "SELECT ts, ts_nanos, process_uuid FROM logs WHERE thread_id = ? "
                    "AND process_uuid IS NOT NULL ORDER BY ts DESC, ts_nanos DESC LIMIT 1",
                    (thread_id,),
                ).fetchone()
        except (sqlite3.Error, ValueError, OSError):
            continue
        if row and (best is None or row[:2] > best[:2]):
            best = row
    match = re.match(r"pid:(\d+):", best[2]) if best else None
    if not match or int(match.group(1)) <= 0:
        return {}
    pid = int(match.group(1))
    holder = {"codexPid": pid}
    try:
        holder["codexProcStart"] = proc_start(pid)
    except OSError:
        pass
    return holder


def codex_locks_dir() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "thread-writer-locks"


def codex_probe_lines(peers_file, locks_dir):
    lines, seen = [], set()
    for row in _peer_rows(peers_file):
        if row.get("vendor") != "codex":
            continue
        target = str(row.get("target", ""))
        seen.add(target)
        pid = row.get("codexPid")
        shown = pid if isinstance(pid, int) and not isinstance(pid, bool) else "-"
        verdict = "live" if codex_holder_live(row) is True else "stale"
        lines.append(f"{row.get('name', '-')} {target or '-'} {shown} {row.get('cwd') or '-'} {verdict}")
    try:
        names = sorted(os.listdir(locks_dir))
    except OSError:
        names = []
    for f in names:
        ident = f[:-len(".lock")]
        if f.startswith(".") or not f.endswith(".lock") or not ident or ident in seen:
            continue
        lines.append(f"codex-{ident} {ident} - - stale")
    return lines


def read_record(path):
    try:
        with open(path, encoding="utf-8") as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _slug(alias):
    return alias.replace("@", "_at_")


def healthy(sdir, now=None, probe=None):
    sdir = Path(sdir)
    cache = sdir / CACHE_NAME
    now = time.time() if now is None else now
    try:
        age = now - cache.stat().st_mtime
    except OSError:
        return False
    if age >= CACHE_MAX_AGE:
        return False
    aliases = read_record(cache).get("aliases")
    if not isinstance(aliases, list) or not all(isinstance(a, str) for a in aliases):
        return False
    for alias in aliases:
        rec = read_record(sdir / f"autolink-{_slug(alias)}.json")
        if not all(supervisor_live(rec.get(role) or {}) for role in ROLES):
            return False
    if probe is not None:
        if not aliases:
            return True
        with ThreadPoolExecutor(max_workers=min(len(aliases), 8)) as pool:
            answers = list(pool.map(probe, aliases))
        return all(a is None for a in answers)
    return True


def _backoff_path(sdir, alias) -> Path:
    return Path(sdir) / f"autolink-{_slug(alias)}.backoff.json"


def backoff_until(sdir, alias):
    until = read_record(_backoff_path(sdir, alias)).get("until")
    return float(until) if isinstance(until, (int, float)) and not isinstance(until, bool) else 0.0


def _store_record(path, rec) -> None:
    """Write `rec` atomically, or remove the file when `rec` is empty."""
    if not rec:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        return
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(rec), encoding="utf-8")
    os.replace(tmp, path)


def _park_fields(rec) -> dict:
    return {k: rec[k] for k in ("parked", "parkedAt", "reason") if k in rec} if rec.get("parked") is True else {}


def _charge(sdir, alias, now, base, cap) -> None:
    """Double the alias's backoff delay; a recorded `until` that is later is kept, and a park is carried over."""
    path = _backoff_path(sdir, alias)
    now = time.time() if now is None else now
    rec = read_record(path)
    prior = rec.get("failures")
    failures = (prior if isinstance(prior, int) and not isinstance(prior, bool) and prior > 0 else 0) + 1
    until = now + min(base * 2 ** min(failures - 1, 40), cap)
    held = rec.get("until")
    if isinstance(held, (int, float)) and not isinstance(held, bool):
        until = max(until, float(held))
    _store_record(path, {"failures": failures, "until": until, **_park_fields(rec)})


def note_probe(sdir, alias, ok, now=None) -> None:
    """Record a probe outcome: success removes the backoff, failure doubles it (60s base, 3600s cap).

    A PM-held park survives both outcomes; a recorded `until` later than the computed one is never shortened."""
    if ok:
        path = _backoff_path(sdir, alias)
        _store_record(path, _park_fields(read_record(path)))
        return
    _charge(sdir, alias, now, BACKOFF_BASE, BACKOFF_CAP)


def note_keyless(sdir, alias, now=None) -> None:
    """Charge a far box that has no local key: the same doubling from 60s, bounded by KEYLESS_CAP."""
    _charge(sdir, alias, now, BACKOFF_BASE, KEYLESS_CAP)


def is_parked(sdir, alias) -> bool:
    """True while a PM-held park is recorded for `alias`; only `release` ends it."""
    return read_record(_backoff_path(sdir, alias)).get("parked") is True


def park(sdir, alias, reason=None, now=None) -> None:
    """Hold `alias` out of every autolink pass, the boot and restart passes included, until `release`."""
    path = _backoff_path(sdir, alias)
    rec = read_record(path)
    rec.update({"parked": True, "parkedAt": time.time() if now is None else now})
    if reason:
        rec["reason"] = reason
    Path(sdir).mkdir(parents=True, exist_ok=True)
    _store_record(path, rec)


def release(sdir, alias) -> bool:
    """End a park; the rest of the backoff record stays. False when `alias` was not parked."""
    path = _backoff_path(sdir, alias)
    rec = read_record(path)
    if rec.get("parked") is not True:
        return False
    _store_record(path, {k: v for k, v in rec.items() if k not in ("parked", "parkedAt", "reason")})
    return True
