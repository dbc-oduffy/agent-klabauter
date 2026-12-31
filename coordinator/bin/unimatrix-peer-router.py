#!/usr/bin/env python3
"""Per-box peer router: register every Codex thread / agy conversation in peers.json, plus every
live agy leg record, agy presence lock and Codex thread-writer-lock, as its own roster peer and
route messages between any Claude session and any peer, or peer to peer. A discovered peer retires
when its record or lock goes; a peers.json entry wins a name or target clash.

  unimatrix-peer-router.py [--peers FILE] [--sessions-dir DIR] [--state-dir DIR] [--endpoint-dir DIR]
      Serve. Default peers file: <settings home>/unimatrix/peers.json (absent is fine); leg
      records in <settings home>/unimatrix/agy-legs are rescanned every few seconds.
  unimatrix-peer-router.py send [--as NAME] <peer> <text...>
      Ask a peer a question through the running router; prints the labelled reply.
  unimatrix-peer-router.py --restart [--from SRC_DIR] [--dest DIR]
      Refresh the installed scripts from SRC_DIR (default: this script's directory, which must hold
      unimatrix-install.py), then drain and replace the running router on the refreshed code.

The router owns native peer faces, transport faces and far mirrors. Each endpoint has a private
credential and a separate registration under the router PID.
Replies are stamped with provenance (peer contract) and written by the router straight to the
sender's session socket; the receiver's crossSessionInbound=accept setting removes the prompt.
A frame whose sender is itself a registered peer is answered to nobody, so two peers cannot
ping-pong; the `send` path returns the reply on its own connection instead.
Windows uses current-user-only named pipes; POSIX uses private Unix sockets.
"""
from __future__ import annotations  # `--restart` runs under the box's PATH python3, which can be 3.9

import argparse
import asyncio
import concurrent.futures
import contextvars
import errno
import hashlib
import importlib.util
import json
import os
import re
import secrets
import shlex
import socket
import stat
import sys
import threading
import time
import traceback
import uuid
from collections import deque
from collections.abc import Awaitable, Callable
from pathlib import Path
from types import SimpleNamespace

SEND_TIMEOUT = 900
ROUTER_ENDPOINT_SEED = "unimatrix-peer-router"
FRAME_LIMIT = 1 << 22
ACCEPT_READ_SECONDS = 0.05
LEG_SCAN_SECONDS = 2
NATIVE_DISCOVERY_VENDORS = ("mistral", "muse")
ALIAS_DISCOVERY_VENDORS = (*NATIVE_DISCOVERY_VENDORS, "grok", "agy")
FOOTER_ROUTES_FILE = "footer-routes.json"
# Families whose harness has a native message slot (the Codex app-server send_message_to_thread
# route in the peer doctrine); they get the compact envelope, every other family the full one.
NATIVE_MESSAGE_SLOT_VENDORS = ("codex",)
ACK_BODIES = frozenset({
    "", "ok", "okay", "k", "ack", "acked", "ack received", "acknowledged", "got it",
    "thanks", "thank you", "thx", "ty", "understood", "roger", "will do",
    "sounds good", "ok thanks", "okay thanks", "👍"})


_MEMO = {}


def here():
    """Directory holding this script, resolved on first use so import does no filesystem work."""
    if "here" not in _MEMO:
        _MEMO["here"] = Path(__file__).resolve().parent
    return _MEMO["here"]


def _memo_re(key, pattern, flags=0):
    if key not in _MEMO:
        _MEMO[key] = re.compile(pattern, flags)
    return _MEMO[key]


def label_prefix():
    """Reply-label pattern ("[peer] " / "[reply] "), compiled on first use."""
    return _memo_re("label", r"^(\[[^\]]*\]\s*)+")


def _from_agent_trailer():
    return _memo_re("trailer", r"\s*From agent \S+, not the PM\..*$", re.S)


def _compact_reply_trailer():
    return _memo_re("compact_trailer", rf"\s*Reply with: {re.escape(SEND_SCRIPT)} --to .*'<your reply>'$", re.S)


def _load(filename, modname):
    spec = importlib.util.spec_from_file_location(modname, here() / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_SIBLINGS = {}


def _sibling(filename, modname):
    if modname not in _SIBLINGS:
        _SIBLINGS[modname] = _load(filename, modname)
    return _SIBLINGS[modname]


def _drain_queued_sessions() -> list:
    """Run the relay's local `drain` for each session with a non-empty queue file; returns `(session, error)` pairs.

    The relay is loaded in-process by path (no process per session); one session's failure never skips the next."""
    relay = _sibling("unimatrix-relay.py", "unimatrix_relay")
    get_queue = getattr(relay, "_relay_queue", None)
    queue = get_queue() if callable(get_queue) else None
    if queue is None:
        return []
    failures = []
    for path in sorted(queue.queue_dir().glob("*.jsonl")):
        try:
            if path.stat().st_size == 0:
                continue
            relay.drain(path.stem)  # {"ok": False} (no unique live local session): the lines stay queued
        except Exception as e:
            failures.append((path.stem, f"{type(e).__name__}: {e}"))
    return failures


DISCOVERY_CYCLE_RING = 64
DISCOVERY_CYCLE_LOG_CPU_MS = 50
DISCOVERY_FLOOR_SECONDS = 30
ROSTER_PUBLISH_MIN_SECONDS = 10
ROW_SETTLE_NS = 2_000_000_000  # a session file read this soon after its mtime is read again next call; above any file clock tick
KEY_RESTORE_GRACE_SECONDS = 5.0  # a sender holding the pre-restore token is accepted this long
OWED_RETRY_SECONDS = (0.05, 0.1, 0.2, 0.4)
MAX_OWED_REMOVALS = 256
GROK_SWEEP_SECONDS = 30
GROK_NOTICE_GIVE_UP_S = 3600


def _age_text(seconds) -> str:
    """`seconds` as a short wait: whole seconds under two minutes, minutes under two hours, else hours."""
    if seconds < 120:
        return f"{int(seconds)}s"
    if seconds < 7200:
        return f"{int(seconds // 60)} min"
    return f"{int(seconds // 3600)} h"


def _stat_stamp(path) -> tuple | None:
    """`(st_mtime_ns, st_size)` of `path`, or None when it cannot be stat'ed."""
    try:
        st = os.stat(path)
    except (OSError, TypeError, ValueError):
        return None
    return st.st_mtime_ns, st.st_size


_FILE_EVENTS = [0]
_FILE_HOOK_INSTALLED = []


def _install_file_counter() -> None:
    """Install, once per module copy, the process-wide audit hook counting `open` and `sqlite3.connect` events."""
    if _FILE_HOOK_INSTALLED:
        return
    _FILE_HOOK_INSTALLED.append(True)
    counter = _FILE_EVENTS

    def hook(event, args) -> None:
        if event == "open" or event == "sqlite3.connect":
            counter[0] += 1

    sys.addaudithook(hook)


def _cumulative_bytes_read() -> tuple:
    """`(bytes, kind, reason)`: cumulative bytes read, `kind` `syscall` or `disk` (macOS); bytes None with a reason on failure."""
    try:
        if sys.platform.startswith("linux"):
            with open("/proc/self/io", "rb") as f:
                for line in f.read().decode("ascii", "replace").splitlines():
                    if line.startswith("rchar:"):
                        return int(line.split(":", 1)[1]), "syscall", None
            return None, "syscall", "rchar missing from /proc/self/io"
        import ctypes
        if sys.platform == "win32":
            class _IoCounters(ctypes.Structure):
                _fields_ = [(n, ctypes.c_ulonglong) for n in (
                    "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                    "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.GetCurrentProcess.restype = ctypes.c_void_p
            kernel32.GetProcessIoCounters.argtypes = [ctypes.c_void_p, ctypes.POINTER(_IoCounters)]
            counters = _IoCounters()
            if not kernel32.GetProcessIoCounters(kernel32.GetCurrentProcess(), ctypes.byref(counters)):
                return None, "syscall", f"GetProcessIoCounters failed: {ctypes.get_last_error()}"
            return int(counters.ReadTransferCount), "syscall", None
        if sys.platform == "darwin":
            class _RusageInfoV2(ctypes.Structure):
                _fields_ = [("ri_uuid", ctypes.c_ubyte * 16)] + [(n, ctypes.c_uint64) for n in (
                    "ri_user_time", "ri_system_time", "ri_pkg_idle_wkups", "ri_interrupt_wkups", "ri_pageins",
                    "ri_wired_size", "ri_resident_size", "ri_phys_footprint", "ri_proc_start_abstime",
                    "ri_proc_exit_abstime", "ri_child_user_time", "ri_child_system_time",
                    "ri_child_pkg_idle_wkups", "ri_child_interrupt_wkups", "ri_child_pageins",
                    "ri_child_elapsed_abstime", "ri_diskio_bytesread", "ri_diskio_byteswritten")]

            libproc = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
            info = _RusageInfoV2()
            rc = libproc.proc_pid_rusage(ctypes.c_int(os.getpid()), ctypes.c_int(2), ctypes.byref(info))
            if rc != 0:
                return None, "disk", f"proc_pid_rusage failed: {ctypes.get_errno()}"
            return int(info.ri_diskio_bytesread), "disk", None
        return None, "syscall", f"no byte counter on {sys.platform}"
    except Exception as exc:
        kind = "disk" if sys.platform == "darwin" else "syscall"
        return None, kind, f"{type(exc).__name__}: {exc}"


def _discovery_probe() -> tuple:
    """`(cpu_seconds, file_events, bytes_read, bytes_kind, bytes_reason)` at this instant, process-wide."""
    read, kind, reason = _cumulative_bytes_read()
    return time.process_time(), _FILE_EVENTS[0], read, kind, reason


class _ScanAborted(Exception):
    """A discovery scan stopped between records because shutdown was requested."""


class _PhaseMeter:
    """Context manager recording one phase's cpu_ms, files and bytes into `phases[name]` on exit, raise included."""

    def __init__(self, phases: dict, name: str) -> None:
        self.phases, self.name = phases, name

    def __enter__(self) -> "_PhaseMeter":
        self.start = _discovery_probe()
        return self

    def __exit__(self, *exc) -> bool:
        self.phases[self.name] = _probe_delta(self.start, _discovery_probe())
        return False


def _probe_delta(start: tuple, end: tuple) -> dict:
    out = {"cpu_ms": round((end[0] - start[0]) * 1000.0, 3), "files": end[1] - start[1]}
    if start[2] is None or end[2] is None:
        out["bytes"] = None
        out["bytes_reason"] = end[4] or start[4]
    else:
        out["bytes"] = end[2] - start[2]
    out["bytes_kind"] = end[3]
    return out


def _roster():
    """The unimatrix-roster module, loaded on first use."""
    return _sibling("unimatrix-roster.py", "unimatrix_roster")


def _core_module(subname):
    bin_dir = os.path.dirname(os.path.abspath(__file__))
    if "_unimatrix" not in sys.modules and os.path.isdir(os.path.join(bin_dir, "_unimatrix")):
        if bin_dir not in sys.path:
            sys.path.insert(0, bin_dir)
    import importlib
    return importlib.import_module(f"_unimatrix.{subname}")


def _liveness():
    """The liveness module (codex_holder_live), loaded on first use."""
    return _core_module("proc")


def _contract():
    """The peer contract module, loaded on first use."""
    return _core_module("protocol")


def _is_em_row(row, *, legacy=True) -> bool:
    """True for a peers row that may be listed and addressed: role "em", or (when `legacy`) a role-less row with a live EM session record.

    `legacy=False` rejects only an explicit non-EM role; it is the check for rows already admitted in memory."""
    if not isinstance(row, dict):
        return False
    if row.get("role") is not None:
        return row["role"] == "em"
    if not legacy:
        return True
    return bool(_sibling("unimatrix-codex-hook-sessionstart.py", "unimatrix_codex_hook_for_router").legacy_row_is_em(row))


def _box_id_aliases(row) -> list:
    """Every `<stem>.<box alias>` that names a far mirror: the box id (`<name>.machine-a`), its `-lan` and
    `.local` forms and the host spelled in the row's box fields (`.Machine-b.local`), so each roster alias
    reaches the session the listing shows. Empty for a row with no far markers or box."""
    if not isinstance(row, dict) or not any(row.get(k) for k in ("unimatrixRemote", "macSocketPath", "unimatrixBox", "unimatrixFarName")):
        return []
    own = row.get("name")
    if not isinstance(own, str) or "." not in own:
        return []
    stem = own.partition(".")[0]
    far = row.get("unimatrixFarName")
    stems = {stem, *([far.partition(".")[0]] if isinstance(far, str) and far else [])}
    boxes = set()
    for key in ("unimatrixBox", "box", "unimatrixRemote"):
        value = row.get(key)
        if isinstance(value, str) and value.strip():
            boxid = _contract().box_id(value)
            if boxid and not _contract().is_ip_literal(boxid):
                host = value.strip().rpartition("@")[2]
                boxes |= {boxid, f"{boxid}-lan", f"{boxid}.local", host, host.partition(".")[0]}
    return [f"{s}.{b}" for s in sorted(stems) for b in sorted(boxes) if b]


def _transport():
    """The local transport module (sockets, named pipes, process locks), loaded on first use."""
    return _core_module("transport")


def __getattr__(name):
    if name == "PipeServer":
        return _transport().PipeServer
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


_ROUTER_NAME = "unimatrix-peer-router.py"
_SCRIPT_REF = r"unimatrix-[a-z0-9-]+\.py"  # a pattern string, not compiled: import must compile nothing (peer contract)
DRAIN_SECONDS = 30


def code_digest(root=None) -> str:
    """sha256 over the router's script closure and lib/*.py in `root`, the same bytes the installer digests.

    Recorded in router.pid.json at start so an installer can tell a router started on older code from the
    installed copy. Mirrors unimatrix-install.py router_closure_digest."""
    root = Path(root) if root else here()
    seen, todo = set(), [_ROUTER_NAME]
    while todo:
        name = todo.pop()
        if name in seen or name == "unimatrix-install.py":
            continue
        seen.add(name)
        path = root / name
        if path.is_file():
            todo.extend(re.findall(_SCRIPT_REF, path.read_text(encoding="utf-8")))
    names = sorted(seen) + [f"lib/{p.name}" for p in sorted((root / "lib").glob("*.py"))]
    names += sorted(p.relative_to(root).as_posix() for p in (root / "_unimatrix").rglob("*.py") if "__pycache__" not in p.parts)
    h = hashlib.sha256()
    for name in sorted(names):
        try:
            data = (root / name).read_bytes()
        except OSError:
            continue
        h.update(name.encode("utf-8") + b"\0" + data + b"\0")
    return h.hexdigest()


def default_peers_file():
    """The peers file a default invocation reads."""
    return _roster().delivery_settings_home() / "unimatrix" / "peers.json"


def default_legs_dir():
    """Where the agy launch hook writes one leg record per conversation."""
    return _roster().delivery_settings_home() / "unimatrix" / "agy-legs"


MAX_TRANSPORT_ORIGINS = 512
MAX_TRANSPORT_LISTENERS = 64
TRANSPORT_RETURN_WINDOW_SECONDS = 86400
SENDER_REFUSAL_NAME_CAP = 10
NOFILE_TARGET = 65536
NOFILE_OPEN_MAX = 10240
FD_ALARM_INTERVAL_SECONDS = 60
FD_EXHAUSTED_ERRNOS = (errno.EMFILE, errno.ENFILE)
ROUTER_LOG_MAX_BYTES = 8 * 1024 * 1024  # the router log rotates to `.1` past this size


def _raise_nofile_limit(log=None) -> int | None:
    """Raise the soft RLIMIT_NOFILE toward min(hard, 65536) and return the resulting soft limit.

    macOS rejects a soft limit above kern.maxfilesperproc (and RLIM_INFINITY), so a failed raise
    retries once at min(hard, 10240). Returns None where `resource` is unavailable.
    """
    try:
        import resource
    except ImportError:
        return None
    emit = log or (lambda *a: None)
    try:
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    except (ValueError, OSError):
        return None
    ceiling = NOFILE_TARGET if hard == resource.RLIM_INFINITY else min(hard, NOFILE_TARGET)
    for target in (ceiling, min(ceiling, NOFILE_OPEN_MAX)):
        if soft >= target:
            break
        try:
            resource.setrlimit(resource.RLIMIT_NOFILE, (target, hard))
            soft = target
            break
        except (ValueError, OSError) as exc:
            emit("nofile-raise-failed", target, exc)
    try:
        soft = resource.getrlimit(resource.RLIMIT_NOFILE)[0]
    except (ValueError, OSError):
        pass
    emit("nofile-soft-limit", soft)
    return soft


def _current_nofile_soft() -> int:
    try:
        import resource
        soft = resource.getrlimit(resource.RLIMIT_NOFILE)[0]
        if soft != resource.RLIM_INFINITY:
            return int(soft)
    except (ImportError, ValueError, OSError):
        pass
    return NOFILE_TARGET


class _FdBudget:
    """Bounded count of long-lived listener fds (kinds: face, mirror, transport) under the soft NOFILE limit.

    capacity = soft - max(64, soft // 4); the reserve covers transient connects, log files and the ctl socket.
    admit() answers whether one more listener fits; the caller evicts lru_idle() and retries, or sheds.
    """

    def __init__(self, soft_limit: int | None = None, log=None, clock=time.monotonic) -> None:
        self.soft_limit = int(soft_limit) if soft_limit else _current_nofile_soft()
        self.reserve = max(64, self.soft_limit // 4)
        self.capacity = max(1, self.soft_limit - self.reserve)
        self._log = log or (lambda *a: None)
        self._clock = clock
        self._held = {}
        self._last_alarm = None
        self._shed_logged = set()

    @property
    def open_count(self) -> int:
        return len(self._held)

    def holds(self, name) -> bool:
        return name in self._held

    def kind_of(self, name) -> str | None:
        entry = self._held.get(name)
        return entry[0] if entry else None

    def admit(self, kind: str, name: str) -> bool:
        """Register `name` as holding one listener fd; False when the budget is full (caller evicts or sheds)."""
        if name in self._held:
            self._held[name][1] = self._clock()
            return True
        if len(self._held) >= self.capacity:
            return False
        self._held[name] = [kind, self._clock()]
        self._shed_logged.discard(name)
        return True

    def release(self, name: str) -> None:
        self._held.pop(name, None)

    def touch(self, name: str) -> None:
        entry = self._held.get(name)
        if entry is not None:
            entry[1] = self._clock()

    def lru_idle(self, kind_order=("mirror", "face", "transport"), busy=None) -> str | None:
        """Name of the least-recently-touched holder, scanning kinds in `kind_order`; `busy(name)` true skips it."""
        for kind in kind_order:
            candidates = [(entry[1], name) for name, entry in self._held.items()
                          if entry[0] == kind and not (busy and busy(name))]
            if candidates:
                return min(candidates)[1]
        return None

    def shed(self, kind: str, name: str) -> None:
        """Record that one bind was refused; the budget keeps no holder for it. Logged once per name until it is admitted."""
        if name not in self._shed_logged:
            self._shed_logged.add(name)
            self._log("FD-SHED", kind, name)

    def alarm(self, exc) -> bool:
        """Log FD-EMFILE-ALARM at most once per FD_ALARM_INTERVAL_SECONDS; True when a line was written."""
        now = self._clock()
        if self._last_alarm is not None and now - self._last_alarm < FD_ALARM_INTERVAL_SECONDS:
            return False
        self._last_alarm = now
        self._log("FD-EMFILE-ALARM", "open", self.open_count, "capacity", self.capacity, "error", exc)
        return True


def leg_record_live(rec) -> bool:
    """True only when the record's leg pid is alive and still the process that stamped `procStart`.

    A record with no procStart is not shown live: a recycled pid must never revive a dead leg.
    A `mode` other than live (a pending leg only spools) is not live either; an absent mode reads live.
    """
    try:
        return rec.get("mode", "live") == "live" and _leg_process_matches(rec)
    except AttributeError:
        return False


def _leg_process_matches(rec) -> bool:
    """True when the record's pid is alive and still the process that stamped `procStart`; mode is not read."""
    pending_owner = _liveness().agy_pending_owner_state(rec)
    if pending_owner is not None:
        return pending_owner == "live"
    try:
        pid, stamp = int(rec["pid"]), rec.get("procStart")
        if not _roster().pid_alive(pid):
            return False
        if stamp is None:
            return _leg_endpoint_listening(rec)
        return _roster().proc_start(pid) == stamp
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False


def _leg_endpoint_listening(rec) -> bool:
    """True when a POSIX leg record's unix-socket endpoint accepts a connection.

    A leg started before it stamped `procStart` has no stamp to match; a live pid that also holds the
    recorded listener is that leg (a recycled pid holds no such socket). Windows pipes are never probed.
    """
    ep = rec.get("endpoint")
    if os.name == "nt" or not isinstance(ep, str) or not os.path.isabs(ep):
        return False
    s = socket.socket(socket.AF_UNIX)
    s.settimeout(0.2)
    try:
        s.connect(ep)
        return True
    except OSError:
        return False
    finally:
        s.close()


def leg_target_live(legs_dir, target):
    """True when `legs_dir` holds a live leg record for `target` whose agy session does not read dead.

    Same two gates as `load_leg_peers`: an orphaned leg whose agy app is gone is not live, or
    `_repair_faces` respawns a face the reaper keeps reaping.
    """
    try:
        with open(os.path.join(legs_dir, f"{target}.json"), encoding="utf-8") as fh:
            rec = json.load(fh)
        return leg_record_live(rec) and _liveness().agy_session_state(target, rec) != "dead"
    except (OSError, ValueError, TypeError):
        return False


def leg_target_pending(legs_dir, target) -> bool:
    """True when `legs_dir` holds a `mode: pending` leg record for `target` with a matching live process and an agy session not read dead."""
    try:
        with open(os.path.join(legs_dir, f"{target}.json"), encoding="utf-8") as fh:
            rec = json.load(fh)
        return (rec.get("mode") == "pending" and _leg_process_matches(rec)
                and _liveness().agy_session_state(target, rec) != "dead")
    except (OSError, ValueError, TypeError, AttributeError):
        return False


def _remove_dead_pending(path, rec):
    try:
        with _core_module("agy_spool")._locked(Path(path).with_suffix(".start")):
            if json.loads(Path(path).read_bytes()) == rec:
                os.unlink(path)
                return True
    except (OSError, ValueError):
        pass
    return False


def sweep_dead_leg_records(legs_dir) -> list:
    """Unlink each leg record whose leg pid is gone or no longer the process that stamped `procStart`; returns the file names removed.

    A record with no integer pid, or an unreadable one, is left alone. A live pid with no `procStart` is
    a leg still starting, never swept.
    """
    removed = []
    try:
        names = sorted(os.listdir(legs_dir))
    except OSError:
        return removed
    roster = _roster()
    for f in names:
        if not f.endswith(".json"):
            continue
        path = os.path.join(legs_dir, f)
        try:
            with open(path, encoding="utf-8") as fh:
                rec = json.load(fh)
            pid, stamp = rec.get("pid"), rec.get("procStart")
            if _liveness().agy_pending_owner_state(rec) == "dead":
                if _remove_dead_pending(path, rec):
                    removed.append(f)
                continue
            if type(pid) is not int or pid <= 0:
                continue
            if roster.pid_alive(pid):
                try:
                    if stamp is None or roster.proc_start(pid) == stamp:
                        continue
                except OSError:
                    pass  # a zombie or unreadable pid: not the stamped leg
            os.unlink(path)
            removed.append(f)
        except (OSError, ValueError, TypeError, AttributeError, KeyError):
            continue
    return removed


def reap_child_leg_records(legs_dir) -> list:
    """Unlink each leg record whose conversation agy's store proves a subagent child; returns the conversation ids removed. Never raises."""
    try:
        return _core_module("adapters.agy").reap_child_legs(legs_dir)
    except Exception:
        return []


def _stamp_leg_identity(path, rec, name, conv) -> None:
    """Make a live or pending leg record carry the `name` its face answers to and its `conversation`.

    Best effort and idempotent: a hook rewrite that drops the stamp is repaired on the next scan."""
    if rec.get("name") == name and rec.get("conversation") == conv:
        return
    tmp = f"{path}.{os.getpid()}.id.tmp"
    try:
        with _core_module("agy_spool")._locked(Path(path).with_suffix(".start")):
            if json.loads(Path(path).read_bytes()) != rec:
                return
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({**rec, "name": name, "conversation": conv}, fh, separators=(",", ":"))
            os.replace(tmp, path)
    except (OSError, ValueError):
        try:
            os.unlink(tmp)
        except OSError:
            pass


def _router_started_name(rec, conv) -> str | None:
    """The face name a router-started pending leg (pid, no agy_pid) recorded, when it embeds this conversation's hash; else None.

    A peers.json row carries no cwd, so recomputing the name from the record's cwd would rename the face."""
    name = rec.get("name")
    if rec.get("mode") != "pending" or rec.get("pid") is None or rec.get("agy_pid") is not None or not isinstance(name, str):
        return None
    short = hashlib.sha256(conv.encode()).hexdigest()[:10]
    return name if re.fullmatch(rf"agy-[A-Za-z0-9_-]*-{short}-on-[A-Za-z0-9_-]+", name) else None


def _read_agy_address(conv: str, settings_dir: Path | None = None) -> dict | None:
    if not isinstance(conv, str) or not conv or "/" in conv or "\\" in conv or ".." in conv:
        return None
    base = Path(settings_dir) if settings_dir is not None else _roster().delivery_settings_home()
    try:
        row = json.loads((base / "host-sessions" / "agy" / f"{conv}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    if (isinstance(row, dict) and row.get("provider") == "agy"
            and row.get("session_id") == conv and row.get("address_version") == 1
            and "ended_at" not in row and isinstance(row.get("name"), str)
            and _contract().safe_alias(row["name"])):
        return {"name": row["name"], **({"cwd": row["cwd"]} if isinstance(row.get("cwd"), str) and row["cwd"] else {})}
    return None


def load_leg_peers(legs_dir, taken_names=(), taken_targets=(), pending_out=None) -> list:
    """Peers for every live agy leg record in `legs_dir`: name agy-<conversation>, target the conversation.

    A record whose leg is not live (`leg_record_live`), whose agy session reads dead
    (`agy_session_state`: a leaked leg must not revive its face), whose name or conversation is
    already `taken_*` (peers.json wins), or that is unreadable is skipped.
    A `mode: pending` leg with a matching live process is never returned; when `pending_out` is a
    dict it gains name -> peer for each (the leg only spools, so it is listed pending, never ready).
    """
    peers = []
    try:
        names = sorted(os.listdir(legs_dir))
    except OSError:
        return peers
    for f in names:
        if not f.endswith(".json"):
            continue
        try:
            with open(os.path.join(legs_dir, f), encoding="utf-8") as fh:
                rec = json.load(fh)
            # The file is named for its conversation; a record an older launch hook wrote carries no
            # `conversation` key, and dropping it strands a live leg nameless across a router restart.
            conv = rec.get("conversation") or f[:-len(".json")]
        except (OSError, ValueError, TypeError, AttributeError):
            continue
        owner_state = _liveness().agy_pending_owner_state(rec)
        if owner_state == "dead":
            _remove_dead_pending(os.path.join(legs_dir, f), rec)
            continue
        if not isinstance(conv, str) or not conv or conv in taken_targets:
            continue
        live = leg_record_live(rec)
        pending = (not live and pending_out is not None and rec.get("mode") == "pending"
                   and (owner_state == "live" if owner_state is not None else _leg_process_matches(rec)))
        if not live and not pending:
            continue
        if owner_state is None and _liveness().agy_session_state(conv, rec) == "dead":
            continue
        registered = _read_agy_address(conv)
        eff_cwd = rec.get("cwd") or (registered.get("cwd") if registered else None)
        router_name = _router_started_name(rec, conv)
        legacy = readable_peer_name("agy", conv, eff_cwd)
        name = registered["name"] if registered else (router_name or legacy)
        if name in taken_names:
            continue
        _stamp_leg_identity(os.path.join(legs_dir, f), rec, name, conv)
        peer = {"name": name, "vendor": "agy", "target": conv}
        if eff_cwd and not under_agy_config_home(eff_cwd):
            peer["cwd"] = eff_cwd
        if registered is not None:
            legacy_sess = readable_peer_name("agy", conv, None)
            peer["aliases"] = [
                a for a in dict.fromkeys(x for x in (router_name, legacy, legacy_sess, f"agy-{conv}") if x)
                if _contract().safe_alias(a) and a != name
            ]
        if pending:
            pending_out[name] = peer
        else:
            peers.append(peer)
    return peers


def default_codex_locks_dir():
    """Where Codex keeps one writer lock per live thread: $CODEX_HOME (else ~/.codex)/thread-writer-locks."""
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "thread-writer-locks"


def default_presence_dir() -> Path:
    """Where agy keeps one presence lock per live conversation: next to its brain root (AGY_BRAIN_DIR)."""
    return _liveness().agy_presence_dir()


def under_agy_config_home(path) -> bool:
    """True when `path` is the agy config home (~/.gemini) or inside it: agy runs hooks there, so it is no launch dir."""
    try:
        home = os.path.normcase(os.path.abspath(Path.home() / ".gemini"))
        target = os.path.normcase(os.path.abspath(os.fsdecode(path)))
        return target == home or target.startswith(home + os.sep)
    except (OSError, ValueError, TypeError, RuntimeError):
        return False


def readable_peer_name(vendor, target, cwd=None) -> str:
    """Stable routing name carrying vendor, repository, session identity and box.

    An agy cwd under the agy config home is no launch dir: it names the face as if no cwd were known.
    """
    cwd = os.fsdecode(cwd) if isinstance(cwd, (str, os.PathLike)) else ""
    if vendor == "agy" and cwd and under_agy_config_home(cwd):
        cwd = ""
    def clean(value):
        return re.sub(r"[^A-Za-z0-9_-]+", "-", str(value)).strip("-")
    base = str(cwd or "").replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
    if cwd:
        path = Path(cwd)
        # Match the SessionStart hook: a session in repo/Plugins/Feature belongs to repo.
        # Foreign-platform paths still retain their normalized basename as a fallback.
        if path.is_absolute():
            try:
                root = next((p for p in (path, *path.parents) if (p / ".git").exists()), None)
                if root is not None:
                    base = root.name
            except OSError:
                pass
    import hashlib
    short = hashlib.sha256(target.encode()).hexdigest()[:10]
    return f"{vendor}-{clean(base) or 'session'}-{short}-on-{clean(_contract().local_box())}"


def codex_thread_metadata(home, targets=None):
    """Read available identity fields without modifying Codex's database or requiring its newest schema."""
    import sqlite3
    from contextlib import closing
    databases = []
    for db in Path(home).glob("state_*.sqlite"):
        version = re.fullmatch(r"state_(\d+)\.sqlite", db.name)
        if version:
            databases.append((int(version.group(1)), db))
    for _, db in sorted(databases, reverse=True):
        try:
            with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.1)) as conn:
                available = {row[1] for row in conn.execute("PRAGMA table_info(threads)")}
                columns = [name for name in ("id", "cwd", "source", "thread_source", "agent_path")
                           if name in available]
                if "id" not in columns or "cwd" not in columns:
                    continue
                query = "SELECT " + ", ".join(columns) + " FROM threads"
                if targets is None:
                    return {row[0]: dict(zip(columns, row)) for row in conn.execute(query)}
                ids = tuple(targets)
                result = {}
                for start in range(0, len(ids), 500):
                    batch = ids[start:start + 500]
                    selected = query + " WHERE id IN (" + ",".join("?" for _ in batch) + ")"
                    for row in conn.execute(selected, batch):
                        result[row[0]] = dict(zip(columns, row))
                return result
        except (sqlite3.Error, ValueError):
            continue
    return {}


def codex_cwds(home):
    """Thread cwd mapping retained for callers that only need repository names."""
    return {target: row["cwd"] for target, row in codex_thread_metadata(home).items()}


def codex_is_subagent(metadata):
    """Spawned child agents belong to their owner and cannot accept independently queued input."""
    if metadata.get("thread_source") == "subagent":
        return True
    source = metadata.get("source")
    if source == "subagent":
        return True
    if isinstance(source, str):
        try:
            source = json.loads(source)
        except ValueError:
            source = None
    if isinstance(source, dict) and "subagent" in source:
        return True
    path = metadata.get("agent_path")
    return isinstance(path, str) and path.startswith("/root/")


def codex_parent_id(metadata):
    """`source.subagent.thread_spawn.parent_thread_id` of a thread's metadata row, else None."""
    source = metadata.get("source") if isinstance(metadata, dict) else None
    if isinstance(source, str):
        try:
            source = json.loads(source)
        except ValueError:
            return None
    spawn = source.get("subagent") if isinstance(source, dict) else None
    spawn = spawn.get("thread_spawn") if isinstance(spawn, dict) else None
    parent = spawn.get("parent_thread_id") if isinstance(spawn, dict) else None
    return parent if isinstance(parent, str) and parent else None


def codex_root_parent(ident, lookup, max_depth=8):
    """Sendable root above sub-agent `ident`, walking parent_thread_id via `lookup(id) -> metadata row`.

    None when any link is unknown, cyclic, too deep, or the top is not a sendable root.
    """
    seen, current = {ident}, ident
    for _ in range(max_depth):
        row = lookup(current)
        if not isinstance(row, dict) or not row:
            return None
        if not codex_is_subagent(row):
            return current if current != ident and codex_is_sendable_root(row) else None
        current = codex_parent_id(row)
        if not current or current in seen:
            return None
        seen.add(current)
    return None


def codex_is_sendable_root(metadata):
    """Positive local identity evidence only; a held lock/address is not root proof.

    Native source='vscode', thread_source='user', agent_path=NULL is an observed
    root. CLI roots use the same user discriminator. Missing/unknown source,
    child source and contradictory fields are not independently sendable.
    """
    if not isinstance(metadata, dict) or codex_is_subagent(metadata):
        return False
    source = metadata.get('source')
    if isinstance(source, str) and source not in ('cli', 'vscode'):
        try:
            source = json.loads(source)
        except ValueError:
            return False
    if not isinstance(source, str) or source not in ('cli', 'vscode'):
        return False
    if metadata.get('thread_source') not in (None, 'user'):
        return False
    return metadata.get('agent_path') in (None, '/root')


def _host_session_ended(provider, sid) -> bool:
    """True when host-sessions/<provider>/<sid>.json carries ended_at: a positive death witness."""
    path = _roster().delivery_settings_home() / "host-sessions" / provider / f"{sid}.json"
    try:
        row = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(row, dict) and "ended_at" in row


def lock_held(path) -> bool:
    """True while another process holds the lock on `<id>.lock`; a free or unreadable file is not live.

    Delegates to liveness's `agy_presence_held` (one probe): exclusive-probe, so a shared-mode holder
    reads as held; a missing file, an unsafe id or a non-contention lock error reads as not held.
    """
    path = Path(path)
    if not path.name.endswith(".lock"):
        return False
    return _liveness().agy_presence_held(path.name[:-len(".lock")], presence_dir=path.parent)


_ROLLOUT_VERDICTS = {}


def codex_rollout_addressable(home, ident, index):
    """Second gate after codex_is_sendable_root: the thread has a rollout and it is not a sub-agent's.

    `index` is a one-element list holding the scan's rollout_index, built on first need. A thread's
    source never changes, so a verdict backed by a rollout is cached; a missing rollout is not.
    """
    key = (str(home), ident)
    if key in _ROLLOUT_VERDICTS:
        return _ROLLOUT_VERDICTS[key]
    codex = _sibling("unimatrix-peer-codex.py", "unimatrix_peer_codex")
    if not index:
        index.append(codex.rollout_index(home))
    verdict = codex.thread_addressable(ident, home, index[0])
    if ident in index[0]:
        _ROLLOUT_VERDICTS[key] = verdict
    return verdict


def codex_rollout_identity(home, ident, index):
    """Identity from the rollout's first session_meta line, for a thread SQLite has no row for.

    `index` is the scan's one-element rollout_index holder. Returns {} without positive evidence.
    """
    if not index:
        index.append(_sibling("unimatrix-peer-codex.py", "unimatrix_peer_codex").rollout_index(home))
    path = index[0].get(ident)
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            row = json.loads(fh.readline())
    except (OSError, ValueError, TypeError):
        return {}
    payload = row.get("payload") if isinstance(row, dict) and row.get("type") == "session_meta" else None
    source = payload.get("source") if isinstance(payload, dict) else None
    return {"source": source} if source is not None else {}


def load_lock_peers(lock_dir, vendor, taken_names=(), taken_targets=()):
    """Peers for every held `<id>.lock` in `lock_dir`: name <vendor>-<id>, target the id.

    Lock files outlive their holder, so a file nobody holds is stale and skipped; so is a name or
    id already `taken_*` (peers.json wins) and any dotfile.
    """
    peers = []
    try:
        names = sorted(os.listdir(lock_dir))
    except OSError:
        return peers
    held = [f[:-5] for f in names if f.endswith(".lock") and len(f) > 5 and not f.startswith(".")
            and f[:-5] not in taken_targets and lock_held(os.path.join(lock_dir, f))]
    if not held:
        return peers
    home, rollouts = Path(lock_dir).resolve().parent, []
    metadata = codex_thread_metadata(home, held) if vendor == "codex" else {}
    cwds = {target: row["cwd"] for target, row in metadata.items()}
    for ident in held:
        if vendor == "codex" and not codex_is_sendable_root(
                metadata[ident] if ident in metadata else codex_rollout_identity(home, ident, rollouts)):
            continue
        legacy = readable_peer_name(vendor, ident, cwds.get(ident))
        address = None
        registered_agy = None
        if vendor == 'codex':
            try:
                address = _contract().read_codex_address(
                    _roster().delivery_settings_home() / 'host-sessions' / 'codex', ident, socket.gethostname())
            except _contract().PeerConfigError as exc:
                print(f'unimatrix: refusing Codex address: {exc}', file=sys.stderr)
                continue
        elif vendor == "agy":
            registered_agy = _read_agy_address(ident)
        name = address['name'] if address else (registered_agy["name"] if registered_agy else legacy)
        if name in taken_names:
            if address:
                print(f'unimatrix: refusing engine alias conflict: {name}', file=sys.stderr)
            continue
        if vendor == "codex" and not codex_rollout_addressable(home, ident, rollouts):
            continue
        if vendor == "codex" and not address:
            print(f'unimatrix: refusing Codex peer without engine address: {ident}', file=sys.stderr)
            continue
        peer = {"name": name, "vendor": vendor, "target": ident}
        if address:
            peer.update(address)
            peer['aliases'] = [alias for alias in (legacy, f'codex-{ident}') if _contract().safe_alias(alias) and alias != name]
        elif registered_agy:
            peer["aliases"] = [a for a in dict.fromkeys((legacy, f"agy-{ident}")) if _contract().safe_alias(a) and a != name]
        if cwds.get(ident):
            peer["cwd"] = cwds[ident]
        elif registered_agy and registered_agy.get("cwd") and not peer.get("cwd"):
            peer["cwd"] = registered_agy["cwd"]
        if vendor == "codex":
            peer.update(_liveness().codex_thread_holder(home, ident))
        peers.append(peer)
    return peers


SEND_SCRIPT = "unimatrix-send.py"
STALE_CODEX_ERROR = "Codex peer is stale: no live attached process"
NO_REPLY_MARKERS = {"[unimatrix-peer-codex] no reply before timeout",
                    "[unimatrix-peer-grok] no reply before timeout"}
HELD_REPLY = "[unimatrix-router] held behind an unechoed Codex item"
DELIVER_WHEN = "at the start of the peer's next turn"
UNSTEERABLE_REASONS = ("no-adapter", "tui-held")  # a hold with no steer to retry carries no deliver_by


def _with_deliver_when(vendor, receipt) -> dict:
    """Add `deliver_when` to a queued Codex receipt: a message that waits for a Codex turn says so, local send and relay alike."""
    if vendor == "codex" and isinstance(receipt, dict) and receipt.get("queued") is True:
        return {**receipt, "deliver_when": DELIVER_WHEN}
    return receipt


class HeldReply(str):
    """HELD_REPLY that also names the held message's router id in `msg_id`, so the sender can --status it; compares equal to HELD_REPLY."""

    msg_id: "str | None" = None
    wake: dict = {}  # the idle-wake receipt (`idle`, `woke`) of the turn the hold flushed into, when one reported before the reply
    hold_expires_at: "float | None" = None


HELD_CLAIM_STALE_S = 120.0  # mirrors codex_held_spool.CLAIM_STALE_S
INFLIGHT_AGE_BOUND_S = 900  # sized above a Codex turn gap; the doctor's undrained bound reads it
WAKE_RECEIPT_WAIT_S = 1.0  # how long a held reply waits for the idle-wake receipt of the turn its flush started
HOLD_BOUND_S = 120  # how long a held message waits before the mid-turn steer attempt
HOOK_POLL_S = 10.0  # how often a TUI peer's held message is re-checked for a hook claim after the hold bound, until INFLIGHT_AGE_BOUND_S
HOOK_CLAIM_POLL_S = 1.0  # how often a held message's spool row is checked for a hook claim inside the bound wait
WITHDRAW_SEND_TIMEOUT_S = 0.45  # bound on the one withdraw call a send awaits; the reply goes out without what it did not settle
WITHDRAW_POLL_TIMEOUT_S = 1.0  # the same call from the age watch, the bound check and the inbox poll
TURN_RUNNING_WAIT_S = 1.5  # bound on one codex_running question
ABSENT_CONFIRM_S = 5.0  # a withdraw result `absent` is acted on only when a check this much later agrees: the rollout row may not be written yet
HOLD_OVERDUE_OUTCOME = "hold-overdue"  # still held past deliver_by; not lost
AGED_OUTCOME = "inflight-aged-undelivered"
HOLDER_GONE_OUTCOME = "holder-gone"  # `held` row outcome while the receiver's holder process is gone; mirrors message_status.HOLDER_GONE_OUTCOME
QUEUED_LATE_NOTE = "a queued message can reach you long after it was sent; check it still holds before acting on it"


def sent_stamp(received: float) -> str:
    """The UTC send time of a message bound for a Codex queue, as `HH:MM:SSZ`."""
    return time.strftime("%H:%M:%SZ", time.gmtime(received))
LATE_OUTCOME = "queued-late-after-timeout"
DELIVERED_LATE_OUTCOME = "delivered-after-timeout"  # what codex_pending reports for an aged/late id with delivery evidence
DELIVERY_EVIDENCE = ("INJECTED", "HANDED-ON-SEND", "HARVESTED")  # router log tags that prove a message reached the peer
LEASE_WAIT_SECONDS = 1.5  # a tool that only looks who holds router.lock has it for a moment
HELD_EXPIRED_RESTART = "held-expired-router-restart"  # message_status.HELD_EXPIRED_RESTART: closes a held id whose router restarted and whose text was lost
HELD_EXPIRED_DORMANT = "held-expired-dormant"  # invariant: equals message_status.HELD_EXPIRED_DORMANT
DORMANT_HOLD_S = 86400  # seconds; bounds both a dormant hold from `received` and the binding mtime age that still counts as dormant
HELD_SPOOL_DIR = "held-spool"
HELD_BACKLOG_TAIL_BYTES = 8 << 20  # one startup read of the journal / router log never exceeds this tail
def inbound_log_re() -> "re.Pattern[str]":
    """Router-log INBOUND line pattern, compiled on first use."""
    return _memo_re("inbound_log", r"INBOUND (\S+) (\S+) from=(\S+)")


HANDED_ON_SEND = "handed-on-send"
BOX_HISTORY_BOUND = UNDELIVERED_BOUND = 20  # resend store, reported undelivered ids and aged-while-sending ids each keep this many
STRANDED_REPLY = "[unimatrix-peer-codex] queued item stranded"  # unimatrix-peer-codex.py STRANDED
NOT_HANDED_PREFIXES = ("[unimatrix-peer-agy] not handed off", "not handed off:",
                       # external-constraint: a peer on an older build still refuses with these prefixes
                       "[unimatrix-peer-agy] not delivered", "[unimatrix-peer-agy] delivery failed", "delivery failed:")


_MIRROR_MARKERS = ("unimatrixRemote", "macSocketPath", "unimatrixMirror", "farPid")


def _is_retitled_claude(row) -> bool:
    """True for a local Claude row whose harness `name` is a title (nameSource neither derived nor absent)."""
    return (isinstance(row, dict) and row.get("vendor") in (None, "claude")
            and row.get("nameSource") not in (None, "derived") and not any(row.get(k) for k in _MIRROR_MARKERS))


def _projection_alias(row) -> list:
    """The `<folder>-<4 hex>` address a minted row also answers to when its minted name came from the memo."""
    alias = row.get("unimatrixProjectedAlias") if isinstance(row, dict) else None
    return [alias] if isinstance(alias, str) and alias and _contract().safe_alias(alias) else []


def _push_only_mirror(entry) -> bool:
    """True for a relay-pushed mirror row: a socket forwarding onto the far relay's push channel, no bridge behind it."""
    return bool(entry.get("unimatrixMirror")) and not (entry.get("unimatrixRemote") or entry.get("macSocketPath"))


def _session_ids(entry) -> frozenset:
    """The identifiers a row can name its session by: target and sessionId, the latter also without its `peer-<vendor>-` prefix.

    A bridge mirror copies the far row's target; a relay-pushed mirror of the same leg carries only the sessionId."""
    ids = set()
    for key in ("target", "sessionId"):
        value = entry.get(key)
        if isinstance(value, str) and value:
            ids.add(value)
            ids.add(re.sub(r"^peer-[a-z]+-", "", value))
    return frozenset(ids)


def _relayed_mirror(entry) -> bool:
    """True for a pushed mirror whose registered name already carries another box's label: a far box relaying a
    session it only mirrors (Machine-b pushing back its tunnel-labelled copy of a Machine-a session)."""
    registered = entry.get("unimatrixMirrorName")
    if entry.get("unimatrixMirror") is not True or not isinstance(registered, str) or "." not in registered:
        return False
    pusher = str(entry.get("unimatrixBox") or entry.get("unimatrixClient") or "")
    pusher = pusher[:-len(".local")] if pusher.lower().endswith(".local") else pusher
    pusher = re.sub(r"[^A-Za-z0-9_-]+", "-", pusher).strip("-").lower()
    return bool(pusher) and registered.rpartition(".")[2].lower() != pusher


def _collapse_owners(carriers) -> list:
    """(endpoint, owner) per carrier row, rows of one session sharing one owner.

    Two rows are one session when they share an identifier and their stamped vendors agree or one row is
    unstamped (a relay-pushed mirror carries none). Rows sharing no identifier stay distinct owners."""
    parent = list(range(len(carriers)))

    def find(i) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    vendors = {i: {v} if (v := carriers[i][1]) else set() for i in range(len(carriers))}
    for i, (_, vendor_i, ids_i, owner_i) in enumerate(carriers):
        for j in range(i):
            _, vendor_j, ids_j, owner_j = carriers[j]
            ri, rj = find(i), find(j)
            if ri == rj:
                continue
            if owner_i == owner_j or (ids_i & ids_j and len(vendors[ri] | vendors[rj]) <= 1):
                parent[ri] = rj
                vendors[rj] |= vendors[ri]
    return [(ep, carriers[find(i)][3]) for i, (ep, _, _, _) in enumerate(carriers)]


def _far_alias_is_stale(entry):
    """True when `entry` is a Claude mirror registered under another far session's name.

    A mirror is named `<far name>.<box>`; one whose registered name derives from a different far
    name holds a stale far-name mapping, so whichever of its two names an address matched, the
    frame would land on the session the other name denotes. Codex/agy mirrors keep their readable
    aliases and are exempt.
    """
    far, own = entry.get("unimatrixFarName"), entry.get("name")
    if (entry.get("vendor") in ("codex", "agy") or not any(entry.get(key) for key in _MIRROR_MARKERS)
            or not isinstance(far, str) or not isinstance(own, str)):
        return False
    return own.partition(".")[0] not in (far.partition(".")[0], far.replace(".", "-"))


def _ref_contradicts_session(entry, name):
    """True when `name` ends in a `[ref]` and the row it matched by that name is not the session the ref names.

    A ref is the first six hex digits of the session id; a row with no session id cannot prove it.
    """
    m = _memo_re("name_ref", r"^.+ \[([0-9a-f]{6})\]$").match(name)
    return bool(m) and not str(entry.get("sessionId") or "").lower().startswith(m.group(1))


def not_handed(reply) -> bool:
    """True when an adapter reply says the message was not handed to the peer."""
    return str(reply or "").lstrip().startswith(NOT_HANDED_PREFIXES)


def queue_full_reply_re() -> "re.Pattern[str]":
    """Adapter queue-full reply pattern, compiled on first use."""
    return _memo_re("queue_full_reply", r"not handed off: queue-full \((\d+)\)")


RECONCILE_BOUND_S = 2  # whole-call bound on the one reconcile a queue-full refusal triggers


def _queue_full_depth(reply) -> "int | None":
    """The queue cap a Codex reply reports (a `queue_full` dict or the adapter's `not handed off: queue-full (<cap>)` string), else None."""
    if isinstance(reply, dict):
        depth = reply.get("depth")
        return depth if reply.get("queue_full") is True and isinstance(depth, int) else None
    found = queue_full_reply_re().search(reply) if isinstance(reply, str) else None
    return int(found.group(1)) if found else None


def _native_receipt(peer, reply) -> dict:
    """Receipt row for a native-vendor adapter reply: ok on a queued/written flag with a msg_id or an accepted native push, a queue-full refusal naming its fallback route, else a refusal."""
    depth = _queue_full_depth(reply)
    if depth is not None:
        return {"ok": False, "error": f"not handed off: queue-full ({depth})", "state": "queue-full",
                "depth": depth, "fallback": f"unimatrix-inbox memo to {peer}"}
    if isinstance(reply, dict) and reply.get("ok") is not False:
        has_id = isinstance(reply.get("msg_id"), str) and bool(reply["msg_id"].strip())
        native_push = reply.get("written") is True and reply.get("delivery_state") == "delivered-native"
        for state in ("queued", "written"):
            if reply.get(state) is True and (has_id or (state == "written" and native_push)):
                receipt = {"ok": True, state: True}
                if has_id:
                    receipt["msg_id"] = reply["msg_id"]
                if isinstance(reply.get("delivery_state"), str) and reply["delivery_state"].strip():
                    receipt["delivery_state"] = reply["delivery_state"]
                if state == "queued":
                    for key in ("custody", "delivers_on"):
                        if isinstance(reply.get(key), str) and reply[key].strip():
                            receipt[key] = reply[key]
                return receipt
    reason = reply if not_handed(reply) else f"delivery to {peer} returned no native receipt"
    return {"ok": False, "error": reason}


def _sender_role() -> object:
    """The sender-role contract module, loaded on first use."""
    return _core_module("sender_role")


def role_line(role) -> str:
    """`[Unimatrix sender role: group-em, verified]` or `[..., UNVERIFIED: <reason>]` for a verdict dict, else ''."""
    if not isinstance(role, dict) or not role.get("role"):
        return ""
    name = re.sub(r"[^\w.-]", "?", str(role["role"]))
    if role.get("status") == "verified":
        return f"[Unimatrix sender role: {name}, verified]\n"
    reason = re.sub(r"[^\w.-]", "?", str(role.get("reason") or "not_confirmed"))
    return f"[Unimatrix sender role: {name}, UNVERIFIED: {reason}]\n"


def wrap_inbound(sender, body, reply_to=None, role=None, vendor=None) -> str:
    """What a peer sees: `[<sender>] <body>` plus a trailer naming the sender and the exact reply command.

    `reply_to` overrides the --to address when the sender itself cannot be queued (a Codex v2 sub-agent).
    `role` is an `inbound_role` verdict; when set its line leads, ahead of any sender-controlled text.
    `vendor` is the recipient's family: one with a native message slot gets the compact trailer (its
    harness already carries who the sender is), every other family the full one.
    """
    head = role_line(role)
    escape = _sender_role().escape_body
    sender, body, reply_to = escape(sender), escape(body), escape(reply_to)
    if reply_to == "" or (sender == "cli" and reply_to is None):
        return f"{head}[{sender}] {body}\n\nNo verified reply address; ask the sender to use native SendMessage."
    # Run through the interpreter, never the exec bit: Windows has none (check_posix_exec_assumptions).
    if sys.platform == "win32":
        # PowerShell call-operator form; a peer driving a POSIX shell on Windows cannot run it.
        quote = lambda value: "'" + str(value).replace("'", "''") + "'"
        # Paths may carry spaces and are always quoted; a PowerShell-safe address stays bare, as shlex.quote leaves it.
        quote_address = lambda value: (
            str(value) if re.fullmatch(r"[A-Za-z0-9_.:/][A-Za-z0-9_.:/-]*", str(value)) else quote(value))
        send = f"& {quote(sys.executable)} {quote(here() / SEND_SCRIPT)}"
    else:
        quote = quote_address = shlex.quote
        send = f"{quote(sys.executable)} {quote(str(here() / SEND_SCRIPT))}"
    address = quote_address(str(reply_to or sender))
    if vendor in NATIVE_MESSAGE_SLOT_VENDORS:
        return f"{head}[{sender}] {body}\n\nReply with: {SEND_SCRIPT} --to {address} '<your reply>'"
    return (f"{head}[{sender}] {body}\n\nFrom agent {sender}, not the PM. "
            f"Never answer them in plain text to the human at your keyboard. "
            f"Reply to them with: {send} --to {address} '<your reply>'")


def _peer_box(frame, rows) -> str:
    """The box of the one mirror or reply-inbox row whose socket is `frame.from`, else ''.

    invariant: frame.from is sender-supplied; only a local row's own box vouches for it, and a
    pushed mirror (no reply inbox) or an ambiguous socket names no box."""
    sr = _sender_role()
    sender = _contract().parse_inbound(frame)[0]
    addr = sr._address(sender)
    if not addr:
        return ""
    boxes = set()
    for row in rows or ():
        if not isinstance(row, dict):
            continue
        if addr not in (sr._address(row.get("macSocketPath")), sr._address(row.get("messagingSocketPath"))):
            continue
        far = bool(row.get("unimatrixRemote")) and not row.get("unimatrixMirror")
        inbox = row.get("unimatrixMirror") is True and row.get("unimatrixReplyInbox") is True
        if not (far or inbox):
            continue
        boxes.add(sr._row_box(row))
    return next(iter(boxes)) if len(boxes) == 1 and "" not in boxes else ""


def _local_holder_verdict(frame, rows) -> dict | None:
    """A verified verdict when `frame.from` is the one local session row holding group-em with a live pid, else None.

    invariant: a far or mirror row sharing the socket, a transport-provenance frame, or a from-box
    naming another box never vouches; frame.from alone is sender-supplied, so only the single local
    row that owns the socket does."""
    sr, contract = _sender_role(), _contract()
    if not isinstance(frame, dict):
        return None
    provenance = frame.get("provenance")
    if isinstance(provenance, dict) and provenance.get("vendor") == "transport":
        return None
    local = contract.local_box()
    claimed_box = contract.inbound_box(frame)
    if claimed_box and contract.box_id(claimed_box) != contract.box_id(local):
        return None
    addr = sr._address(contract.parse_inbound(frame)[0])
    if not addr:
        return None
    matches = [row for row in rows or () if isinstance(row, dict)
               and addr in (sr._address(row.get("macSocketPath")), sr._address(row.get("messagingSocketPath")))]
    if len(matches) != 1:
        return None
    row = matches[0]
    if row.get("unimatrixRemote") or row.get("unimatrixMirror") or row.get(sr.ROLE_FIELD) != "group-em":
        return None
    pid = row.get("pid")
    if type(pid) is not int or pid <= 0 or not _roster().pid_alive(pid):
        return None
    return {"role": "group-em", "status": "verified", "reason": "roster", "box": contract.box_id(local)}


def inbound_role(frame, rows, now=None) -> dict | None:
    """The role verdict a router shows for an inbound frame, or None when no role is in play.

    Verified only when the router's own recomputation from `rows` AND the boundary's `senderRole`
    both say verified for the same box, or (no boundary verdict) when `frame.from` is the one local
    session row holding group-em; a boundary unverified keeps its reason; a far or mirror sender
    recomputed verified with no boundary verdict is unverified / no_authenticated_peer."""
    sr, contract = _sender_role(), _contract()
    raw = frame.get("senderRole") if isinstance(frame, dict) else None
    boundary = None
    if isinstance(raw, dict) and raw.get("role") == "group-em":
        reason = raw.get("reason") if raw.get("reason") in sr.REASONS else "not_confirmed"
        boundary = {"role": "group-em", "status": "verified" if raw.get("status") == "verified" else "unverified",
                    "reason": reason, "box": str(raw.get("box") or "")}
    peer_box = _peer_box(frame, rows)
    mine = sr.sender_role(frame, rows, peer_box, now=now)
    if boundary is None:
        local = _local_holder_verdict(frame, rows)
        if local is not None:
            return local
        if mine is not None and mine["status"] == "verified":
            return {**mine, "status": "unverified", "reason": "no_authenticated_peer"}
        return mine
    if boundary["status"] != "verified":
        return boundary
    same_box = mine is not None and boundary["box"] and contract.box_id(boundary["box"]) == mine["box"]
    if mine is not None and mine["status"] == "verified" and same_box:
        return mine
    if mine is not None and mine["status"] != "verified":
        reason = mine["reason"]
    else:
        reason = "no_authenticated_peer" if not peer_box else "not_confirmed"
    return {"role": "group-em", "status": "unverified", "reason": reason, "box": boundary["box"] or peer_box}


def relayed_role(sender, sender_endpoint, rows, box) -> dict | None:
    """A role verdict for a transport-forwarded message when the original sender claims or holds Group EM, else None.

    Verified (roster) only when `sender_endpoint` matches exactly one non-mirror group-em row that is live (local:
    live pid; far: fresh roster stamp); a name claim, a name-only match, or a dead, stale or mirror holder is
    unverified / relayed_by_transport_face with `VERIFY_HINT`."""
    sr = _sender_role()
    holds = False
    verified = False
    addr = sr._address(sender_endpoint)
    matches = [row for row in rows or () if isinstance(row, dict) and addr
               and addr in (sr._address(row.get("macSocketPath")), sr._address(row.get("messagingSocketPath")))]
    for row in rows or ():
        if not isinstance(row, dict) or row.get(sr.ROLE_FIELD) != "group-em":
            continue
        if addr:
            holds = holds or addr in (sr._address(row.get("macSocketPath")), sr._address(row.get("messagingSocketPath")))
        else:
            holds = holds or sender in (row.get("name"), row.get("unimatrixFarName"))
    if len(matches) == 1 and matches[0].get(sr.ROLE_FIELD) == "group-em" and not matches[0].get("unimatrixMirror"):
        row = matches[0]
        if row.get("unimatrixRemote"):
            verified = sr._fresh(row, None)
        else:
            pid = row.get("pid")
            verified = type(pid) is int and pid > 0 and _roster().pid_alive(pid)
    if verified:
        return {"role": "group-em", "status": "verified", "reason": "roster", "box": box}
    if not (holds or sr._claims_role(sender)):
        return None
    return {"role": "group-em", "status": "unverified", "reason": "relayed_by_transport_face", "box": box,
            "hint": sr.VERIFY_HINT}


def far_session_name(name) -> str:
    """The address a far Claude's SendMessage resolves for `name`: the roster's own `labelled` spelling of this box,
    or for a cloud session the name its door gave it."""
    door = _core_module("cloud_door")
    if door.configured():
        row = next((e for e in _roster().session_entries() if e.get("name") == name), None)
        return f"{door.mirror_name(row) if row else _roster().bare_name(name)}.{door.label()}"
    return _roster().labelled(name, socket.gethostname())


def routable_from(frame, name):
    """`frame` with the wrapper's reply address (`from="uds:<face endpoint>"`) replaced by `name`.

    A face endpoint is this box's own socket or pipe, unroutable from a far box; a session name routes
    through that box's mirror. `frame["from"]` stays: the local harness checks it against the face."""
    out = dict(frame)
    msg = out.get("message")
    if isinstance(msg, dict) and isinstance(msg.get("content"), str):
        safe = str(name).replace('"', "'")
        out["message"] = {**msg, "content": re.sub(r'(<cross-session-message from=")uds:[^"]*"',
                                                    lambda m: f'{m.group(1)}{safe}"', msg["content"], count=1)}
    return out


def _wire_frame(frame):
    return json.dumps(frame).encode("utf-8")


def _receipt(reached, frame, far):
    """`reached` / `reached_box` receipt fields for the session a send resolved to; {} when none."""
    result = {"reached": reached[0], "reached_box": reached[1]} if reached and reached[0] else {}
    if far:
        result["wire_digest"] = hashlib.sha256(_wire_frame(frame)).hexdigest()
    return result


TRANSPORT_HOP_LIMIT = 2
MAX_DIRECT_REPLIES = 256
SLOT_RECEIVERS = frozenset({"slot", "slot-admission"})  # receivers that name the slot-admission role
SLOT_ROLE = "group-em"
ROLL_CALL_PARTY_PREFIX = "roll-call-"


def _hop_marker():
    return _memo_re("hop_marker", r"\s*\[(?:forwarded message from (?P<fwd>[^\]]*)|(?P<via>[^\]]*) via Unimatrix transport)\]")


def hop_chain(body):
    """The names that already relayed `body`, from its leading relay markers, outermost first."""
    chain, pos = [], 0
    while (m := _hop_marker().match(str(body), pos)):
        chain.append((m.group("fwd") if m.group("fwd") is not None else m.group("via")).strip())
        pos = m.end()
    return chain


def hop_count(body):
    """How many transport relay markers lead `body`: each forward wraps the body in another."""
    return len(hop_chain(body))


def is_ack(text):
    """True for an empty body or a bare acknowledgement ("ok", "got it", "thanks!"), which nobody answers."""
    t = _from_agent_trailer().sub("", str(text))
    t = _compact_reply_trailer().sub("", t)
    t = " ".join(t.lower().split())
    t = label_prefix().sub("", t).strip(" .!?,;:-")
    return t in ACK_BODIES


def default_state_dir():
    return _roster().delivery_settings_home() / "unimatrix" / "router"


def endpoint_path(seed, endpoint_dir=None):
    """Endpoint for `seed`: roster.local_endpoint, or <endpoint_dir>/<hash>.sock when overridden."""
    if endpoint_dir and sys.platform == "win32":
        seed = f"{os.path.abspath(endpoint_dir)}:{seed}"
    ep = _roster().local_endpoint(seed)
    if endpoint_dir and sys.platform != "win32":
        return os.path.join(endpoint_dir, os.path.basename(ep))
    return ep


def peer_endpoint(name, endpoint_dir=None):
    return endpoint_path(f"unimatrix-peer-{name}", endpoint_dir)


def _private_dir(path):
    os.makedirs(path, mode=0o700, exist_ok=True)


def request_line(endpoint, request, timeout=SEND_TIMEOUT, prefix=b"") -> dict:
    """Send one JSON line (after optional raw `prefix` lines, e.g. an auth frame) and return the one-line JSON answer."""
    payload = prefix + (json.dumps(request) + "\n").encode("utf-8")
    if _transport().is_pipe(endpoint):
        raw = _transport().pipe_exchange(endpoint, payload, timeout)
        return json.loads(raw.split(b"\n", 1)[0] or b'{"ok":false,"error":"closed"}')
    s = socket.socket(socket.AF_UNIX)
    s.settimeout(timeout)
    try:
        s.connect(endpoint)
        s.sendall(payload)
        s.shutdown(socket.SHUT_WR)
        buf = b""
        while b"\n" not in buf:
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
    finally:
        s.close()
    return json.loads(buf.split(b"\n", 1)[0] or b'{"ok":false,"error":"closed"}')


async def start_private_server(handler, endpoint):
    """Serve `handler` on a private local endpoint (current-user-only pipe or 0600 socket)."""
    return await _transport().start_server(handler, endpoint, FRAME_LIMIT)


def _no_pause() -> None:
    """Default for ROTATE_PAUSE_HOOK."""


# Called between "face accepted {old,new}" and "key file replaced"; tests swap it to pause there.
ROTATE_PAUSE_HOOK = _no_pause

MAX_GRACE_S = 3600


def native_projection(peer) -> dict:
    """The `target` and safe `aliases` a Muse, Vibe or Grok face publishes so far boxes resolve its alternate addresses."""
    return {"target": peer["target"],
            "aliases": [a for a in peer.get("aliases", []) if _contract().safe_alias(a) and a != peer.get("name")]}


def _registration_cwd(cwd, sessions_dir) -> str:
    """The registry row's cwd: `cwd`, else the process cwd, else `sessions_dir` or HOME when the process cwd was deleted."""
    if cwd:
        return cwd
    try:
        return os.getcwd()
    except OSError:
        return sessions_dir if sessions_dir and os.path.isdir(sessions_dir) else os.path.expanduser("~")


class Registration:
    """A registry entry plus its 0600 key file for one endpoint, keyed by the writing pid."""

    def __init__(self, name, endpoint, sessions_dir, cwd=None, vendor=None, peer=None, leg_mode=None,
                 owner_start=None) -> None:
        native_target = None
        if vendor == 'codex':
            native_target = peer.get('target') if isinstance(peer, dict) else None
            if (not isinstance(peer, dict) or peer.get('vendor') != 'codex' or peer.get('name') != name
                    or not isinstance(native_target, str)
                    or not re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', native_target)
                    or peer.get('session_id') not in (None, native_target)):
                raise ValueError('Codex face requires its accepted peer native target UUID')
        self.pid = os.getpid()
        self.endpoint = endpoint
        self.sessions_dir = sessions_dir
        self.token = secrets.token_hex(16)
        self._previous = (None, 0.0)  # (old token, monotonic deadline)
        self._rotate_lock = threading.Lock()
        self.retired = False
        self.entry_error = None
        tag ="." + hashlib.sha256(name.encode("utf-8")).hexdigest()[:16] if owner_start else ""
        self.entry = os.path.join(sessions_dir, f"{self.pid}{tag}.json")
        self.key = os.path.join(sessions_dir, _roster().key_name(self.pid, endpoint))
        now = int(time.time() * 1000)
        self.data = {
            "pid": self.pid, "sessionId": f"peer-{name}-{self.pid}", "cwd": _registration_cwd(cwd, sessions_dir),
            "startedAt": now, "procStart": owner_start or _roster().proc_start(self.pid), "peerProtocol": 1,
            "peerFeatures": [], "kind": "interactive", "entrypoint": "cli",
            "pidDomain": _roster().pid_domain(), "messagingSocketPath": endpoint, "name": name,
            "nameSource": "derived", "nameSince": now, "status": "idle", "updatedAt": now,
            "statusUpdatedAt": now,
            "vendor": vendor or "unknown", "box": _contract().local_box(),
        }
        if leg_mode:
            self.data["leg_mode"] = leg_mode
        if native_target is not None:
            # Explicit router-owned binding, also for legacy display names.
            # Do not invent an engine-owned alias, role or parent identity.
            self.data['target'] = native_target
            # invariant: the face carries the peer row's recorded holder, so `registry_liveness.peer_gone` judges the
            # face as the router judges the row; a `codex --remote` TUI leaves its thread lock to an app-server.
            self.data.update({k: peer[k] for k in ('codexPid', 'codexProcStart') if k in peer})
        if isinstance(peer, dict) and 'address_version' in peer:
            address = _contract().owned_codex_address(peer, peer.get('target'))
            if vendor != 'codex' or address['name'] != name:
                raise _contract().PeerConfigError('face does not match engine-owned Codex address')
            self.data.update(address, target=peer['target'], aliases=list(peer.get('aliases', [])), nameSource='engine')
        elif vendor in ALIAS_DISCOVERY_VENDORS and isinstance(peer, dict) and peer.get('target'):
            self.data.update(native_projection(peer))
        host_pid = peer.get('pid') if isinstance(peer, dict) and vendor == 'grok' else None
        if type(host_pid) is int and host_pid > 0:
            try:
                self.data.update(hostPid=host_pid, hostProcStart=_roster().proc_start(host_pid))
            except OSError:
                self.data.update(hostPid=host_pid)

    def _key_data(self) -> dict:
        return {"peerToken": self.token, ("procStartFt" if sys.platform == "win32" else "procStart"): self.data["procStart"],
                "pidDomain": self.data["pidDomain"]}

    def write(self) -> None:
        _private_dir(self.sessions_dir)
        _roster().write_peer_key(self.key, self._key_data())
        _roster().write_json_atomic(self.entry, self.data)

    def write_once(self) -> "PermissionError | None":
        """`write` with one attempt per file and no sleep.

        A file a reader holds does not stop the other; returns the refusal, and `entry_error` keeps the entry's own."""
        _private_dir(self.sessions_dir)
        key_error = self.entry_error = None
        try:
            _roster().write_peer_key(self.key, self._key_data())
        except PermissionError as exc:
            key_error = exc
        tmp = f"{self.entry}.tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(self.data, fh, separators=(",", ":"))
            os.replace(tmp, self.entry)
        except PermissionError as exc:
            self.entry_error = exc
        finally:
            _unlink(tmp)
        return self.entry_error or key_error

    def adopt_disk_token(self) -> None:
        """Take the token the key file already holds, so a key that cannot be replaced yet still authorizes."""
        try:
            token = json.loads(Path(self.key).read_text(encoding="utf-8"))["peerToken"]
        except (OSError, ValueError, KeyError, TypeError):
            return
        if isinstance(token, str) and token:
            self.token = token

    def accepts(self, token) -> bool:
        """True for the current token, or the previous one until its monotonic grace deadline."""
        if not isinstance(token, str):
            return False
        if secrets.compare_digest(token.encode("utf-8"), self.token.encode("utf-8")):
            return True
        previous, deadline = self._previous
        return (previous is not None and time.monotonic() < deadline
                and secrets.compare_digest(token.encode("utf-8"), previous.encode("utf-8")))

    def refusal(self, token) -> str:
        """The refusal text for a rejected `token`: which side's authorization failed, and the command that clears it."""
        try:
            raw = Path(self.key).read_text(encoding="utf-8").strip()
            try:
                parsed = json.loads(raw)
                on_disk = parsed.get("peerToken") if isinstance(parsed, dict) else None
            except ValueError:
                on_disk = raw
        except OSError:
            on_disk = None
        if not isinstance(token, str) or not token:
            side = ("sender side: no token presented; the router could not read this face's key "
                    f"under {self.sessions_dir}")
        elif not isinstance(on_disk, str) or not on_disk:
            side = f"face side: key file {self.key} is unreadable"
        elif not secrets.compare_digest(on_disk.encode("utf-8"), self.token.encode("utf-8")):
            side = f"face side: key file {self.key} disagrees with the live token"
        else:
            side = "sender side: the token held is stale (rotated or from an older face)"
        return (f"not handed off: auth ({side}); clear: "
                f'"{sys.executable}" "{here() / _ROUTER_NAME}" --restart')

    def rotate(self, grace_s) -> float:
        """Mint a new token, accept {old,new} first, then replace the key file; returns the wall-clock grace deadline.

        The old token stays accepted until `grace_s` after the file replacement, so a sender
        holding either file state is never refused before grace ends.
        """
        with self._rotate_lock:
            if self.retired:
                raise ValueError("face registration retired")
            old, old_previous = self.token, self._previous
            self._previous = (old, float("inf"))
            self.token = secrets.token_hex(16)
            try:
                ROTATE_PAUSE_HOOK()
                for attempt in range(5):
                    try:
                        _roster().write_peer_key(self.key, self._key_data())
                        break
                    except PermissionError:  # Windows: a reader holds the key open for a moment
                        if attempt == 4:
                            raise
                        time.sleep(0.02)
            except BaseException:
                self.token, self._previous = old, old_previous
                raise
            self._previous = (old, time.monotonic() + grace_s)
            return time.time() + grace_s

    def supersede_others(self) -> list:
        """Retire every other registry entry on this endpoint (newest registration wins); returns the retired pids.

        A pipe name compares case-insensitively. Only the entry and key files go; the older owner's process is
        never signalled, and a registration missing its `unimatrixRouterPid` stamp is not a router face and stays.
        """
        fold = (lambda s: s.lower()) if _transport().is_pipe(self.endpoint) or sys.platform == "win32" else (lambda s: s)
        mine, retired = fold(self.endpoint), []
        try:
            names = sorted(os.listdir(self.sessions_dir))
        except OSError:
            return retired
        for fname in names:
            path = os.path.join(self.sessions_dir, fname)
            if not fname.endswith(".json") or path == self.entry:
                continue
            try:
                with open(path, encoding="utf-8") as fh:
                    entry = json.load(fh)
            except (OSError, ValueError):
                continue
            if (not isinstance(entry, dict) or entry.get("unimatrixRouterPid") is None
                    or not isinstance(entry.get("messagingSocketPath"), str)
                    or fold(entry["messagingSocketPath"]) != mine):
                continue
            pid = entry.get("pid")
            for stale in (path, os.path.join(self.sessions_dir, _roster().key_name(pid, entry["messagingSocketPath"]))):
                try:
                    os.unlink(stale)
                except OSError:
                    pass
            retired.append(pid)
        return retired

    def retire(self):
        with self._rotate_lock:
            self.retired = True
            self.remove()

    def remove(self):
        for p in (self.entry, self.key):
            try:
                os.unlink(p)
            except FileNotFoundError:
                pass


class HostedFace:
    def __init__(self, registration):
        self.reg = registration
        self.pid = registration.pid
        self.server = None
        self.socket_id = None

    def poll(self):
        if self.server is None:
            return 1
        if self.socket_id is None:
            return 1 if self.server.closed else None
        if not self.server.is_serving():
            return 1
        try:
            info = os.lstat(self.reg.endpoint)
        except FileNotFoundError:
            return 1
        return None if self.socket_id == (info.st_dev, info.st_ino) else 1

    def close(self):
        if self.server is None:
            return
        owned = self.socket_id is not None and self.poll() is None
        self.server.close()
        self.server = None
        if owned:
            _unlink(self.reg.endpoint)


# ------------------------------------------------------------------ face (registration child)

#: A face's router request deadline; the relay's ack read waits strictly longer (unimatrix-relay.py FACE_ACK_DEADLINE_S).
FACE_ROUTER_REQUEST_S = 15

FACE_FRAME_IDLE_S = 0.25

#: invariant: a delivery task starts this long after its ack is returned, so the face writes its line and closes the
#: client before any synchronous work in the delivery blocks the router loop.
FACE_ACK_GRACE_S = 0.05


def _frame_complete(buf) -> bool:
    """True when `buf` ends in a whole JSON frame line that is not the auth header."""
    lines = [line for line in buf.splitlines() if line.strip()]
    if not lines:
        return False
    try:
        last = json.loads(lines[-1])
    except ValueError:
        return False
    return isinstance(last, dict) and last.get("type") != "auth"


async def _read_request(reader, endpoint) -> bytes:
    """The sender's bytes up to EOF, or up to a whole frame followed by FACE_FRAME_IDLE_S of silence.

    A sender that writes one frame and waits for the answer (no half-close) is served instead of timing out."""
    if _transport().is_pipe(endpoint):
        return await reader.read()
    buf = b""
    while True:
        try:
            chunk = await asyncio.wait_for(reader.read(65536), FACE_FRAME_IDLE_S if _frame_complete(buf) else None)
        except asyncio.TimeoutError:
            return buf
        if not chunk:
            return buf
        buf += chunk


def face_handler(reg, forward, active=None):
    endpoint, sessions_dir = reg.endpoint, reg.sessions_dir
    async def on_conn(reader, writer) -> None:
        try:
            raw = await _read_request(reader, endpoint)
            if not raw.strip():
                return  # liveness probe
            lines = raw.splitlines()
            try:
                lead = json.loads(lines[0])
            except ValueError:
                lead = None
            if isinstance(lead, dict) and lead.get("type") == "auth":
                token, lines = lead.get("token"), lines[1:]
            else:
                token = getattr(reader, "auth_token", None)  # a pipe transport consumes the auth frame and exposes it here
            refused = (active is not None and not active())
            if refused or not reg.accepts(token):
                # Silence is acceptance, so a refusal must be written.
                try:
                    reason = "face registration retired" if refused else reg.refusal(token)
                    writer.write((json.dumps({"ok": False, "error": reason}) + "\n").encode("utf-8"))
                    await writer.drain()
                except OSError:
                    pass
                return
            for line in lines:
                if active is not None and not active():
                    writer.write(b'{"ok":false,"error":"face registration retired"}\n')
                    await writer.drain()
                    return
                try:
                    frame = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(frame, dict):
                    continue
                if frame.get("op") == "rotate":
                    grace = frame.get("grace_s")
                    try:
                        if isinstance(grace, bool) or not isinstance(grace, (int, float)) or not 0 <= grace <= MAX_GRACE_S:
                            raise ValueError(f"grace_s must be a number in [0, {MAX_GRACE_S}]")
                        until = await asyncio.to_thread(reg.rotate, grace)
                        response = {"ok": True, "grace_until": until}
                    except (OSError, ValueError) as exc:
                        response = {"ok": False, "error": f"rotate failed: {exc}"}
                    writer.write((json.dumps(response) + "\n").encode("utf-8"))
                    await writer.drain()
                    return
                if frame.get("op") == "deliver":
                    # The receiving harness checks the connecting PID against the
                    # registration for frame.from, so the registered face must write.
                    try:
                        outgoing = frame["frame"]
                        if not isinstance(outgoing, dict) or outgoing.get("from") != f"uds:{endpoint}":
                            raise ValueError("outbound frame must originate from this face")
                        await asyncio.to_thread(deliver, frame["endpoint"],
                                                _wire_frame(outgoing) + b"\n", sessions_dir)
                        response = {"ok": True}
                    except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
                        response = {"ok": False, "error": f"face hand-off failed: {exc}"}
                        if isinstance(exc, (FileNotFoundError, ConnectionRefusedError)):
                            response["endpoint_missing"] = True
                    writer.write((json.dumps(response) + "\n").encode("utf-8"))
                    await writer.drain()
                    return
                if frame.get("type") == "user":
                    try:
                        answer = await forward({"op": "inbound", "peer": reg.data["name"], "frame": frame})
                    except (OSError, ValueError) as exc:
                        answer = {"ok": False, "error": f"router unreachable: {exc}"}
                    if not isinstance(answer, dict):
                        answer = {"ok": False, "error": "router gave no answer"}
                    elif answer.get("ok") is False:
                        answer = {"ok": False, "error": answer.get("error", "not handed off")}
                    try:  # the relay reads this line before it replies ok to its sender
                        writer.write((json.dumps(answer) + "\n").encode("utf-8"))
                        await writer.drain()
                    except OSError:
                        pass
                    if answer.get("ok") is False:
                        return
        finally:
            writer.close()

    return on_conn


async def run_face(name, endpoint, forward, sessions_dir, cwd=None, transport=False, vendor=None, peer=None,
                   owner_pid=None, owner_start=None, leg_mode=None) -> None:
    """Register a face in its own process and forward authenticated frames to the router."""
    reg = Registration(name, endpoint, sessions_dir, cwd=cwd, vendor=vendor, peer=peer, leg_mode=leg_mode)
    if owner_pid and owner_start:
        reg.data.update(unimatrixRouterPid=owner_pid, unimatrixRouterStart=owner_start)
    if transport:
        reg.data.update(unimatrixTransport=True, vendor="transport")

    async def send(request):
        return await asyncio.to_thread(request_line, forward, request, FACE_ROUTER_REQUEST_S)

    server = await start_private_server(face_handler(reg, send), endpoint)
    reg.write()
    stop = asyncio.Event()
    _transport().install_stop_handlers(stop)
    watcher = asyncio.create_task(_watch_owner(owner_pid, owner_start, stop)) if owner_pid and owner_start else None
    try:
        await stop.wait()
    finally:
        if watcher:
            watcher.cancel()
        server.close()
        reg.remove()


OWNER_WATCH_S = 5.0


def _owner_gone(owner_pid, owner_start) -> bool:
    """True when the owner pid is dead or now belongs to a different process; an unreadable start is not gone."""
    roster = _roster()
    if not roster.pid_alive(owner_pid):
        return True
    start = roster.proc_start(owner_pid)
    return start is not None and start != owner_start


async def _watch_owner(owner_pid, owner_start, stop) -> None:
    """Set `stop` once the owning router is gone, so the face leaves through its normal shutdown path."""
    while not stop.is_set():
        await asyncio.sleep(OWNER_WATCH_S)
        try:
            if await asyncio.to_thread(_owner_gone, owner_pid, owner_start):
                stop.set()
        except (OSError, ValueError):
            continue


# ------------------------------------------------------------------ router

def default_adapters() -> dict:
    """vendor -> async fn(peer, text) -> reply text, loading the adapters on first use."""
    cache = {}  # key -> (source stamp, module)

    def mod(filename, key):
        st = (here() / filename).stat()
        stamp = (st.st_mtime_ns, st.st_size)
        hit = cache.get(key)
        if hit is None or hit[0] != stamp:  # an edited adapter source is reloaded, never served stale
            hit = cache[key] = (stamp, _load(filename, f"unimatrix_peer_{key}"))
        return hit[1]

    async def codex(peer, text) -> str:
        m = mod("unimatrix-peer-codex.py", "codex")
        token = m.CLIENT_ID_SINK.set(peer.get("on_client_id"))
        boundary_token = m.TURN_BOUNDARY_SINK.set(peer.get("on_turn_boundary"))
        idle_sink = getattr(m, "IDLE_WAKE_SINK", None)
        idle_token = idle_sink.set(peer.get("on_idle_wake")) if idle_sink is not None else None
        try:
            return await m.codex_turn(m.socket_path(), peer["target"], text, tui_held=bool(peer.get("tui")),
                                      on_queued=peer.get("on_queued"), on_echoed=peer.get("on_echoed"),
                                      cwd=peer.get("cwd"))
        finally:
            if idle_token is not None:
                idle_sink.reset(idle_token)
            m.TURN_BOUNDARY_SINK.reset(boundary_token)
            m.CLIENT_ID_SINK.reset(token)

    async def agy(peer, text):
        m = mod("unimatrix-peer-agy.py", "agy")
        return await m.AgyAdapter().deliver(peer, text, leg_endpoint_fn=m.leg_endpoint,
                                            from_=peer.get("source_name"))

    async def grok(peer, text) -> "dict | str":
        m = mod("unimatrix-peer-grok.py", "grok")
        if not peer.get("cwd"):
            return "not handed off: grok peer has no cwd to pin the resume to"
        return await m.deliver(peer["target"], peer["cwd"], text, runner=m.subprocess.run,
                               home=peer.get("grok_home"), sender=peer.get("source_name"))

    async def vibe(peer, text):
        return await _core_module("adapters.vibe").deliver_root(peer, text)

    async def muse(peer, text):
        return await _core_module("adapters.muse").deliver(peer, text)

    async def codex_steer(peer, text) -> "str | None":
        m = mod("unimatrix-peer-codex.py", "codex")
        endpoints = []
        if peer.get("tui"):
            private = m._tui_session_endpoint(peer["target"], peer.get("cwd"))
            if private:
                endpoints.append(private)
        endpoints.append(m.socket_path())
        return await m.steer_thread(endpoints, peer["target"], text, outcome=peer.get("steer_outcome"))

    async def codex_withdraw(peer, client_ids, since=None, timeout=1.0) -> dict:
        """`{client id: delivered|withdrawn|absent|unknown}` for `client_ids` queued on the peer's thread."""
        m = mod("unimatrix-peer-codex.py", "codex")
        return await m.withdraw_native(m.socket_path(), peer["target"], client_ids, since=since, timeout=timeout)

    async def codex_user_texts(peer, since) -> list:
        """The user-row texts of the peer's rollout since `since`, for an item that has no client id to withdraw by."""
        m = mod("unimatrix-peer-codex.py", "codex")
        return await asyncio.to_thread(m.rollout_user_texts_since, peer["target"], since)

    async def codex_running(peer) -> "bool | None":
        """True while the peer's thread runs a turn, False when it does not, None when neither server nor rollout says."""
        m = mod("unimatrix-peer-codex.py", "codex")
        private = m._tui_session_endpoint(peer["target"], peer.get("cwd")) if peer.get("tui") else None
        return await m.turn_running(m.socket_path(), peer["target"], private=private)

    async def codex_wake(peer, text, track=None, on_reply=None) -> "bool | None":
        """Start a turn on an idle Codex thread; True once `turn/start` is accepted, None when no turn is ours to start.

        The turn runs on as a detached task handed to `track`; its final text goes to `on_reply`.
        Raises the codex module's TurnNotStarted when the thread is idle and `turn/start` fails."""
        m = mod("unimatrix-peer-codex.py", "codex")
        if peer.get("tui"):
            endpoint = m._tui_session_endpoint(peer["target"], peer.get("cwd"))
        else:
            endpoint = m.socket_path()
            if sys.platform == "win32":
                endpoint = str(m.codex_home() / m.CONTROL_SOCKET)
        if not endpoint:
            return None
        started = asyncio.Event()

        async def run() -> "str | None":
            try:
                final = await m.start_idle_turn(endpoint, peer["target"], text, on_queued=started.set)
            except Exception:
                if not started.is_set():
                    raise
                return None
            if final is not None and on_reply is not None:
                await on_reply(final)
            return final

        task = asyncio.get_running_loop().create_task(run())
        if track is not None:
            track(task)
        waiter = asyncio.get_running_loop().create_task(started.wait())
        try:
            await asyncio.wait({task, waiter}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            waiter.cancel()
        if started.is_set():
            return True
        task.result()
        return None

    return {"codex": codex, "codex_steer": codex_steer, "codex_withdraw": codex_withdraw, "codex_running": codex_running,
            "codex_user_texts": codex_user_texts, "codex_wake": codex_wake, "agy": agy, "grok": grok, "mistral": vibe, "muse": muse}


WORKER_RECEIPT_CAP = 512


def _run_suffix(run: str) -> str:
    """The part of a run id that tells runs apart: its trailing 6-hex tail, else the first 8 characters."""
    tail = _memo_re("run_tail", r"-([0-9a-f]{6})$").search(run)
    return tail.group(1) if tail else run[:8]


class _Resolved(threading.local):
    """resolve_sender's last answer, per thread: a resolve under asyncio.to_thread must not change the loop's."""

    refusal = ""
    far = False
    row = None  # (name, box) of the one session resolve_sender last matched
    identity = None


def _resolved(field):
    return property(lambda self: getattr(self._resolved, field),
                    lambda self, value: setattr(self._resolved, field, value))


class Router:
    """Owns native peer faces, shared transport routes, the control endpoint and turn locks."""

    _send_rows = contextvars.ContextVar("router_send_rows", default=None)
    _caller_rows = contextvars.ContextVar("router_caller_rows", default=None)
    # The discovery cycle's one registry snapshot; set only inside the scan task's context, so no send ever reads it.
    _scan_rows = contextvars.ContextVar("router_scan_rows", default=None)
    # True only inside the scan task's context: its registry reads stop between records once shutdown is requested.
    _scan_abortable = contextvars.ContextVar("router_scan_abortable", default=False)

    last_refusal = _resolved("refusal")
    last_resolved_far = _resolved("far")
    last_resolved_row = _resolved("row")
    last_transport_identity = _resolved("identity")

    def __new__(cls, *args, **kwargs):
        self = super().__new__(cls)
        self._resolved = _Resolved()
        return self

    def __init__(self, peers, sessions_dir=None, state_dir=None, endpoint_dir=None,
                 adapters=None, ready_seconds=15, legs_dir=None,
                 codex_locks_dir=None, presence_dir=None, grok_home=None, peers_file=None) -> None:
        peers = list(peers)
        self.peers_file = str(peers_file) if peers_file else None
        self._peer_file_snapshot = (None, None)
        self._adopted_stamp = None
        self.codex_home = Path(codex_locks_dir or default_codex_locks_dir()).resolve().parent
        targets = [p["target"] for p in peers if p.get("vendor") == "codex"]
        metadata = codex_thread_metadata(self.codex_home, targets) if targets else {}
        self.refused_codex_addresses = set()
        accepted = []
        for peer in peers:
            if not _is_em_row(peer, legacy=False):
                continue
            if peer.get('vendor') == 'codex' and not codex_is_sendable_root(metadata.get(peer.get('target'), {})):
                self.refused_codex_addresses.update([peer['name'], peer['target'], 'codex-' + peer['target'], *peer.get('aliases', [])])
                continue
            accepted.append(peer)
        self.peers = {p["name"]: p for p in accepted}
        self.sessions_dir = str(sessions_dir or _roster().sessions_dir())
        self.state_dir = str(state_dir or default_state_dir())
        self.endpoint_dir = str(endpoint_dir) if endpoint_dir else None
        self.adapters = adapters or default_adapters()
        self.ready_seconds = ready_seconds
        self.locks = {n: asyncio.Lock() for n in self.peers}
        self.outbox = {}  # Codex peer name -> {"inflight": item|None, "held": [msg], "failed": [msg id], "p": peer row, "orphans": [{id,sender,received,text|None}]}
        self._handed = {}  # msg id -> (peer, msg) handed on a send whose reply is not yet written
        self.undelivered = {}  # msg id -> {"sender","to","text","sent_at","outcome","reported","resent","landed"}; bounded, the resend store
        self.ctl = endpoint_path(ROUTER_ENDPOINT_SEED, self.endpoint_dir)
        self.log_path = os.path.join(self.state_dir, "unimatrix-peer-router.log")
        self.faces = {}  # peer name -> hosted registration
        self.addressed = {}  # peer name -> one set per open inbound turn: names it sent to during that turn
        self.server = None
        self.tasks = set()
        self.age_tasks = set()  # bound timers; `drain` never waits on them, `stop` cancels them
        self.legs_dir = str(legs_dir) if legs_dir else None
        self.codex_locks_dir = str(codex_locks_dir) if codex_locks_dir else None
        self.presence_dir = str(presence_dir) if presence_dir else None
        self.fd_budget = _FdBudget(log=self.log)
        self.log("fd-budget capacity", self.fd_budget.capacity, "soft", self.fd_budget.soft_limit)
        self.fd_budget.admit("ctl", "ctl:control")
        self.fd_unbound = set()
        self.fd_active = {}
        self.fd_rebind_lock = asyncio.Lock()
        self.grok_home = str(grok_home) if grok_home else None
        self.grok_sweep_at = None  # monotonic time of the last unshown-mail sweep
        self.grok_woken = {}  # session id -> epoch seconds of its last wake attempt
        self.discovered = set()  # names found by a scan, not given at construction; only these retire
        self.pending_legs = {}  # name -> agy peer whose leg runs pending (spool only); never in self.peers
        self.leg_started = set()
        self.unlegged_scans = {}
        self.pending_faces = set()  # pending_legs names whose face this router spawned; a pending face never enters self.peers
        self.scanner = None
        self._scan_shape = None  # `_registry_shape()` when the discovery cycle's snapshot was taken
        self.discovery_cycles = deque(maxlen=DISCOVERY_CYCLE_RING)
        self.discovery_skipped = 0
        self.roster_published_at = None  # monotonic time of the last roster publish attempt
        self.roster_publish = None  # the latest publish task; at most one is unfinished
        self.activity = 0
        self.transport_sources = {}  # infrastructure face name -> registered caller name or None
        self.transport_targets = {}  # each infrastructure face is one source/destination conversation
        self.transport_origins = {}  # face name -> the sender name it carried, registered or not
        self.transport_sending = {}
        self.transport_released = set()
        self.pruned = set()
        self.direct_replies = {}
        self.transport_used = {}
        self.transport_used_at = {}
        self.transport_tick = 0
        self.transport_far_absences = {}
        self.transport_servers = {}
        self.owed_removals = {}  # path -> None, oldest first
        self.owed_writes = {}
        self.mirror_routes = {}
        self.mirror_lock = asyncio.Lock()
        self.transport_lock = asyncio.Lock()
        self.owner_start = None
        self.draining = False
        self.lease = None  # open router.lock handle, locked for the router lifetime
        self.stop_requested = asyncio.Event()  # set by the shutdown op and by stop signals; serve waits on it
        self.pid_file = None  # router.pid.json path, set only while this router owns the lease
        self.inflight = 0  # control requests being served; a drain waits for them
        self.ctl_ino = None  # inode of the control socket this router bound; None on a pipe
        self.dead_holders = set()  # Codex peers whose recorded holder is gone: no face, not listed
        self.holder_gone_since = {}  # peer name in dead_holders -> epoch seconds it entered; set and cleared only by _mark_holder_gone and _clear_holder_gone
        self.worker_sends_inflight: dict = {}  # receipt key -> future of the worker send in progress
        self.worker_receipts: dict = {}  # (run, row, peer, text digest) -> the delivered worker send's receipt
        self.queue_full_reconciled = {}  # Codex thread -> monotonic time of its last queue-full reconcile
        self.superseded = {}  # Codex peer name -> name of the face of the same holder that replaced it
        self.codex_recent_senders = {}  # Codex peer name -> (codexPid, codexProcStart, monotonic time of its last verified send)
        self.footer_routes = None

    CODEX_RECENT_SENDER_WINDOW_S = 600

    async def rebind_codex_sender(self, name, pid, proc_start) -> bool:
        """Bind Codex peer `name` to the live process (pid, proc_start) that just sent as it; False leaves every row untouched.

        invariant: the new holder is verified (alive, proc_start matches, still a Codex holder) before peers.json is
        written, and peers.json is written before the in-memory row is refreshed, because the holder scan re-reads
        both keys from that file on every pass."""
        peer = self.peers.get(name)
        if (not self.peers_file or not isinstance(peer, dict) or peer.get("vendor") != "codex"
                or name in self.discovered or not _is_em_row(peer, legacy=False)
                or type(pid) is not int or not proc_start):
            return False
        roster = _roster()
        if not (roster.pid_alive(pid) and roster.proc_start(pid) == proc_start
                and _liveness().codex_holder_live({**peer, "codexPid": pid, "codexProcStart": proc_start}) is True):
            return False
        hook = _sibling("unimatrix-codex-hook-sessionstart.py", "unimatrix_codex_hook_for_router")
        try:
            await asyncio.to_thread(hook.register_peer, self.peers_file, name, "codex", peer["target"], None,
                                    {"codexPid": pid, "codexProcStart": proc_start}, role="em")
        except (OSError, ValueError, TimeoutError) as exc:
            self.log("REBIND-WRITE-FAILED", name, type(exc).__name__, exc)
            return False
        self._peer_file_snapshot, self._adopted_stamp = (None, None), None
        await self.adopt_peers_file()
        current = self.peers.get(name) or {}
        if current.get("codexPid") != pid or current.get("codexProcStart") != proc_start or name in self.dead_holders:
            return False
        self.codex_recent_senders[name] = (pid, proc_start, time.monotonic())
        box = self.outbox.get(name)
        if box is not None:
            box["p"] = current
        self._flush_held(name)
        self.log("REBOUND-ON-SEND", name, pid)
        return True

    async def _rebind_on_send(self, req) -> None:
        """A send whose `as_target` is a registered Codex peer's native session id records that peer as a recent sender, re-binding its row first when its recorded holder is not the live one."""
        # trust bound: `as_target` is caller-asserted, not authenticated; a rebind needs the session's writer lock held by
        # a live process whose proc_start verifies, and a recent-sender credit expires after CODEX_RECENT_SENDER_WINDOW_S.
        target = req.get("as_target")
        if not (isinstance(target, str) and target and self.codex_locks_dir):
            return
        for name, peer in list(self.peers.items()):
            if (peer.get("vendor") != "codex" or peer.get("target") != target or name in self.discovered
                    or name in self.superseded):
                continue
            if name not in self.dead_holders and _liveness().codex_holder_live(peer) is True:
                self.codex_recent_senders[name] = (peer.get("codexPid"), peer.get("codexProcStart"), time.monotonic())
                continue
            lock = os.path.join(self.codex_locks_dir, f"{target}.lock")
            for pid in await asyncio.to_thread(_liveness().lock_holder_pids, lock) or []:
                start = _roster().proc_start(pid)
                if start and await self.rebind_codex_sender(name, pid, start):
                    break

    def _recent_sender_endpoint(self, name) -> str:
        """The face endpoint of Codex peer `name` when it sent within CODEX_RECENT_SENDER_WINDOW_S from the holder its row still records and that holder verifies live, else "".

        invariant: never resolves a name that left self.peers, is dead, discovered or superseded, or whose recorded holder differs from the verified sender."""
        record, peer = self.codex_recent_senders.get(name), self.peers.get(name)
        if (record is None or not isinstance(peer, dict) or peer.get("vendor") != "codex" or name in self.discovered
                or name in self.superseded or name in self.dead_holders or not _is_em_row(peer, legacy=False)):
            return ""
        pid, start, at = record
        if time.monotonic() - at > self.CODEX_RECENT_SENDER_WINDOW_S:
            self.codex_recent_senders.pop(name, None)
            return ""
        if ((peer.get("codexPid"), peer.get("codexProcStart")) != (pid, start)
                or _liveness().codex_holder_live(peer) is not True):
            return ""
        face = self.faces.get(name)
        if face is not None and face.poll() is not None:
            return ""
        self.last_resolved_row, self.last_resolved_far = (name, _contract().local_box()), False
        return self.endpoint_of(name)

    def peer_stale(self, name) -> bool:
        """True for a Codex peer without a live attached holder: dead (False) or unrecorded (None).

        A discovered peer with no recorded holder is live while its writer lock is held; a recorded
        dead holder stays stale.
        """
        peer = self.peers.get(name)
        if not isinstance(peer, dict) or peer.get("vendor") != "codex":
            return False
        if name in self.dead_holders:
            return True
        live = _liveness().codex_holder_live(peer)
        if live is None and name in self.discovered:
            return not self.thread_held(peer.get("target"))
        return live is not True

    def _registered_codex_binding(self, peer):
        name, target = peer["name"], peer["target"]
        if name in self.discovered or name in self.superseded:
            return None
        contract = _contract()
        try:
            address = contract.owned_codex_address(peer, target, socket.gethostname())
            if not address:
                return None
            path = _roster().delivery_settings_home() / "host-sessions" / "codex" / f"{target}.json"
            binding = json.loads(path.read_text(encoding="utf-8"))
            if (contract.owned_codex_address(binding, target) != address or binding.get("role") != "em"
                    or "ended_at" in binding or binding.get("agent_id") or binding.get("parent_session_id")):
                return None
            return binding
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def _dormant_names(self, peers) -> set:
        """The dormant names among `peers` (name to row), from one thread metadata read."""
        if not peers:
            return set()
        metadata = codex_thread_metadata(self.codex_home, [p["target"] for p in peers.values()])
        return {name for name in peers if self._dormant_peer(name, metadata)}

    def _dormant_peer(self, name, metadata=None) -> bool:
        """True for a stale Codex peer whose thread is still a recently registered, unended, sendable root: its mail is held, not refused.

        `metadata` is a codex_thread_metadata result covering the peer's target; None reads it here."""
        peer = self.peers.get(name)
        if (not isinstance(peer, dict) or peer.get("vendor") != "codex" or name in self.superseded
                or not self.peer_stale(name) or self._registered_codex_binding(peer) is None):
            return False
        path = _roster().delivery_settings_home() / "host-sessions" / "codex" / f"{peer['target']}.json"
        try:
            if time.time() - path.stat().st_mtime > DORMANT_HOLD_S:
                return False
        except OSError:
            return False
        if metadata is None:
            metadata = codex_thread_metadata(self.codex_home, [peer["target"]])
        return bool(codex_is_sendable_root(metadata.get(peer["target"], {})))

    async def _hold_dormant(self, peer, text, msg_id=None) -> str:
        """Hold `text` in the held spool for a dormant `peer`; returns a HeldReply, or a `not handed off` refusal when no row reached disk."""
        msg_id = msg_id or uuid.uuid4().hex[:12]
        named = re.match(r"(?:\[Unimatrix sender role: [^\]\n]*\]\n)?\[([^\]\n]+)\] ", text)
        received = time.time()
        msg = {"id": msg_id, "sender": named.group(1) if named else "unknown", "received": received, "text": text,
               "flushed": asyncio.Event(), "expires_at": received + DORMANT_HOLD_S}
        box = self.outbox.setdefault(peer, {"inflight": None, "held": [], "failed": [], "p": self.peers[peer]})
        box["p"] = self.peers[peer]
        box["held"].append(msg)
        self._spool_held(peer, msg)
        path = self._held_spool_path(msg_id)
        if not any(path.with_suffix(s).exists() for s in (".json", ".claimed", ".hooked")):
            box["held"].remove(msg)
            return f"not handed off: {STALE_CODEX_ERROR}; the held row could not be written"
        self.log("INBOUND", peer, msg_id, f"from={msg['sender']}",
                 time.strftime("received=%H:%M:%S", time.localtime(received)))
        since = self.holder_gone_since.get(peer, received)
        await self._journal_codex_wait(peer, [msg_id], "held", {msg_id: {"outcome": HOLDER_GONE_OUTCOME, "since": since}})
        self.log("HELD", peer, msg_id, f"pending={self.codex_pending(peer)['pending']}", "dormant",
                 time.strftime("expires=%Y-%m-%dT%H:%M:%S", time.localtime(msg["expires_at"])))
        reply = HeldReply(HELD_REPLY)
        reply.msg_id, reply.hold_expires_at = msg_id, msg["expires_at"]
        return reply

    def _arm_dormant(self, name, *, rearm=False) -> None:
        """Give each dormant-held message of a returned `name` a deliver_by and bound check; `rearm` replaces one it already has."""
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        for msg in (self.outbox.get(name) or {}).get("held", ()):
            if "expires_at" in msg and (rearm or "deliver_by" not in msg) and not msg["flushed"].is_set():
                msg["deliver_by"] = time.time() + min(HOLD_BOUND_S, INFLIGHT_AGE_BOUND_S)
                self._schedule_bound_check(name, msg)

    def _sweep_dormant_holds(self) -> None:
        """Per refresh pass, over boxes holding an `expires_at` message or orphan: park a stale peer's orphans as held, journal hook claims, and expire unread holds.

        invariant: a stale peer's orphan never gets a deliver_by, and a row is expired only after this router takes it by rename."""
        for name, box in list(self.outbox.items()):
            if not (any("expires_at" in m for m in box.get("held", ()))
                    or any(o.get("expires_at") is not None for o in box.get("orphans", ()))):
                continue
            stale = name not in self.peers or self.peer_stale(name)
            if stale:
                parked = [o for o in box.get("orphans", ())
                          if o.get("expires_at") is not None and o["text"] is not None and not o.get("flushed")]
                if parked:
                    box["orphans"] = [o for o in box["orphans"] if o not in parked]
                    for o in parked:
                        msg = {k: o[k] for k in ("id", "sender", "received", "text", "expires_at")}
                        msg["flushed"] = asyncio.Event()
                        if o.get("reported_at") is not None:
                            msg["reported_at"] = o["reported_at"]
                        box["held"].append(msg)
                    box["held"].sort(key=lambda m: m["received"])
            else:
                self._drain_orphans(name)
                self._arm_dormant(name)
            self._take_hooked(name, box)
            if not stale:
                continue
            now, expired = time.time(), []
            for msg in [m for m in box["held"] if "expires_at" in m and m["expires_at"] <= now]:
                self._release_stale_claim(msg["id"])
                path = self._held_spool_path(msg["id"])
                if (path.with_suffix(".claimed").exists() or path.with_suffix(".hooked").exists()
                        or not self._spool_move(msg["id"], ".json", ".handed")):
                    continue
                expired.append(msg)
            if not expired:
                continue
            box["held"] = [m for m in box["held"] if m not in expired]
            ids = [m["id"] for m in expired]
            self._record_undelivered(name, expired, HELD_EXPIRED_DORMANT)
            self._journal_codex(name, ids, "failed", {i: {"outcome": HELD_EXPIRED_DORMANT} for i in ids})
            self.log("HELD-EXPIRED-DORMANT", name, ",".join(ids))

    def _daemon_binding(self, peer):
        binding = self._registered_codex_binding(peer)
        if binding is not None:
            try:
                return _liveness().codex_writer_daemon(peer, binding, self.codex_home / "thread-writer-locks")
            except (OSError, ValueError, KeyError, TypeError):
                return None

    def _daemon_endpoint(self, codex):
        return os.environ.get("CODEX_APP_SERVER_SOCK") or self.codex_home / codex.CONTROL_SOCKET

    daemon_queue_full: dict = {}  # name -> advertised depth, rebuilt by each _daemon_list_ready

    def _queue_full_pending(self, peer, pending) -> dict:
        """`pending` with `state: queue-full` and `pending: <depth>` when the app-server queue for `peer` is at its cap."""
        depth = self.daemon_queue_full.get(peer)
        return pending if depth is None else {**pending, "state": "queue-full", "pending": depth}

    def _note_queue_full(self, peer, reply) -> None:
        """Record a parsed adapter-path `queue-full` reply in the Codex module's per-thread state."""
        depth = _queue_full_depth(reply)
        target = (self.peers.get(peer) or {}).get("target")
        if depth is not None and target:
            _sibling("unimatrix-peer-codex.py", "unimatrix_peer_codex")._QUEUE_FULL[target] = {
                "state": "queue-full", "depth": depth, "at": time.monotonic()}

    async def _reconcile_queue_full(self, peer, reply, resend, endpoint_of) -> "str | dict":
        """Reconcile a queue-full Codex `reply` once, resend once if that freed room, else return the refusal reply.

        `endpoint_of(codex)` is the endpoint the refused send used; `resend()` repeats that send. The
        reconcile runs at most once per thread per QUEUE_FULL_TTL_S, is bounded by RECONCILE_BOUND_S, and
        a reconcile error keeps the refusal. The refused submission was never enqueued, so the resend cannot duplicate."""
        depth = _queue_full_depth(reply)
        target = (self.peers.get(peer) or {}).get("target")
        if depth is None or not target:
            return reply
        self._note_queue_full(peer, reply)
        codex = _sibling("unimatrix-peer-codex.py", "unimatrix_peer_codex")
        last = self.queue_full_reconciled.get(target)
        if last is not None and time.monotonic() - last < getattr(codex, "QUEUE_FULL_TTL_S", 60):
            return reply
        self.queue_full_reconciled[target] = time.monotonic()
        try:
            summary = await asyncio.wait_for(codex.reconcile_native(endpoint_of(codex), target), RECONCILE_BOUND_S)
            remaining = summary["remaining"]
        except Exception as exc:
            self.log("QUEUE-RECONCILE-FAILED", peer, type(exc).__name__, exc)
            return reply
        if not isinstance(remaining, int) or remaining >= depth:
            return reply
        self.queue_full_reconciled.pop(target, None)
        retried = await resend()
        if _queue_full_depth(retried) is not None:
            self._note_queue_full(peer, retried)
            self.queue_full_reconciled[target] = time.monotonic()
        return retried

    async def _daemon_list_ready(self) -> set:
        self.daemon_queue_full = {}
        pending = {name: self.peers[name] for name in self.dead_holders
                   if name in self.peers and self.peers[name].get("address_version") and name not in self.superseded}
        if not pending:
            return set()
        proc = _liveness()
        tabs = await asyncio.to_thread(proc.codex_terminal_snapshot)
        displayed = {title.partition(" · ")[0] for _, title in tabs if " · " in title}
        peers = {name: pending[name] for name in displayed & pending.keys()}
        if not peers:
            return set()

        def bindings():
            metadata = codex_thread_metadata(self.codex_home, [p["target"] for p in peers.values()])
            groups = {}
            for name, p in peers.items():
                target = p["target"]
                daemon = self._daemon_binding(p) if codex_is_sendable_root(metadata.get(target, {})) else None
                if daemon is not None:
                    groups.setdefault(daemon, {})[name] = target
            return groups

        groups = await asyncio.to_thread(bindings)
        if not groups:
            return set()
        codex = _sibling("unimatrix-peer-codex.py", "unimatrix_peer_codex")
        for daemon, candidates in groups.items():
            for name, thread_id in list(candidates.items()):
                record = codex.queue_full_state(thread_id)
                if record is not None and self.peers.get(name) == peers[name]:
                    self.daemon_queue_full[name] = record["depth"]
                    del candidates[name]
        ready = await asyncio.gather(*(codex.daemon_ready_names(
            self._daemon_endpoint(codex), daemon, candidates,
            lambda name, port: proc.codex_terminal_owns_listener(name, port, tabs))
            for daemon, candidates in groups.items()))
        return {name for group in ready for name in group if self.peers.get(name) == peers[name]}

    def _mark_holder_gone(self, name) -> None:
        """Enter `name` into `dead_holders`, stamp `holder_gone_since` and journal a `held` row (outcome HOLDER_GONE_OUTCOME, `since`) for each message still held for it.

        invariant: the only writer that adds to `dead_holders`; a peer already in it keeps its first `since` and journals nothing again."""
        if name in self.dead_holders:
            return
        self.dead_holders.add(name)
        since = self.holder_gone_since[name] = time.time()
        ids = [m["id"] for m in (self.outbox.get(name) or {}).get("held", ())
               if not ("flushed" in m and m["flushed"].is_set())]
        if ids:
            self._journal_codex(name, ids, "held", {i: {"outcome": HOLDER_GONE_OUTCOME, "since": since} for i in ids})

    def _clear_holder_gone(self, name) -> None:
        """Remove `name` from `dead_holders` and drop its `holder_gone_since`; when it was gone, journal a plain `held` row for each message still held so --status stops reading gone."""
        was_gone = name in self.dead_holders
        self.dead_holders.discard(name)
        self.holder_gone_since.pop(name, None)
        if not was_gone:
            return
        ids = [m["id"] for m in (self.outbox.get(name) or {}).get("held", ())
               if not ("flushed" in m and m["flushed"].is_set())]
        if ids:
            self._journal_codex(name, ids, "held")
        self._arm_dormant(name, rearm=True)

    async def _drop_dead_holders(self) -> None:
        """Refresh fixed Codex holders, recovering live faces and stopping dead ones.

        The row stays in `self.peers` so discovery still treats its target as taken; peers.json is
        never rewritten. A row with no recorded holder is unknown, not dead, and keeps its face.
        """
        _, rows = await self._read_peers_file()
        if rows is not None:
            current = {(p["name"], p["vendor"], p["target"]): p for p in rows}
            for name, peer in self.peers.items():
                if peer.get("vendor") != "codex" or name in self.discovered:
                    continue
                row = current.get((name, "codex", peer["target"]), {})
                for key in ("codexPid", "codexProcStart"):
                    if key in row:
                        peer[key] = row[key]
                    else:
                        peer.pop(key, None)
        holders = _liveness().codex_holders_live({name: row for name, row in self.peers.items()
                                                  if row.get("vendor") == "codex" and name not in self.discovered
                                                  and _is_em_row(row, legacy=False)})
        for name, peer in list(self.peers.items()):
            if peer.get("vendor") == "agy" and self.legs_dir and name not in self.discovered:
                if leg_target_live(self.legs_dir, peer.get("target")):
                    self._clear_holder_gone(name)
                    self.leg_started.discard(peer.get("target"))
                    continue
                if leg_target_pending(self.legs_dir, peer.get("target")):
                    await self._demote_to_pending(name)
                    continue
                if name in self.dead_holders:
                    continue
                self._mark_holder_gone(name)
                if name in self.faces:
                    await self._stop_face(name)
                self.log("leg-gone", name)
                await self.start_pending_leg(name, peer)
                continue
            if peer.get("vendor") != "codex" or name in self.discovered or not _is_em_row(peer, legacy=False):
                continue
            live = holders[name]
            if name in self.superseded:
                if live is False:
                    self.superseded.pop(name)
                continue
            if live is True and name in self.dead_holders:
                self._clear_holder_gone(name)
                try:
                    await self._spawn_face(name)
                except Exception as exc:
                    self.log("FACE-REPAIR-FAILED", name, type(exc).__name__, exc)
                continue
            if live is not False or name in self.dead_holders:
                continue
            self._mark_holder_gone(name)
            if name in self.faces:
                await self._stop_face(name)
            self.log("holder-gone", name)
        await self._retire_superseded_faces()
        self._sweep_dormant_holds()

    async def start_pending_leg(self, name, peer) -> None:
        """Spawn the launcher detached to start one pending leg named for a leg-less agy face; once per target until `leg_started` drops it."""
        target = peer.get("target")
        if not isinstance(target, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", target) or target in self.leg_started:
            return
        self.leg_started.add(target)
        request = {"conversationId": target, "name": name, "cwd": peer.get("cwd") or None,
                   "pending": True, "routerStarted": True}
        roster = _roster()
        argv = [roster.console_python(), str(Path(__file__).resolve().parent / "unimatrix-agy-hook-launch.py"),
                "--request", json.dumps(request)]
        try:
            child = await asyncio.to_thread(roster.spawn, argv)
        except OSError as exc:
            self.leg_started.discard(target)
            self.log("PENDING-LEG-START-FAILED", name, type(exc).__name__, exc)
            return
        threading.Thread(target=self._reap_leg_start, args=(name, target, child), daemon=True).start()
        self.log("pending-leg-start", name)

    def _reap_leg_start(self, name, target, child) -> None:
        """Wait out the launcher; a nonzero exit is logged and frees the target for the next scan's retry."""
        if child.wait():
            self.leg_started.discard(target)
            self.log("PENDING-LEG-START-FAILED", name, "launcher-exit", child.returncode)

    def _agy_session_dead(self, target) -> bool:
        try:
            with open(os.path.join(self.legs_dir, f"{target}.json"), encoding="utf-8") as fh:
                rec = json.load(fh)
        except (OSError, ValueError, TypeError):
            rec = {}
        return _liveness().agy_session_state(target, rec) == "dead"

    async def _start_legs_for_discovered(self, live, retiring) -> None:
        """Start one pending leg for a retiring discovered agy face, or a presence-held agy peer with no leg record on two consecutive scans; a target live under any name or already pending gets none."""
        if not self.legs_dir:
            return
        known = {p.get("target") for p in live.values()} | {p.get("target") for p in self.pending_legs.values()}
        for name in retiring:
            peer = self.peers.get(name)
            if (peer and peer.get("vendor") == "agy" and peer.get("target") not in known
                    and peer.get("target") not in self.unlegged_scans
                    and not self._agy_session_dead(peer.get("target"))):
                await self.start_pending_leg(name, peer)
        unlegged = {}
        for name, peer in live.items():
            target = peer.get("target")
            if (peer.get("vendor") == "agy" and isinstance(target, str)
                    and not os.path.exists(os.path.join(self.legs_dir, f"{target}.json"))):
                unlegged[target] = (name, peer)
        seen = self.unlegged_scans
        for target in list(seen):
            if target not in unlegged:
                del seen[target]
        for target, (name, peer) in unlegged.items():
            seen[target] = seen.get(target, 0) + 1
            if seen[target] >= 2:
                await self.start_pending_leg(name, peer)
        self.leg_started &= (unlegged.keys() | {p.get("target") for p in self.pending_legs.values()}
                             | {self.peers[n].get("target") for n in retiring if n in self.peers}
                             | {p.get("target") for n, p in self.peers.items() if n not in self.discovered})

    async def _demote_to_pending(self, name) -> None:
        """Hand a peers.json agy row whose leg now runs `pending` to the discovery path.

        A fixed row wins its name and target, so left in `self.peers` it hides the pending leg from
        `_live_discovered` and the leg gets no face. Dropped here, the next scan lists it pending and
        spools through a pending face; a leg that turns live again is rediscovered as a live peer.
        """
        if name in self.faces:
            await self._stop_face(name)
        self.peers.pop(name, None)
        self.locks.pop(name, None)
        self.outbox.pop(name, None)
        self._clear_holder_gone(name)
        self.log("leg-pending", name)

    async def _retire_superseded_faces(self) -> None:
        """Keep one face per Codex holder: the other peers' faces are stopped, or never spawned.

        The survivor is the least name, so it is the same face every tick and across its own re-registration.
        A superseded name revives only once its survivor is no longer a live peer of this router: a survivor mid-restart
        keeps its place, so no other face shows in the gap."""
        faces = [{"name": n, "vendor": "codex", "target": p.get("target")} for n, p in self.peers.items()
                 if p.get("vendor") == "codex" and n not in self.discovered
                 and (n not in self.dead_holders or n in self.superseded)]
        by_id = _liveness().codex_survivors(faces, list(self.peers.values()))
        for face in faces:
            name, survivor = face["name"], by_id.get(id(face))
            if survivor is None:
                if self.superseded.pop(name, None) is not None:
                    self._clear_holder_gone(name)
            elif name not in self.dead_holders:
                self._mark_holder_gone(name)
                self.superseded[name] = survivor["name"]
                if name in self.faces:
                    await self._stop_face(name)
                self.log("face-superseded", name, "by", survivor["name"])

    def log(self, *a) -> None:
        """Best-effort append; one rotated generation (`.1`) once the log passes ROUTER_LOG_MAX_BYTES."""
        try:
            try:
                if os.stat(self.log_path).st_size >= ROUTER_LOG_MAX_BYTES:
                    os.replace(self.log_path, self.log_path + ".1")
            except OSError:
                pass
            with open(self.log_path, "a", encoding="utf-8") as f:
                f.write(time.strftime("%H:%M:%S ") + " ".join(str(x) for x in a) + "\n")
        except OSError:
            pass

    def log_exception(self, where, exc, *a, tb=None) -> None:
        """Append one EXC record: where, class, errno, filename, then the traceback. Never raises."""
        try:
            tb = tb if tb is not None else getattr(exc, "__traceback__", None)
            text = "".join(traceback.format_exception(type(exc), exc, tb)).rstrip()
            self.log("EXC", where, type(exc).__name__, "errno=%s" % getattr(exc, "errno", None),
                     "filename=%s" % getattr(exc, "filename", None), *a, "\n" + text)
        except Exception:  # noqa: BLE001 - the diagnostic log never turns a fault into another
            pass

    def install_excepthooks(self) -> None:
        """Route sys.excepthook and threading.excepthook uncaught exceptions to the router log, then the previous hook."""
        prev_sys, prev_thread = sys.excepthook, threading.excepthook

        def sys_hook(etype, exc, tb) -> None:
            self.log_exception("sys.excepthook", exc, tb=tb)
            prev_sys(etype, exc, tb)

        def thread_hook(args) -> None:
            if args.exc_value is not None:
                self.log_exception("threading.excepthook", args.exc_value, "thread", getattr(args.thread, "name", None),
                                   tb=args.exc_traceback)
            prev_thread(args)

        sys.excepthook = sys_hook
        threading.excepthook = thread_hook

    def endpoint_of(self, name):
        return peer_endpoint(name, self.endpoint_dir)

    def peer_endpoints(self):
        return {self.endpoint_of(n) for n in self.peers}

    # -- lifecycle

    async def start(self) -> None:
        try:
            _private_dir(self.state_dir)
            if sys.platform != "win32":
                _private_dir(os.path.dirname(self.ctl))
            self.lease = open(os.path.join(self.state_dir, "router.lock"), "a+b")
            until = time.monotonic() + LEASE_WAIT_SECONDS
            while not (mine := _transport().lock_file(self.lease)) and time.monotonic() < until:
                await asyncio.sleep(0.05)
            if not mine:
                self.lease.close()
                self.lease = None
                raise RuntimeError("peer router already owns the local endpoint")
            self.draining = False
            self.pid_file = os.path.join(self.state_dir, "router.pid.json")
            try:
                digest = code_digest()
            except (OSError, UnicodeDecodeError):
                digest = None
            self.owner_start = _roster().proc_start(os.getpid())
            _roster().write_json_atomic(self.pid_file, {"pid": os.getpid(),
                                                         "procStart": self.owner_start,
                                                         "codeDigest": digest})
            self.server = await self._bind_control()
            self.ctl_ino = self._ctl_inode()
            self._load_transport_origins()
            await asyncio.to_thread(self._reconcile_held_backlog)
            await asyncio.to_thread(self._reconcile_orphan_faces)
            await self._reconcile_transports()
            if self.legs_dir:
                for f in await asyncio.to_thread(sweep_dead_leg_records, self.legs_dir):
                    self.log("leg-record-swept", f)
                for conv in await asyncio.to_thread(reap_child_leg_records, self.legs_dir):
                    self.log("leg-record-child-reaped", conv)
            await self._drop_dead_holders()
            for name in list(self.peers):
                if name not in self.dead_holders:
                    await self._spawn_face(name)
            if (self.legs_dir or self.codex_locks_dir or self.presence_dir or self.grok_home
                    or any(vendor in self.adapters for vendor in NATIVE_DISCOVERY_VENDORS)):
                await self.refresh_discovered()
            else:
                await self._publish_footer_routes()
            self.scanner = asyncio.create_task(self._scan_discovered())
        except BaseException:
            await self.stop()
            raise

    def _live_discovered(self) -> dict:
        """Name to peer for each session discovered through its native live registry.

        Peers given at construction (peers.json) are `taken`: they win a name or target clash.
        """
        fixed = [p for n, p in self.peers.items() if n not in self.discovered]
        names = {p["name"] for p in fixed}
        targets = {p["target"] for p in fixed}
        live = {}
        owned = {p['target']: p for n, p in self.peers.items()
                 if n in self.discovered and p.get('vendor') == 'codex' and p.get('address_version') == 1}
        scans = []
        pending = {}
        claude_cache = []

        def claude_names() -> set:
            if not claude_cache:
                claude_cache.append(self._live_claude_names())
            return claude_cache[0]

        if self.legs_dir:
            def leg_scan(tn, tt) -> list:
                found = load_leg_peers(self.legs_dir, tn, tt, pending)
                tt.update(p["target"] for p in pending.values())  # a held presence lock must not list the pending leg ready
                return found
            scans.append(leg_scan)
        if self.presence_dir:
            scans.append(lambda tn, tt: load_lock_peers(self.presence_dir, "agy", tn, tt))
        if self.codex_locks_dir:
            scans.append(lambda tn, tt: load_lock_peers(self.codex_locks_dir, "codex", tn, tt))
        if self.grok_home:
            def grok_scan(tn, tt):
                grok = _sibling("unimatrix-peer-grok.py", "unimatrix_peer_grok")
                reserved = tn | claude_names()
                for peer in (*fixed, *live.values()):
                    reserved.update((peer["target"], *peer.get("aliases", ())))
                held = self._previous_grok_routes()
                held.update({p["target"]: n for n, p in self.peers.items()
                             if n in self.discovered and p["vendor"] == "grok"})
                found = grok.discover_peers(self.grok_home, _roster().pid_alive, reserved, tt, held_names=held)
                canonical = {peer["name"] for peer in found}
                for peer in found:
                    peer["grok_home"] = self.grok_home
                    peer["aliases"] = [alias for alias in peer["aliases"] if alias not in canonical]
                return found
            scans.append(grok_scan)
        if "mistral" in self.adapters:
            def vibe_scan(tn, tt) -> list:
                found = _core_module("adapters.vibe").VibeAdapter().discover_peers()
                return [p for p in found if not _host_session_ended("mistral", p["target"])]
            scans.append(vibe_scan)
        if "muse" in self.adapters:
            scans.append(lambda tn, tt: _core_module("adapters.muse").discover_peers())
        for scan in scans:
            for peer in scan(names | set(live), targets):
                prior = owned.get(peer['target'])
                if prior and peer.get('vendor') == 'codex':
                    if peer.get('address_version') == 1 and peer['name'] != prior['name']:
                        self.log('ADDRESS-CONFLICT', peer['target'], prior['name'], peer['name'])
                        continue
                    if 'address_version' not in peer:
                        peer = {**peer, **prior}  # default refresh cannot replace an owned address
                if peer.get('vendor') in ALIAS_DISCOVERY_VENDORS and peer['target'] not in targets:
                    peer = self._free_native_name(peer, fixed, live, claude_names)
                    if peer is None:
                        continue
                if peer['name'] in names or peer['name'] in live:
                    self.log('ADDRESS-CONFLICT', peer['target'], peer['name'])
                    continue
                if peer["vendor"] in ALIAS_DISCOVERY_VENDORS and peer["target"] in targets:
                    continue
                live.setdefault(peer["name"], peer)
                # Rich leg records win over the same conversation's presence lock.
                # Their cwd can produce a different display name for the same target.
                targets.add(peer["target"])
        self.pending_legs = {n: p for n, p in pending.items() if n not in live}
        return live

    def _live_claude_names(self) -> set:
        """Names of live Claude sessions on this box; mirrors and router faces are never counted."""
        rows = self._cycle_rows()
        roster = _roster()
        return {r["name"] for r in rows
                if isinstance(r.get("name"), str) and r.get("vendor") in (None, "claude")
                and not any(r.get(k) for k in _MIRROR_MARKERS) and not roster.muse_session_registered(r)
                and isinstance(r.get("pid"), int) and roster.pid_alive(r["pid"]) and roster.listed_row(r, rows)}

    def _free_native_name(self, peer, fixed, live, claude_names) -> dict | None:
        """A discovered Muse/Vibe/Grok peer renamed to its first free alias when its name is taken; None when nothing is free.

        Taken: another peer's name, alias or target, or a live Claude row's name. Aliases another holder owns are dropped."""
        taken = set(claude_names())
        for other in (*fixed, *live.values()):
            taken.update((other['name'], other['target'], *other.get('aliases', [])))
        aliases = [a for a in peer.get('aliases', []) if a not in taken and a != peer['name']]
        if peer['name'] not in taken:
            return peer if aliases == peer.get('aliases', []) else {**peer, 'aliases': aliases}
        if not aliases:
            self.log('ADDRESS-CONFLICT', peer['target'], peer['name'])
            return None
        self.log('ADDRESS-CONFLICT', peer['target'], peer['name'], aliases[0])
        return {**peer, 'name': aliases[0], 'aliases': aliases[1:]}

    async def _refresh_native_aliases(self, name, peer) -> None:
        """Project a changed alias list onto the held Muse/Vibe/Grok peer and its live face, without respawning it."""
        held = self.peers[name]
        aliases = list(peer.get('aliases', []))
        if (name not in self.discovered or peer.get('vendor') not in ALIAS_DISCOVERY_VENDORS
                or held.get('vendor') != peer['vendor'] or held.get('target') != peer.get('target')
                or held.get('aliases', []) == aliases):
            return
        if aliases:
            held['aliases'] = aliases
        else:
            held.pop('aliases', None)
        reg = getattr(self.faces.get(name), 'reg', None)
        if reg is not None:
            reg.data.update(native_projection(held))
            reg.write()

    async def refresh_discovered(self) -> None:
        """Register a face for each newly live discovered peer and retire the ones whose record or lock went."""
        await self.adopt_peers_file()
        await self._drop_dead_holders()
        live = await asyncio.to_thread(self._live_discovered)
        await self._sync_pending_faces()
        retiring = sorted(name for name in self.discovered if name not in live or
                          (live[name]["vendor"], live[name]["target"]) !=
                          (self.peers[name]["vendor"], self.peers[name]["target"]))
        await self._start_legs_for_discovered(live, retiring)
        for name in retiring:
            await self._retire(name)
        self.pruned.intersection_update(live)
        for name, peer in live.items():
            if name in self.pruned:
                continue
            if name in self.peers:
                await self._refresh_native_aliases(name, peer)
                continue
            if peer["vendor"] == "codex":
                peer["tui"] = True  # a held writer lock is a TUI, so the turn goes through `codex queue`
            self.peers[name] = peer
            self.locks[name] = asyncio.Lock()
            self.discovered.add(name)
            try:
                await self._spawn_face(name)
            except Exception as e:
                self.log("DISCOVER-REGISTER-FAILED", name, type(e).__name__, e)
                await self._retire(name)
        if self.lease is not None:
            await self._refresh_scan_rows()
            await self._publish_footer_routes()

    def _previous_grok_routes(self) -> dict:
        """Keep live Grok names across a router replacement when the same session still holds them."""
        routes = self.footer_routes
        if routes is None:
            try:
                with open(Path(self.state_dir) / FOOTER_ROUTES_FILE, "rb") as stream:
                    data = stream.read((1 << 20) + 1)
                if len(data) > 1 << 20:
                    return {}
                routes = json.loads(data)
            except (OSError, ValueError, RecursionError):
                return {}
        grok = routes.get("grok") if isinstance(routes, dict) else None
        return dict(grok) if isinstance(grok, dict) else {}

    async def _publish_footer_routes(self) -> None:
        routes = await asyncio.to_thread(self._footer_route_projection)
        if routes != self.footer_routes:
            try:
                _roster().write_json_atomic(Path(self.state_dir) / FOOTER_ROUTES_FILE, routes)
            except OSError as exc:
                self.log("FOOTER-PUBLISH-FAILED", exc)
            else:
                self.footer_routes = routes

    def _footer_route_projection(self) -> dict:
        """Project exact local session IDs from one roster snapshot."""
        ready = self.peer_readiness()
        snapshot = self._host_session_snapshot(local_only=True)
        _, agents = self.roster_rows("", ready, snapshot=snapshot, include_session_ids=True, local_only=True)
        peer_addresses = {address for peer in self.peers.values()
                          for address in (peer["name"], peer["target"], *peer.get("aliases", ()))}
        candidates = {}
        for row in agents:
            if not row.get("this_box") or row.get("stale"):
                continue
            name = row["name"]
            if name in self.peers and (name in self.faces or name in self.fd_unbound) and ready.get(name):
                candidates.setdefault((row["vendor"], self.peers[name]["target"]), []).append(name)
            elif name in self.pending_legs and (name in self.faces or name in self.fd_unbound):
                candidates.setdefault((row["vendor"], self.pending_legs[name]["target"]), []).append(name)
            elif row.get("leg_mode") == "pending":
                continue
            elif name not in peer_addresses:
                for sid in row.get("session_ids", ()):
                    candidates.setdefault((row["vendor"], sid), []).append(name)

        routes = {}
        for (vendor, sid), names in candidates.items():
            if len(names) == 1:
                name = names[0]
            else:
                try:
                    name = self.pick_peer(sid)
                except ValueError:
                    continue
                if name not in names:
                    continue
            routes.setdefault(vendor, {})[sid] = name
        return routes

    async def _sync_pending_faces(self) -> None:
        """One face per pending leg: stop the ones whose leg left `pending_legs` (gone, or promoted to a live peer, whose face takes the same endpoint); spawn or repair the rest.

        The face registers `leg_mode: pending`, so the registry mirror carries the row far; a frame
        sent to it spools through the pending branch and never invokes a live turn adapter.
        """
        for name in sorted(self.pending_faces - set(self.pending_legs)):
            if name in self.faces:
                await self._stop_face(name)
            self.pending_faces.discard(name)
        for name in sorted(self.pending_legs):
            if name in self.peers:
                continue
            proc = self.faces.get(name)
            if proc is not None and proc.poll() is None:
                continue
            try:
                if proc is not None:
                    await self._stop_face(name)
                await self._spawn_face(name)
            except Exception as exc:
                self.log("PENDING-FACE-FAILED", name, type(exc).__name__, exc)
                if name in self.faces:
                    await self._stop_face(name)

    async def _read_peers_file(self):
        if not self.peers_file:
            return None, None
        try:
            st = os.stat(self.peers_file)
        except OSError:
            self._peer_file_snapshot = (None, None)
            self._adopted_stamp = None
            return self._peer_file_snapshot
        stamp = (st.st_dev, st.st_ino, st.st_ctime_ns, st.st_mtime_ns, st.st_size)
        if stamp != self._peer_file_snapshot[0]:
            unsupported = []
            try:
                rows = await asyncio.to_thread(_contract().load_peers, self.peers_file, unsupported=unsupported)
            except OSError as exc:
                self.log("PEER-CONFIG-FAILED", exc)
                return None, None
            except (ValueError, _contract().PeerConfigError) as exc:
                self.log("PEER-CONFIG-FAILED", exc)
                rows = None
            for reason in unsupported:
                self.log("PEER-SKIPPED", reason)
            self._peer_file_snapshot = (stamp, rows)
        return self._peer_file_snapshot

    async def adopt_peers_file(self) -> None:
        """Adopt changed Codex rows once per file generation, preserving live holder checks."""
        stamp, rows = await self._read_peers_file()
        if rows is None or stamp == self._adopted_stamp:
            return
        self._adopted_stamp = stamp
        rows = [r for r in rows if r.get("vendor") == "codex" and _is_em_row(r)]
        if not rows:
            return
        metadata = await asyncio.to_thread(codex_thread_metadata, self.codex_home, [r["target"] for r in rows])
        for row in rows:
            name, target = row["name"], row["target"]
            if not codex_is_sendable_root(metadata.get(target, {})):
                continue
            current = self.peers.get(name)
            if current is not None and name not in self.discovered:
                binding_changed = (row.get("address_version") == 1 and current["vendor"] == "codex"
                                   and current["target"] == target and current != row)
                if binding_changed or any(current.get(k) != row.get(k) for k in ("codexPid", "codexProcStart")):
                    self.peers[name] = dict(row)
                    self._clear_holder_gone(name)
                    try:
                        await (self.restart_face(name) if name in self.faces else self._spawn_face(name))
                    except Exception as e:
                        self.log("ADOPT-REFRESH-FAILED", name, type(e).__name__, e)
                continue
            if any(n not in self.discovered and p["target"] == target
                   and (p["vendor"] != "codex" or p.get("address_version") or not row.get("address_version"))
                   for n, p in self.peers.items()):
                continue
            for n in [n for n, p in self.peers.items()
                      if n in self.discovered and (n == name or p["target"] == target)]:
                await self._retire(n)
            self.peers[name] = dict(row)
            self.locks[name] = asyncio.Lock()
            try:
                await self._spawn_face(name)
            except Exception as e:
                self.log("ADOPT-REGISTER-FAILED", name, type(e).__name__, e)
                if name in self.faces:
                    await self._stop_face(name)
                self.peers.pop(name, None)
                self.locks.pop(name, None)
                self.outbox.pop(name, None)
                continue
            self.log("adopted", name)

    async def _retire(self, name) -> None:
        """Drop a discovered peer: stop its face, remove its registry files and endpoint."""
        if name in self.faces:
            await self._stop_face(name)
        else:
            self._remove_faceless_registration(name)
        self.peers.pop(name, None)
        self.locks.pop(name, None)
        self.outbox.pop(name, None)
        self.discovered.discard(name)
        self.fd_unbound.discard(name)
        self.log("retired", name)

    def _gone_peer_names(self, faces, transports, bindings) -> tuple:
        """(discovered face names, transport face names) whose peer has a positive death witness."""
        verdict = _core_module("registry_liveness").peer_gone
        live = {os.getpid()}
        rows = None
        if transports:
            rows = self._scan_rows.get()
            if rows is None:
                rows = self._session_rows()
        abortable = self._scan_abortable.get()

        def gone(entries, **kwargs) -> list:
            found = []
            for name, rec in entries:
                if abortable and self.stop_requested.is_set():
                    raise _ScanAborted()
                if verdict(rec, live_router_pids=live, **kwargs) is True:
                    found.append(name)
            return found

        return gone(faces), gone(transports, transport_bindings=bindings, session_rows=rows)

    async def _prune_gone_peers(self) -> None:
        """Retire each discovered face and release each transport face whose peer is positively gone, unlinking its record."""
        if self.draining or self.lease is None:
            return
        faces = [(n, dict(f.reg.data)) for n, f in self.faces.items() if n in self.discovered]
        transports = [(n, dict(reg.data)) for n, (_, reg) in self.transport_servers.items()
                      if not self.transport_sending.get(n)]
        if not faces and not transports:
            return
        bindings = {n: b for n, b in self.transport_origins.items() if isinstance(b, dict)}
        gone_faces, gone_transports = await asyncio.to_thread(self._gone_peer_names, faces, transports, bindings)
        for name in gone_faces:
            if name in self.faces and name in self.discovered and not self.draining:
                self.pruned.add(name)
                await self._retire(name)
                self.log("REGISTRY-PRUNED", name, "face")
        if gone_transports:
            async with self.transport_lock:
                for name in gone_transports:
                    if name in self.transport_servers and not self.transport_sending.get(name) and not self.draining:
                        self._release_transport(name, forget=True)
                        self.log("REGISTRY-PRUNED", name, "transport")

    def _remove_faceless_registration(self, name) -> None:
        """Remove this generation's registry row and key for a retired peer whose face is already gone."""
        peer = self.peers.get(name)
        if not peer or peer.get("vendor") != "mistral" or not self.owner_start:
            return
        try:
            Registration(name, self.endpoint_of(name), self.sessions_dir, vendor="mistral", peer=peer,
                         owner_start=self.owner_start).remove()
        except OSError as exc:
            self.log("RETIRE-REGISTRY-REMOVE-FAILED", name, exc)

    async def _scan_discovered(self) -> None:
        _install_file_counter()
        self._scan_abortable.set(True)
        seen = None
        seen_activity = self.activity
        last_floor = time.monotonic()
        while True:
            await asyncio.sleep(LEG_SCAN_SECONDS)
            phases = {}
            cycle_start = _discovery_probe()
            fingerprint, activity = self._discovery_fingerprint(), self.activity
            unchanged = fingerprint == seen and activity == seen_activity
            floor_due = time.monotonic() - last_floor >= DISCOVERY_FLOOR_SECONDS
            seen, seen_activity = fingerprint, activity
            if unchanged:
                self.discovery_skipped += 1
            if floor_due:
                last_floor = time.monotonic()
            try:
                with _PhaseMeter(phases, "check_control_socket"):
                    await self.check_control_socket()
                self._settle_owed()
                await self._restore_face_keys()
                if floor_due or not unchanged:
                    if self.legs_dir:
                        for conv in await asyncio.to_thread(reap_child_leg_records, self.legs_dir):
                            self.log("leg-record-child-reaped", conv)
                    await self._take_scan_rows()
                    with _PhaseMeter(phases, "refresh_discovered"):
                        await self.refresh_discovered()
                    await self._refresh_scan_rows()
                    with _PhaseMeter(phases, "prune_gone_peers"):
                        await self._prune_gone_peers()
                    with _PhaseMeter(phases, "repair_faces"):
                        await self._repair_faces()
                async with self.mirror_lock:
                    with _PhaseMeter(phases, "expire_mirror_routes"):
                        self._expire_mirror_routes()
                if floor_due or not unchanged:
                    await self._refresh_scan_rows()
                    with _PhaseMeter(phases, "reconcile_transports"):
                        await self._reconcile_transports()
                    # invariant: never awaited here, so a slow listing cannot hold back queue_drain
                    if self.roster_publish is None or self.roster_publish.done():
                        self.roster_publish = asyncio.create_task(self._publish_roster(phases))
            except _ScanAborted:
                pass
            except Exception as e:
                self.log("DISCOVER-SCAN-FAILED", type(e).__name__, e)
            self._scan_rows.set(None)
            try:
                with _PhaseMeter(phases, "queue_drain"):
                    for failure in await asyncio.to_thread(_drain_queued_sessions):
                        self.log("QUEUE-DRAIN-FAILED", *failure)
            except Exception as e:
                self.log("QUEUE-DRAIN-FAILED", type(e).__name__, e)
            if self.grok_home and (self.grok_sweep_at is None
                                   or time.monotonic() - self.grok_sweep_at >= GROK_SWEEP_SECONDS):
                self.grok_sweep_at = time.monotonic()
                try:
                    await self._sweep_grok_mail()
                except Exception as e:  # noqa: BLE001 - a sweep fault never stops discovery
                    self.log("GROK-SWEEP-FAILED", type(e).__name__, e)
            self._record_discovery_cycle(cycle_start, phases, skipped=unchanged)

    async def _publish_roster(self, phases: dict) -> None:
        """Publish the listing `unimatrix-send.py --list` serves from cache, at most once per
        ROSTER_PUBLISH_MIN_SECONDS and only under the lease; a fault is logged, `_ScanAborted` propagates."""
        if self.lease is None or (self.roster_published_at is not None
                                  and time.monotonic() - self.roster_published_at < ROSTER_PUBLISH_MIN_SECONDS):
            return
        self.roster_published_at = time.monotonic()
        try:
            with _PhaseMeter(phases, "publish_roster"):
                checked_at = time.time()  # invariant: taken before the reply, so the printed age is never too young
                reply = await self._list_reply("cli")
                send = _sibling("unimatrix-send.py", "unimatrix_send_for_router")
                listing = await asyncio.to_thread(send.listing_rows, reply)
                if listing is not None and self.lease is not None:
                    # trap: written on the loop, so a cancelled publish cannot write after stop() removed the file
                    _core_module("roster_cache").write(self.state_dir, *listing, checked_at,
                                                       far_seen_max_age=_roster().FAR_SEEN_MAX_AGE_SECONDS)
        except _ScanAborted:
            raise
        except Exception as e:  # noqa: BLE001 - a publish fault never stops the scan
            self.log("ROSTER-PUBLISH-FAILED", type(e).__name__, e)

    async def _sweep_grok_mail(self, now=None) -> None:
        """Retry Grok mail no turn has carried yet, and tell its sender once when it has waited past SHOWN_BOUND_S.

        State is the pending file (`queued_at`, `reported_at`), so a restarted router reports once. A record
        without `queued_at` is never listed. A sender that is absent, `cli` or `agent-klabauter-engine` is only logged:
        a notice to a Grok sender is itself Grok mail from `agent-klabauter-engine`, and reporting on it would loop."""
        grok = _sibling("unimatrix-peer-grok.py", "unimatrix_peer_grok")
        clock = time.time() if now is None else now
        overdue = await asyncio.to_thread(grok.overdue_mail, self.grok_home, clock, grok.WAKE_INFLIGHT_SECS)
        for session_id in sorted({row["session_id"] for row in overdue}):
            last = self.grok_woken.get(session_id)
            if last is not None and clock - last < grok.WAKE_INFLIGHT_SECS:
                continue
            self.grok_woken[session_id] = clock
            result = await asyncio.to_thread(grok.wake, self.grok_home, session_id)
            self.log("GROK-WAKE", session_id, result.get("woke"), result.get("reason", ""))
        for row in overdue:
            age = clock - row["queued_at"]
            if age < grok.SHOWN_BOUND_S:
                continue
            sender = row["sender"]
            if not isinstance(sender, str) or sender in ("", "cli", "agent-klabauter-engine"):
                self.log("NOT-SHOWN", row["session_id"], row["msg_id"], f"sender={sender or '-'}")
                await asyncio.to_thread(grok.mark_reported, row["path"], clock)
                continue
            name = next((n for n, p in self.peers.items() if p.get("vendor") == "grok"
                         and p.get("target") == row["session_id"] and n not in self.superseded), row["session_id"])
            quote = " ".join(row["text"].split())[:80]
            notice = (f'not shown: your message {row["msg_id"]} ("{quote}") to {name} has waited {_age_text(age)}; '
                      "no turn has carried it. It stays pending and is tried again at the session's next turn. "
                      "Do not resend.")
            try:
                reply = await self._dispatch({"op": "send", "as": "agent-klabauter-engine", "engine_notice": True,
                                              "to": sender, "text": notice})
            except Exception as exc:  # noqa: BLE001 - a refused notice is retried at the next sweep
                reply = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            if isinstance(reply, dict) and reply.get("ok") is True:
                await asyncio.to_thread(grok.mark_reported, row["path"], clock)
                self.log("NOT-SHOWN-REPORTED", row["session_id"], row["msg_id"], f"to={sender}")
            elif age >= GROK_NOTICE_GIVE_UP_S:
                self.log("NOT-SHOWN-UNREPORTED", row["session_id"], row["msg_id"], f"to={sender}")
                await asyncio.to_thread(grok.mark_reported, row["path"], clock)
            else:
                self.log("NOT-SHOWN-NOTICE-REFUSED", row["session_id"], row["msg_id"], f"to={sender}",
                         (reply or {}).get("error") if isinstance(reply, dict) else reply)

    def _restore_registration_key(self, name, reg) -> None:
        """Re-key `reg` when its key file is gone while its own entry file stands; logs FACE-REKEYED, never raises.

        invariant: a retired registration, or one whose entry file is gone too (another owner took the endpoint),
        stays keyless."""
        try:
            if reg is None or reg.retired or os.path.exists(reg.key) or not os.path.exists(reg.entry):
                return
            reg.rotate(KEY_RESTORE_GRACE_SECONDS)
            self.log("FACE-REKEYED", name)
        except Exception as exc:  # noqa: BLE001 - one failed restore never stops the others or the scan
            self.log("FACE-REKEY-FAILED", name, type(exc).__name__, exc)

    async def _restore_face_keys(self) -> None:
        """Restore the key file of every live face, transport face and mirror route; a no-op while draining."""
        if self.draining:
            return
        for name, face in list(self.faces.items()):
            self._restore_registration_key(name, getattr(face, "reg", None))
        for name, (_, reg) in list(self.transport_servers.items()):
            self._restore_registration_key(name, reg)
        async with self.mirror_lock:
            if self.draining:
                return
            for locator, route in list(self.mirror_routes.items()):
                self._restore_registration_key(getattr(route.reg, "data", {}).get("name") or locator[1], route.reg)

    def _discovery_fingerprint(self) -> tuple:
        """Stat stamps of the Router's own discovery inputs: no reads, one stat per path, a missing path stamps None."""
        paths = [self.sessions_dir, self.legs_dir, self.codex_locks_dir, self.presence_dir, self.peers_file,
                 Path(self.state_dir) / FOOTER_ROUTES_FILE,
                 _roster().delivery_settings_home() / "host-sessions" / "agy"]
        databases = []
        try:
            for db in Path(self.codex_home).glob("state_*.sqlite"):
                version = re.fullmatch(r"state_(\d+)\.sqlite", db.name)
                if version:
                    databases.append((int(version.group(1)), db))
        except OSError:
            pass
        if databases:
            newest = max(databases)[1]
            paths += [newest, f"{newest}-wal"]
        return tuple(_stat_stamp(p) for p in paths if p is not None)

    def _record_discovery_cycle(self, cycle_start: tuple, phases: dict, skipped: bool = False) -> None:
        cycle = _probe_delta(cycle_start, _discovery_probe())
        cycle["ts"] = time.time()
        cycle["skipped"] = skipped
        cycle["phases"] = phases
        self.discovery_cycles.append(cycle)
        if cycle["cpu_ms"] > DISCOVERY_CYCLE_LOG_CPU_MS:
            self.log("DISCOVER-CYCLE", f"cpu_ms={cycle['cpu_ms']}", f"files={cycle['files']}",
                     f"bytes={cycle['bytes']}", " ".join(f"{n}={p['cpu_ms']}" for n, p in phases.items()))

    async def _repair_faces(self) -> None:
        """Restore missing listeners and replace listeners that lost their endpoint."""
        for name in list(self.peers):
            if name in self.dead_holders:
                continue
            proc = self.faces.get(name)
            if proc is not None and proc.poll() is None:
                continue
            if name in self.fd_unbound and self.fd_budget.open_count >= self.fd_budget.capacity:
                continue
            try:
                if proc is None:
                    await self._spawn_face(name)
                else:
                    await self.restart_face(name)
            except Exception as exc:
                self.log("FACE-REPAIR-FAILED", name, type(exc).__name__, exc)

    def _reconcile_orphan_faces(self) -> None:
        """Reap only locally stamped faces with matching process birth and a departed owner."""
        roster = _roster()
        try:
            paths = list(Path(self.sessions_dir).glob("*.json"))
        except OSError:
            return
        for path in paths:
            try:
                entry = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(entry, dict):
                    continue
                if entry.get("unimatrixSharedMirror") is True:
                    self._reap_shared_mirror(path, entry)
                    continue
                pid, owner, name = entry.get("pid"), entry.get("unimatrixRouterPid"), entry.get("name")
                if (type(pid) is not int or type(owner) is not int or pid <= 0 or owner <= 0
                        or (pid == os.getpid() and pid != owner) or not isinstance(name, str)
                        or entry.get("sessionId") != f"peer-{name}-{pid}"
                        or not isinstance(entry.get("messagingSocketPath"), str)
                        or (pid != owner and entry["messagingSocketPath"] != self.endpoint_of(name))
                        or entry.get("pidDomain") != roster.pid_domain()
                        or not entry.get("unimatrixRouterStart") or not entry.get("procStart")):
                    continue
                if roster.pid_alive(owner) and roster.proc_start(owner) == entry["unimatrixRouterStart"]:
                    continue
                tag = hashlib.sha256(name.encode("utf-8")).hexdigest()[:16]
                if path.name not in (f"{pid}.json", f"{pid}.{tag}.json"):
                    continue
                if pid == owner:
                    if entry["procStart"] != entry["unimatrixRouterStart"] or path.name != f"{pid}.{tag}.json":
                        continue
                    if not _transport().is_pipe(entry["messagingSocketPath"]):
                        try:
                            _transport()._remove_stale_socket(entry["messagingSocketPath"])
                        except FileExistsError:
                            pass
                elif roster.pid_alive(pid):
                    if roster.proc_start(pid) != entry["procStart"]:
                        continue
                    roster.tree_kill(pid)
                endpoint = entry["messagingSocketPath"]
                _unlink(path)
                _unlink(os.path.join(self.sessions_dir, roster.key_name(pid, endpoint)))
                if pid != owner:
                    _unlink(endpoint)
                self.log("ORPHAN-FACE-REAPED", name, pid)
                self.log("REGISTRY-PRUNED", name, "owner-router-gone", pid)
            except (OSError, ValueError, TypeError):
                continue

    def _reap_shared_mirror(self, path, entry):
        roster = _roster()
        pid, birth = entry.get("pid"), entry.get("procStart")
        remote, far = entry.get("unimatrixRemote"), entry.get(roster.FAR_SOCKET_FIELD)
        supervisor, started = entry.get("unimatrixRosterPid"), entry.get("unimatrixRosterProcStart")
        if (type(pid) is not int or pid <= 0 or roster.pid_alive(pid) or path.is_symlink()
                or entry.get("pidDomain") != roster.pid_domain() or type(supervisor) is not int or supervisor <= 0
                or not all(isinstance(v, str) and v for v in (birth, remote, far, started))):
            return
        endpoint = self._shared_mirror_endpoint((remote, far), (remote, supervisor, started))
        tag = hashlib.sha256(endpoint.encode("utf-8")).hexdigest()[:16]
        if path.name != f"{pid}.{tag}.json" or entry.get("messagingSocketPath") != endpoint:
            return
        key = path.parent / roster.key_name(pid, endpoint)
        if key.is_symlink():
            return
        credential = json.loads(key.read_text(encoding="utf-8"))
        start_field = "procStartFt" if sys.platform == "win32" else "procStart"
        if (not isinstance(credential, dict) or credential.get(start_field) != birth
                or credential.get("pidDomain") != entry["pidDomain"]
                or not re.fullmatch(r"[a-f0-9]{32}", str(credential.get("peerToken")))):
            return
        if not _transport().is_pipe(endpoint):
            try:
                present = os.lstat(endpoint)
                stamp = entry.get("unimatrixLocalSocketId")
                if stamp is None or stamp == [present.st_dev, present.st_ino]:
                    _transport()._remove_stale_socket(endpoint)
            except (FileExistsError, FileNotFoundError):
                pass
        _unlink(path)
        _unlink(key)

    async def _spawn_face(self, name, *, on_demand=False) -> None:
        if name in self.transport_sources:
            await self._bind_transport_face(name)
            return
        ep = self.endpoint_of(name)
        pending = name not in self.peers and name in self.pending_legs
        peer = self.pending_legs[name] if pending else self.peers.get(name, {})
        if self.lease is None or not self.owner_start or self.draining:
            raise RuntimeError("router generation cannot open a native face")
        if name in self.faces:
            await self._stop_face(name)
        evict = ("face",) if on_demand else ()
        if not await self._fd_admit("face", name, evict):
            self.fd_unbound.add(name)
            return
        try:
            reg = Registration(name, ep, self.sessions_dir, cwd=peer.get("cwd"), vendor=peer["vendor"],
                               peer=peer, owner_start=self.owner_start, leg_mode="pending" if pending else None)
            reg.data.update(unimatrixRouterPid=reg.pid, unimatrixRouterStart=self.owner_start)
            face = HostedFace(reg)
            handler = face_handler(reg, self._dispatch, lambda: self.faces.get(name) is face and not self.draining)
        except BaseException:
            self.fd_budget.release(name)
            raise

        async def receive(reader, writer) -> None:
            self.inflight += 1
            self.activity += 1
            self.fd_budget.touch(name)
            self.fd_active[name] = self.fd_active.get(name, 0) + 1
            try:
                await handler(reader, writer)
            finally:
                self.fd_active[name] -= 1
                if not self.fd_active[name]:
                    del self.fd_active[name]
                self.inflight -= 1

        try:
            face.server = await asyncio.wait_for(start_private_server(receive, ep), self.ready_seconds)
        except asyncio.TimeoutError as exc:
            self.fd_budget.release(name)
            raise RuntimeError(f"face {name} not ready within {self.ready_seconds}s") from exc
        except OSError as exc:
            self.fd_budget.release(name)
            if exc.errno not in FD_EXHAUSTED_ERRNOS:
                raise
            self.fd_budget.alarm(exc)
            self.fd_budget.shed("face", name)
            self.fd_unbound.add(name)
            return
        except BaseException:
            self.fd_budget.release(name)
            raise
        try:
            if not _transport().is_pipe(ep):
                info = os.lstat(ep)
                face.socket_id = info.st_dev, info.st_ino
            if self.draining:
                raise RuntimeError("router generation is draining")
            reg.write()
            superseded = reg.supersede_others()
        except BaseException:
            face.close()
            reg.remove()
            self.fd_budget.release(name)
            raise
        for old_pid in superseded:
            self.log("REGISTER-SUPERSEDED", name, "pid", old_pid, "by", reg.pid, ep)
        self.faces[name] = face
        self.fd_unbound.discard(name)
        if pending:
            self.pending_faces.add(name)
        self.log("registered", name, "pid", reg.pid, ep)

    def _fd_busy(self, key) -> bool:
        """True when the listener under budget `key` is mid-bind or serving, so it is never evicted."""
        if self.fd_active.get(key):
            return True
        kind = self.fd_budget.kind_of(key)
        if kind == "face":
            return key not in self.faces
        if kind == "mirror":
            return self._mirror_for_key(key) is None
        if kind == "transport":
            return bool(self.transport_sending.get(key)) or key not in self.transport_servers
        return True

    def _mirror_for_key(self, key) -> SimpleNamespace | None:
        endpoint = key[len("mirror:"):]
        return next((r for r in self.mirror_routes.values() if r.endpoint == endpoint), None)

    async def _fd_evict(self, key) -> None:
        """Close the idle listener under budget `key`; a face goes through `_stop_face`, so no registry row advertises it."""
        kind = self.fd_budget.kind_of(key)
        try:
            if kind == "mirror":
                route = self._mirror_for_key(key)
                if route is not None:
                    for locator, held in list(self.mirror_routes.items()):
                        if held is route:
                            del self.mirror_routes[locator]
                    self._close_mirror_route(route)
            elif kind == "face":
                if key in self.faces:
                    self.fd_unbound.add(key)
                    await self._stop_face(key)
            elif kind == "transport":
                if key in self.transport_sources:
                    self._release_listener_for_room(key)
            self.log("FD-EVICT", kind, key)
        finally:
            self.fd_budget.release(key)

    async def _fd_admit(self, kind, key, evict_kinds, label=None) -> bool:
        """Take one listener slot for `key`, evicting the least-recently-used idle holder of `evict_kinds` while full.

        False (logged FD-SHED once per name) when nothing idle can go: that one bind is refused and the peer
        stays reachable through the router's own delivery.
        """
        budget = self.fd_budget
        for _ in range(budget.capacity + 1):
            if budget.admit(kind, key):
                return True
            victim = budget.lru_idle(evict_kinds, busy=self._fd_busy) if evict_kinds else None
            if victim is None:
                break
            await self._fd_evict(victim)
        budget.shed(kind, label or key)
        return False

    async def _fd_rebind(self, address) -> None:
        """Bind the face of a shed or evicted peer the router is about to deliver to, evicting an idle listener; never raises."""
        if not isinstance(address, str) or not self.fd_unbound or self.draining:
            return
        try:
            name = address if address in self.peers else self.pick_peer(address)
        except ValueError:
            return
        if name is None or name in self.faces or name in self.dead_holders:
            if name in self.faces:
                self.fd_budget.touch(name)
            return
        if name not in self.fd_unbound or name not in self.peers:
            return
        async with self.fd_rebind_lock:
            if name in self.faces:
                return
            try:
                await self._spawn_face(name, on_demand=True)
            except Exception as exc:  # noqa: BLE001 - a failed rebind never fails the send
                self.log("FD-REBIND-FAILED", name, type(exc).__name__, exc)

    def loop_exception_handler(self, loop, context) -> None:
        """asyncio logs an accept-side EMFILE and pauses the listener; route it to the alarm instead of the default log."""
        exc = context.get("exception")
        if isinstance(exc, OSError) and exc.errno in FD_EXHAUSTED_ERRNOS:
            self.fd_budget.alarm(exc)
            return
        if isinstance(exc, BaseException):
            self.log_exception("loop", exc, repr(context.get("message")))
        else:
            self.log("LOOP-ERROR", repr(context.get("message")))
        loop.default_exception_handler(context)

    async def restart_face(self, name):
        """Replace this name's listener and credentials at its stable endpoint."""
        await self._stop_face(name)
        await self._spawn_face(name)

    async def _stop_face(self, name) -> None:
        old = self.faces.pop(name)
        self.pending_faces.discard(name)
        try:
            retirement = asyncio.create_task(asyncio.to_thread(old.reg.retire))
            try:
                await asyncio.shield(retirement)
            except asyncio.CancelledError:
                await retirement
                raise
        finally:
            old.close()
            self.fd_budget.release(name)

    async def _bind_control(self):
        return await start_private_server(self._on_ctl, self.ctl)

    def _ctl_inode(self):
        if sys.platform == "win32":
            return None
        try:
            return os.stat(self.ctl).st_ino
        except OSError:
            return None

    async def check_control_socket(self):
        """Tick check: the control path must still be the inode this router bound; else rebind, or ask to stop."""
        if self.server is None or self.ctl_ino is None or self._ctl_inode() == self.ctl_ino:
            return
        self.log("CTL-SOCKET-LOST", self.ctl)
        try:
            self.server.close()
            self.server = None
            if os.path.exists(self.ctl) and not stat.S_ISSOCK(os.lstat(self.ctl).st_mode):
                os.unlink(self.ctl)  # the lease owns this path; only a live socket is another owner's
            self.server = await self._bind_control()
            self.ctl_ino = self._ctl_inode()
        except Exception as e:
            self.log("CTL-REBIND-FAILED", type(e).__name__, e)
            self.stop_requested.set()

    async def stop(self) -> None:
        """Remove every entry, key, endpoint, key file and child this router wrote.

        Endpoints are unlinked only when this router bound them, so a router that lost the lease or
        a face bind never removes another owner's endpoint.
        """
        self.draining = True
        if self.scanner is not None:
            self.scanner.cancel()
            await asyncio.gather(self.scanner, return_exceptions=True)
            self.scanner = None
        if self.roster_publish is not None:
            self.roster_publish.cancel()
            await asyncio.gather(self.roster_publish, return_exceptions=True)
            self.roster_publish = None
        bound = self.server is not None
        if bound:
            self.server.close()
            self.server = None
        self._close_transport_servers()
        self.owed_writes.clear()
        for _, reg in self.transport_servers.values():
            self._remove_or_owe(reg.entry, reg.key)
        self.transport_servers.clear()
        self.transport_sources.clear()
        self.transport_targets.clear()
        for delay in OWED_RETRY_SECONDS:
            if not self.owed_removals:
                break
            await asyncio.sleep(delay)
            self._settle_owed()
        if self.owed_removals:
            self.log("REMOVE-LEFT-OWED", *self.owed_removals)
        for route in self.mirror_routes.values():
            self._close_mirror_route(route)
        self.mirror_routes.clear()
        for t in [*self.tasks, *self.age_tasks]:
            t.cancel()
        for name in list(self.faces):
            await self._stop_face(name)
        if bound:
            _unlink(self.ctl)
        if self.pid_file is not None:
            _unlink(self.pid_file)
            self.pid_file = None
        if self.lease is not None:
            _unlink(os.path.join(self.state_dir, _core_module("roster_cache").FILE_NAME))
            _transport().unlock_file(self.lease)
            self.lease.close()
            self.lease = None

    # -- routing

    async def drain(self, timeout=DRAIN_SECONDS):
        """Stop accepting control connections, then wait for in-flight requests and delivery tasks; False on timeout."""
        self.draining = True
        for face in self.faces.values():
            if isinstance(face, HostedFace):
                face.close()
        if self.server is not None:
            self.server.close()
        self._close_transport_servers()
        for route in self.mirror_routes.values():
            self._close_mirror_route(route, unregister=False)
        deadline = time.monotonic() + timeout
        while self.inflight > 0 or self.tasks:
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(0.02)
        return True

    async def _on_ctl(self, reader, writer) -> None:
        self.inflight += 1
        self.activity += 1
        try:
            await self._serve_ctl(reader, writer)
        finally:
            self.inflight -= 1

    async def _serve_ctl(self, reader, writer) -> None:
        try:
            line = await reader.readline()
            resp = await self._dispatch(json.loads(line)) if line.strip() else {"ok": True}
        except (ValueError, OSError) as e:
            self.log_exception("ctl-request", e)
            resp = {"ok": False, "error": f"bad request: {e}"}
        written = False
        try:
            writer.write((json.dumps(resp) + "\n").encode())
            await writer.drain()
            written = True
        except OSError:
            pass
        finally:
            writer.close()
            if not written:
                self._reply_unwritten(resp)
            elif isinstance(resp, dict):
                handed = [self._handed.pop(i) for i in resp.get("held_for_you_ids") or [] if i in self._handed]
                for name in {n for n, _m in handed}:
                    ids = [m["id"] for n, m in handed if n == name]
                    self._journal_codex(name, ids, "injected", {i: {"outcome": HANDED_ON_SEND} for i in ids})

    async def _drain_thread(self, sid) -> dict:
        """Op drain: claim every unread message of Codex thread `sid` for its PostToolUse hook, which settles or releases the rows.

        invariant: an unechoed item's native copy is withdrawn before its text is claimed (`_reclaim_items`); one that cannot be withdrawn stays in the native queue and is not returned. A row is claimed by rename, so hook, send and flush never give one id twice."""
        names = [n for n, row in self.peers.items() if row.get("vendor") == "codex" and row.get("target") == sid]
        if not names or not isinstance(sid, str):
            return {"ok": False, "error": f"no Codex peer for thread {sid!r}"}
        boxes = []
        for name in names:
            self._drain_orphans(name)
            if name in self.outbox:
                boxes.append((name, self.outbox[name]))
        await asyncio.gather(*(self._reclaim_items(n, self._unread_items(b), WITHDRAW_SEND_TIMEOUT_S) for n, b in boxes),
                             return_exceptions=True)
        taken, peer = [], names[-1]
        for name, box in boxes:
            for m in box["held"]:
                try:
                    os.utime(self._held_spool_path(m["id"]))  # trap: a claim's age is its mtime
                except OSError:
                    continue
                if self._spool_move(m["id"], ".json", ".claimed"):
                    taken.append(m)
                    peer = name
                    self.log("HANDED-ON-HOOK", name, m["id"])
        taken.sort(key=lambda m: m["received"])
        spool = _sibling("unimatrix-codex-held-drain.py", "unimatrix_codex_held_drain")._spool_module()
        text = spool.render_context([spool.HeldRecord(msg_id=m["id"], sender=str(m.get("sender") or ""), text=m["text"],
                                                      received=m["received"]) for m in taken])
        return {"ok": True, "peer": peer, "text": text or None, "ids": [m["id"] for m in taken], "drained": True}

    def _reply_unwritten(self, resp) -> None:
        """A send reply that never reached its client: the messages it handed on send go back to their outbox (rows `.handed` to `.json`, a fresh deliver_by and bound check), and the undelivered ids it reported are reported again on the next reply."""
        if not isinstance(resp, dict):
            return
        if resp.get("drained"):
            for i in resp.get("ids") or []:
                self._spool_move(i, ".claimed", ".json")
        handed = [self._handed.pop(i) for i in resp.get("held_for_you_ids") or [] if i in self._handed]
        for name in {n for n, _m in handed}:
            box, msgs = self.outbox.get(name), [m for n, m in handed if n == name]
            if box is None:
                self._record_undelivered(name, msgs, "failed")
                continue
            ids = [m["id"] for m in msgs]
            for i in ids:
                if i in self.undelivered:
                    self.undelivered[i]["landed"] = False
            box["evidence"] = {i: t for i, t in box.get("evidence", {}).items() if i not in ids}
            for m in msgs:
                if not self._spool_move(m["id"], ".handed", ".json"):
                    self._spool_held(name, m)
                m["flushed"] = asyncio.Event()
                m["deliver_by"] = time.time() + min(HOLD_BOUND_S, INFLIGHT_AGE_BOUND_S)
            box["held"] = sorted([*box["held"], *msgs], key=lambda m: m["received"])
            self.log("HANDED-REOFFERED", name, ",".join(ids), "reply-unwritten")
            for m in msgs:
                self._schedule_bound_check(name, m)
        for mid in resp.get("undelivered") or {}:
            if mid in self.undelivered:
                self.undelivered[mid]["reported"] = False

    async def _list_reply(self, sender: str) -> dict:
        """The `list` op's reply as `sender` sees it."""
        daemon_ready = await self._daemon_list_ready()
        details, ready, reachable, agents = await asyncio.to_thread(self._list_roster, sender, daemon_ready)
        sessions = sorted(details)
        listed = {n: p for n, p in self.peers.items()
                  if n not in self.dead_holders or n in daemon_ready or n in self.daemon_queue_full}
        details.update({name: {"vendor": peer["vendor"], "box": _contract().local_box(), "cwd": peer.get("cwd") or ""}
                        for name, peer in listed.items()})
        return {"ok": True, "peers": sorted(listed), "reachable": reachable, "sessions": sessions,
                "details": details, "ready": ready, "agents": agents,
                "roster_errors": self._roster_failures(),
                "codex_pending": {n: self._queue_full_pending(n, self.codex_pending(n))
                                  for n, p in listed.items() if p.get("vendor") == "codex"}}

    async def _dispatch(self, req) -> dict:
        """`_dispatch_folded`; a send reply also carries what the sender's own Codex outbox held and any undelivered report."""
        resp = await self._dispatch_folded(req)
        if (isinstance(req, dict) and req.get("op") == "send"
                and req.get("engine_notice") is not True and isinstance(resp, dict)):
            await self._annotate_send(req, resp)
        return resp

    def _sender_names(self, req) -> list:
        """The roster names a send/resend request's sender answers to: the router peer owning `as_target`, then `as`, then `as_session`."""
        names = []
        target = req.get("as_target")
        if isinstance(target, str) and target:
            hits = [n for n, row in self.peers.items() if row.get("target") == target]
            live = [n for n in hits if n not in self.superseded] or hits
            if live:
                names.append(live[-1])
        names += [v for v in (req.get("as"), req.get("as_session")) if isinstance(v, str) and v and v not in names]
        return names

    async def _annotate_send(self, req, resp) -> None:
        """Hand every unread message of the sending Codex session back in `resp` (held_for_you, held_for_you_ids), oldest first across all its outboxes, and attach the sender's unreported undelivered ids.

        The sender's unechoed inflight, superseded and aged items are reclaimed first, one withdraw call per outbox bounded by WITHDRAW_SEND_TIMEOUT_S; what did not settle stays queued and the reply goes out without it.

        invariant: a message is taken by renaming its row `.json` to `.handed`; a lost rename means a hook owns it and it stays out of the reply, so a hook claim and a send in one poll never both give the text. The `injected` row and the row's removal wait for `_serve_ctl` to write the reply (`_handed`)."""
        names = self._sender_names(req)
        now = time.time()
        targets = {req.get("as_target"), *((self.peers.get(n) or {}).get("target") for n in names)} - {None, ""}
        boxed = [n for n in self.outbox if n not in names and (self.peers.get(n) or {}).get("target") in targets]
        boxes = []
        for name in [*names, *boxed]:
            self._drain_orphans(name)
            box = self.outbox.get(name)
            if box is None or (self.peers.get(name) or {}).get("vendor") != "codex":
                continue
            box["last_send_at"] = now
            boxes.append((name, box))
        await asyncio.gather(*(self._reclaim_items(n, self._unread_items(b), WITHDRAW_SEND_TIMEOUT_S) for n, b in boxes),
                             return_exceptions=True)
        taken = []
        for name, box in boxes:
            held = []
            for m in sorted(box["held"], key=lambda m: m["received"]):
                path = self._held_spool_path(m["id"])
                if path.exists():
                    if not self._spool_move(m["id"], ".json", ".handed"):
                        continue
                elif path.with_suffix(".claimed").exists() or path.with_suffix(".hooked").exists():
                    continue
                held.append(m)
            if not held:
                continue
            box["held"] = [m for m in box["held"] if m not in held]
            for m in held:
                if "flushed" in m:
                    m["flushed"].set()
                self.log("HANDED-ON-SEND", name, m["id"], f"latency_s={now - m['received']:.1f}")
            ids = [m["id"] for m in held]
            self._mark_landed(box, ids, retire=True)
            self._note_evidence(box, held, "HANDED-ON-SEND")
            self._handed.update({m["id"]: (name, m) for m in held})
            for stale in list(self._handed)[:-BOX_HISTORY_BOUND]:
                del self._handed[stale]
            box.pop("aged_while_sending", None)
            box.pop("aged_while_sending_at", None)
            taken += held
        if taken:
            taken.sort(key=lambda m: m["received"])
            resp["held_for_you"] = self._coalesce(taken)
            resp["held_for_you_ids"] = [m["id"] for m in taken]
        reports = {}
        for mid, ent in self.undelivered.items():
            if ent["sender"] not in names:
                continue
            if not ent["reported"]:
                ent["reported"] = True
                reports[mid] = {"to": ent["to"], "sent_at": ent["sent_at"], "outcome": ent["outcome"]}
                if ent.get("landed_at"):
                    reports[mid]["landed_at"] = ent["landed_at"]
            if ent["landed"]:
                self._mark_landed(self.outbox.get(ent["to"]), [mid], retire=True)
        if reports:
            resp["undelivered"] = reports

    def _mark_landed(self, box, ids, retire=False) -> None:
        """Mark each of `ids` landed in the resend store and drop it from the box's aged-while-sending list; with `retire`, also from its aged/late outcome and late-latency records.

        invariant: only an id that reached the peer (echo or hand-on-send) is passed here; a late-echoed id keeps its LATE outcome until its sender's next send retires it."""
        for i in ids:
            ent = self.undelivered.get(i)
            if ent and not ent["landed"]:
                # A sender already told "undelivered" is told once more that it landed; one never told hears nothing.
                ent.update(landed=True, landed_at=time.time(), outcome=DELIVERED_LATE_OUTCOME, reported=not ent["reported"])
        if box is None:
            return
        if box.get("aged_while_sending"):
            kept = [i for i in box["aged_while_sending"] if i not in ids]
            if kept:
                box["aged_while_sending"] = kept
            else:
                box.pop("aged_while_sending", None)
                box.pop("aged_while_sending_at", None)
        if retire:
            for key in ("outcomes", "late_latency_s", "evidence", "senders"):
                if box.get(key):
                    box[key] = {i: v for i, v in box[key].items() if i not in ids}

    def _journal_replied(self, replier, target) -> None:
        """A send from Codex peer `replier` to `target` journals `replied` (detail reply_to) for each id `replier` was handed from `target` and has not yet replied to, then drops those ids' senders.

        invariant: only an id with delivery evidence (box["evidence"]) and a recorded sender equal to `target` is a reply; the pair rule is the only correlation, since no reply-to id travels on the wire."""
        box = self.outbox.get(replier)
        if not box or not box.get("senders"):
            return
        evidence = box.get("evidence", {})
        ids = [i for i, s in box["senders"].items() if s == target and i in evidence]
        if not ids:
            return
        box["senders"] = {i: s for i, s in box["senders"].items() if i not in ids}
        self._journal_codex(replier, ids, "replied", {i: {"reply_to": target} for i in ids})

    @staticmethod
    def _note_evidence(box, msgs, tag=None) -> None:
        """Record each of `msgs`' sender under box["senders"] and, given a DELIVERY_EVIDENCE `tag`, that tag under box["evidence"] (both bounded); `codex_pending` reads them.

        invariant: the first evidence tag recorded for an id is kept."""
        senders = {**box.get("senders", {}), **{m["id"]: m.get("sender") for m in msgs}}
        box["senders"] = dict(list(senders.items())[-BOX_HISTORY_BOUND:])
        if tag:
            ev = {**{m["id"]: tag for m in msgs}, **box.get("evidence", {})}
            box["evidence"] = dict(list(ev.items())[-BOX_HISTORY_BOUND:])

    def _record_undelivered(self, peer, msgs, outcome) -> None:
        """Keep each of `msgs`' sender, text and send time in the resend store (bounded) so its sender is told it was undelivered and can re-send it (a still-held id reported overdue is kept here too; `_resend` refuses it while live).

        invariant: an entry already re-sent is never overwritten, so one id is re-sent at most once."""
        for m in msgs:
            if (self.undelivered.get(m["id"]) or {}).get("resent"):
                continue
            self.undelivered.pop(m["id"], None)
            self.undelivered[m["id"]] = {"sender": m.get("sender"), "to": peer, "text": m["text"], "sent_at": m["received"],
                                         "outcome": outcome, "reported": False, "resent": False, "landed": False}
            self.log("UNDELIVERED-RECORDED", peer, m["id"], f"from={m.get('sender')}", f"outcome={outcome}")
        for sender in {m.get("sender") for m in msgs}:
            mine = [i for i, e in self.undelivered.items() if e["sender"] == sender]
            for i in mine[:max(0, len(mine) - UNDELIVERED_BOUND)]:
                gone = self.undelivered.pop(i)
                if not gone["reported"]:
                    self.log("UNDELIVERED-EVICTED", gone["to"], i, f"from={sender}")
        for i in list(self.undelivered)[:max(0, len(self.undelivered) - UNDELIVERED_BOUND * 8)]:
            gone = self.undelivered.pop(i)
            if not gone["reported"]:
                self.log("UNDELIVERED-EVICTED", gone["to"], i, f"from={gone['sender']}")

    async def _resend(self, req) -> dict:
        """Op resend: re-enter `turn()` once with the kept text of an undelivered id; refuses an unknown or already re-sent id, a `from` that is not its original sender, and an id whose echo landed."""
        mid = req.get("id")
        ent = self.undelivered.get(mid) if isinstance(mid, str) else None
        if ent is None:
            return {"ok": False, "error": f"no undelivered message {mid!r} to re-send (unknown or expired)"}
        if ent["sender"] not in self._sender_names({**req, "as": req.get("from")}):
            return {"ok": False, "error": f"{mid} was sent by {ent['sender']}; only its original sender can re-send it"}
        if ent["text"] is None:
            return {"ok": False, "error": f"{mid} expired with its text lost when the router restarted; it cannot be re-sent"}
        if ent["landed"]:
            return {"ok": False, "error": f"{mid} already landed: its echo arrived after it was reported"}
        if mid in self._live_ids():
            return {"ok": False, "error": f"{mid} is still pending: its text is kept for {ent['to']} and offered again at its next turn, tool call or send; a resend would duplicate it"}
        if ent["resent"]:
            return {"ok": False, "error": f"{mid} was already re-sent"}
        peer = ent["to"]
        if peer not in self.peers or (self.peer_stale(peer) and not self._dormant_peer(peer)):
            return {"ok": False, "error": f"{peer} is not a live peer to re-send to"}
        ent["resent"] = True
        reply = await self.turn(peer, ent["text"], source_name=ent["sender"], msg_id=mid,
                                **({"on_reply": self._log_final_answer_dropped(peer, ent["sender"])}
                                   if self.peers[peer]["vendor"] == "codex" else {}))
        if not_handed(reply):
            ent["resent"] = False
            return {"ok": False, "error": str(reply).strip()}
        out = {"ok": True, "resent": mid, "to": peer}
        if reply == HELD_REPLY:
            out.update({"held": True, **self.codex_pending(peer), **getattr(reply, "wake", {})})
        elif isinstance(reply, dict):
            out.update({k: v for k, v in reply.items() if k in ("injected", "queued", "steered", "msg_id")})
        return out

    def _roster_failures(self) -> list:
        """The current remote roster-failure records (`read_roster_failures`); [] when none stand or the read fails."""
        try:
            return [r for r in _roster().read_roster_failures() if isinstance(r, dict) and isinstance(r.get("box"), str)]
        except Exception as exc:  # noqa: BLE001 - a roster-state read never turns a miss into a fault
            self.log("ROSTER-STATE-READ-FAILED", type(exc).__name__, exc)
            return []

    @staticmethod
    def _failure_text(rec) -> str:
        """`roster of <box> failed (verb=<verb> rc=<rc>: <reason>)` for one roster-failure record."""
        reason = f": {rec['reason']}" if rec.get("reason") else ""
        return f"roster of {rec['box']} failed (verb={rec.get('verb') or 'roster'} rc={rec.get('rc')}{reason})"

    def _named_roster_failure(self, to, resp, failures) -> "dict | None":
        """The miss reply for a suffixed `to` whose box has a roster-failure record, naming that failure with no `same_stem`; None otherwise."""
        label = to.partition(".")[2]
        if not failures or not label:
            return None
        typed_box = _contract().box_id(label)
        for rec in failures:
            if rec["box"] == typed_box:
                out = {k: v for k, v in resp.items() if k != "same_stem"}
                out["error"] = f"{self._failure_text(rec)}; {to} cannot be resolved until it recovers"
                return out
        return None

    async def _dispatch_folded(self, req) -> dict:
        """`_dispatch_once`, then for a send that found no row at all: retry once under the one live name
        that equals the address ignoring case, refuse several, or answer the live names sharing its stem."""
        try:
            resp = await self._dispatch_once(req)
        except OSError as exc:
            if exc.errno in FD_EXHAUSTED_ERRNOS:
                self.fd_budget.alarm(exc)
            raise
        if (not isinstance(req, dict) or req.get("op") != "send" or not isinstance(resp, dict)
                or resp.get("ok") or resp.get("miss") is not True):
            return resp
        to = req.get("to")
        if not isinstance(to, str) or not to:
            return resp
        failures = self._roster_failures()
        named = self._named_roster_failure(to, resp, failures)
        if named is not None:
            return named
        try:
            canonical, matches, names, route, boxes = await self._fold_candidates(req.get("as"), to)
            addressing = _core_module("addressing")
            own_box = _contract().local_box()
            if canonical is None and not matches:
                stems = addressing.sharing_stem(to, names, own_box=own_box, boxes=boxes)
                if failures:
                    failed = {rec["box"] for rec in failures}
                    stems = [n for n in stems if "." not in n or _contract().box_id(n.partition(".")[2]) not in failed]
                if failures and "." not in to:
                    resp = {**resp, "error": str(resp.get("error") or
                                                 f"no session is registered under the name {to!r}{self._did_you_mean(to, self._session_rows(), names=names)}")
                            + "".join(f"; roster failed for {r['box']} (verb={r.get('verb') or 'roster'} rc={r.get('rc')})"
                                      for r in failures)}
                return {**resp, "same_stem": stems}
        except Exception as exc:  # noqa: BLE001 - the fold never turns a miss into a fault
            self.log("NAME-FOLD-FAILED", to, type(exc).__name__, exc)
            return resp
        if canonical is None:
            return {**resp, **self._fold_ambiguous(to, matches)}
        canonical = route.get(canonical, canonical)
        if canonical == to:
            return resp
        self.log("NAME-FOLDED", to, "->", canonical)
        dead = self._folded_inbox_refusal(canonical)
        if dead:
            return await self._folded_undelivered(req, canonical, dead)
        folded = await self._dispatch_once({**req, "to": canonical})
        if isinstance(folded, dict) and folded.get("ok") is False and not folded.get("msg_id"):
            return await self._folded_undelivered(req, canonical, str(folded.get("error") or "folded delivery refused"), folded)
        return {**folded, "resolved_to": canonical} if isinstance(folded, dict) else folded

    async def _fold_candidates(self, source, to) -> tuple:
        """`(canonical, matches, listed names, route, boxes)`: the one live name equal to `to` ignoring case, else
        None with the several names that match; `route` maps it to the name `_dispatch_once` takes."""
        candidates, names, route, boxes = await asyncio.to_thread(self._fold_inputs, str(source or "cli"), True)
        canonical, matches = _core_module("addressing").fold_unique(to, candidates, own_box=_contract().local_box())
        return canonical, matches, names, route, boxes

    @staticmethod
    def _fold_ambiguous(to, matches) -> dict:
        """The refusal fields for an address that differs from several live names only by case."""
        return {"error": f"ambiguous: {len(matches)} live sessions differ from {to} only by case: " + ", ".join(matches),
                "matches": matches}

    async def _fold_send_miss(self, source, to) -> tuple:
        """`(canonical, refusal)` for a send that found no session under `to`, before it is refused.

        `canonical` is the one live name equal to `to` ignoring case, `""` when there is none. `refusal` is a reply
        to return as it stands: several matching names, or a folded name with no live inbox (journalled undelivered)."""
        try:
            canonical, matches, _, route, _ = await self._fold_candidates(source, to)
        except Exception as exc:  # noqa: BLE001 - the fold never turns a miss into a fault
            self.log("NAME-FOLD-FAILED", to, type(exc).__name__, exc)
            return "", None
        if canonical is None:
            return "", ({"ok": False, **self._fold_ambiguous(to, matches)} if matches else None)
        canonical = route.get(canonical, canonical)
        if canonical == to:
            return "", None
        self.log("NAME-FOLDED", to, "->", canonical)
        dead = self._folded_inbox_refusal(canonical)
        if dead:
            return "", await self._folded_undelivered({"to": to, "as": source}, canonical, dead)
        return canonical, None

    def _peer_inbox_dead(self, name) -> bool:
        """True for a stale peer with no durable address to take a send and no held mail (`_dormant_peer`)."""
        return (self.peer_stale(name) and not self.peers[name].get("address_version")
                and not self._dormant_peer(name))

    def _folded_inbox_refusal(self, canonical) -> str:
        """Why `canonical` has no live inbox to take a folded send, else "": the liveness `_dispatch_once` applies to a peer (stale holder) or a session (`resolve_send_target`)."""
        if canonical in self.peers:
            return STALE_CODEX_ERROR if self._peer_inbox_dead(canonical) else ""
        if canonical in self.pending_legs or canonical in self.transport_sources or canonical in self.transport_origins:
            return ""
        target = self.resolve_send_target(canonical)
        return "" if target.get("endpoint") else str(target.get("error") or "no live session")

    async def _folded_undelivered(self, req, canonical, error, folded=None) -> dict:
        """The refusal for a folded send nothing took: journals a `not_handed` row under a minted msg id so `--status` reads `undelivered`, never SENT."""
        msg_id = uuid.uuid4().hex[:12]
        self.log("FOLDED-UNDELIVERED", req.get("to"), "->", canonical, msg_id, error)

        def journal() -> None:
            try:
                status = _core_module("message_status")
                _core_module("journal").append(status.deliveries_path(), {
                    "side": "router-folded", "at": time.time(), "ok": False, "observed": "not_handed",
                    "msg_id": msg_id, "from": str(req.get("as") or "cli"), "target": canonical, "error": error})
            except Exception as exc:  # noqa: BLE001 - the outcome journal never turns a refusal into a fault
                self.log("OUTCOME-JOURNAL-FAILED", canonical, "folded", type(exc).__name__, exc)

        await asyncio.to_thread(journal)
        return {**(folded or {}), "ok": False, "error": f"undelivered: {error}", "msg_id": msg_id, "resolved_to": canonical}

    def _fold_inputs(self, sender, with_boxes=False) -> tuple:
        """(candidates, listed names, route), plus a name -> box map when `with_boxes`; `route` maps a folded address to the name `_dispatch_once` takes."""
        roster, contract = _roster(), _contract()
        candidates = []
        for name, peer in self.peers.items():
            owner = ("peer", peer.get("vendor"), peer.get("target"))
            for address in {name, peer.get("target"), *peer.get("aliases", [])}:
                candidates.append((address, owner, address))
        for name, leg in self.pending_legs.items():
            owner = ("peer", "agy", leg.get("target") or name)
            for address in {name, leg.get("target"), *leg.get("aliases", [])}:
                candidates.append((address, owner, address))
        rows = self._session_rows()
        live = [r for r in rows if isinstance(r.get("name"), str) and r.get("messagingSocketPath")
                and isinstance(r.get("pid"), int) and roster.pid_alive(r["pid"]) and roster.listed_row(r, rows)]
        carriers = [(r["messagingSocketPath"], r.get("vendor") or None, _session_ids(r),
                     (r.get("vendor") or "claude", r.get("target") or r.get("sessionId") or r["messagingSocketPath"]))
                    for r in live]
        local, route = contract.local_box(), {}
        for row, (_, owner) in zip(live, _collapse_owners(carriers)):
            box_aliases = _box_id_aliases(row)
            addresses = [*contract.mirror_addresses(row), *contract.projected_addresses(row), *box_aliases,
                         *_projection_alias(row)]
            route.update({alias: row["name"] for alias in box_aliases if alias != row["name"]})
            if not any(row.get(k) for k in _MIRROR_MARKERS):
                route[f"{row['name']}.{local}"] = row["name"]
                addresses.append(f"{row['name']}.{local}")
            for address in addresses:
                if isinstance(address, str) and address not in self.peers and address not in self.transport_sources:
                    candidates.append((address, owner, address))
        listed, listed_rows = self.roster_rows(sender, snapshot=self._host_session_snapshot(rows))
        if with_boxes:
            return candidates, listed, route, {r["name"]: r.get("box") for r in listed_rows if r.get("box")}
        return candidates, listed, route

    def _codex_seat_face(self, session_id) -> dict:
        """The one live router-owned Codex face whose registered native target is `session_id`, as the
        registration fields a roster row must match; `{"ok": False}` when draining, when none or several own it."""
        if self.draining or not self.owner_start or not _contract().canonical_session_uuid(session_id):
            return {"ok": False}
        owned = []
        for name, face in self.faces.items():
            peer = self.peers.get(name)
            if (not peer or peer.get("vendor") != "codex" or peer.get("target") != session_id
                    or name in self.dead_holders or face.poll() is not None):
                continue
            row = face.reg.data
            if (row.get("unimatrixRouterPid") != os.getpid() or row.get("unimatrixRouterStart") != self.owner_start
                    or row.get("target") != session_id or self._registered_codex_binding(peer) is None):
                continue
            owned.append({key: row[key] for key in (
                "name", "sessionId", "pid", "messagingSocketPath", "unimatrixRouterPid", "unimatrixRouterStart",
            )})
        return {"ok": True, "face": owned[0]} if len(owned) == 1 else {"ok": False}

    async def _dispatch_once(self, req) -> dict:
        op = req.get("op") if isinstance(req, dict) else None
        if op == "ping":
            return {"ok": True}
        if op == "discovery-stats":
            return {"ok": True, "cycles": list(self.discovery_cycles), "skipped": self.discovery_skipped}
        if op == "drain":
            return await self._drain_thread(req.get("session_id"))
        if op == "codex-seat-face":
            return self._codex_seat_face(req.get("session_id"))
        if op == "daemon-roster":
            ready = await self._daemon_list_ready()
            dormant = await asyncio.to_thread(self._dormant_names, {
                name: p for name, p in list(self.peers.items())
                if name not in ready and p.get("vendor") == "codex" and p.get("address_version")})
            return {"ok": True, "pid": os.getpid(), "peers": [
                {"name": name, "target": self.peers[name]["target"], "vendor": "codex", "box": _contract().local_box(),
                 **({"dormant": True} if name in dormant else {})}
                for name in sorted(ready | dormant) if name not in self.faces and name not in self.fd_unbound]}
        if op == "daemon-inbound":
            name, frame = req.get("name"), req.get("frame")
            peer = self.peers.get(name) if isinstance(name, str) else None
            if (req.get("router_pid") != os.getpid() or not peer or peer.get("vendor") != "codex"
                    or not peer.get("address_version") or peer.get("target") != req.get("session_id")
                    or (name not in self.dead_holders and not self._dormant_peer(name)) or name in self.faces):
                return {"ok": False, "error": "no matching daemon-owned Codex address"}
            if (not isinstance(frame, dict) or not isinstance(frame.get("message"), dict)
                    or not isinstance(frame["message"].get("content"), str)):
                return {"ok": False, "error": "invalid inbound message"}
            _, sender, body, reply_to = self._inbound_origin(frame)
            if is_ack(body) or body.lstrip().lower().startswith("[reply]"):
                return {"ok": False, "error": "empty or acknowledgement text is not handed off"}
            wrapped = wrap_inbound(sender, body, reply_to, self._inbound_role(frame), vendor=peer.get("vendor"))

            def resend_daemon() -> "Awaitable":
                return self.turn(name, wrapped, source_name=sender, daemon_address=True)

            reply = await resend_daemon()
            reply = await self._reconcile_queue_full(name, reply, resend_daemon, self._daemon_endpoint)
            if isinstance(reply, HeldReply):
                return {"ok": True, "queued": True, "held": True, "msg_id": reply.msg_id,
                        "hold_expires_at": reply.hold_expires_at}
            return _with_deliver_when(peer.get("vendor"), _native_receipt(name, reply))
        if op == "inbound":
            peer = req.get("peer")
            if not isinstance(req.get("frame"), dict):
                return {"ok": False, "error": "unknown peer or frame"}
            if peer in self.transport_sources:
                handler = self.handle_transport_inbound
            elif peer in self.peers:
                handler = self.handle_inbound
            elif peer in self.pending_legs:
                handler = self.handle_pending_inbound
            else:
                return {"ok": False, "error": "unknown peer or frame"}
            if peer in self.peers and self.peer_stale(peer) and not self._dormant_peer(peer):
                return {"ok": False, "error": STALE_CODEX_ERROR}
            if peer in self.peers and self.peers[peer].get('vendor') == 'codex':
                metadata = codex_thread_metadata(self.codex_home, [self.peers[peer]["target"]])
                if not codex_is_sendable_root(metadata.get(self.peers[peer].get('target'), {})):
                    return {'ok': False, 'error': 'Codex target is not an independently sendable root'}
            if handler == self.handle_pending_inbound:
                refusal = await handler(peer, req["frame"])  # a face acks only a frame its leg queue took
                return {"ok": False, "error": refusal} if refusal else {"ok": True}
            if handler == self.handle_inbound and self.peers[peer]["vendor"] in NATIVE_DISCOVERY_VENDORS:
                _, sender, body, reply_to = self._inbound_origin(req["frame"])
                if is_ack(body):
                    return {"ok": False, "error": "empty or acknowledgement text is not handed off"}
                text = wrap_inbound(sender, body, reply_to, self._inbound_role(req["frame"]),
                                    vendor=self.peers[peer]["vendor"])
                msg_id = req["frame"].get("msg_id")

                async def _turn_after_ack() -> None:
                    await asyncio.sleep(FACE_ACK_GRACE_S)
                    try:
                        receipt = _native_receipt(peer, await self.turn(peer, text, source_name=sender))
                    except Exception as exc:
                        self.log_exception("turn-after-ack", exc, peer)
                        receipt = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
                    if receipt.get("ok") is not True:
                        self.log("TURN-FAILED-AFTER-ACK", "msg_id", msg_id, "peer", peer, "error", receipt.get("error"))
                    self._journal_after_ack(peer, msg_id, receipt)

                t = asyncio.create_task(_turn_after_ack())
                self.tasks.add(t)
                t.add_done_callback(self.tasks.discard)
                return {"ok": True}
            if handler == self.handle_inbound:
                async def _inbound_after_ack() -> None:
                    await asyncio.sleep(FACE_ACK_GRACE_S)
                    await handler(peer, req["frame"])

                t = asyncio.create_task(_inbound_after_ack())
            else:
                t = asyncio.create_task(handler(peer, req["frame"]))
            if handler == self.handle_transport_inbound:
                self._transport_started(peer)
                t.add_done_callback(lambda _: self._transport_done(peer, release=False))
            self.tasks.add(t)
            t.add_done_callback(self.tasks.discard)
            return {"ok": True}
        if op == "list":
            return await self._list_reply(str(req.get("as") or "cli"))
        if op == "send":
            peer, text = req.get("to"), req.get("text")
            engine_notice = req.get("engine_notice") is True
            if engine_notice and (req.get("as") != "agent-klabauter-engine" or
                                  any(key in req for key in ("as_target", "as_session", "as_session_explicit"))):
                return {"ok": False, "error": "engine notices require the fixed agent-klabauter-engine sender"}
            return_party = ""
            if "roll_call_id" in req or str(req.get("as") or "").startswith(ROLL_CALL_PARTY_PREFIX):
                refusal = await asyncio.to_thread(self._roll_call_party_refusal, req)
                if refusal:
                    return {"ok": False, "error": refusal}
                return_party = req["as"]
            try:
                await self._rebind_on_send(req)
            except Exception as exc:  # noqa: BLE001 - a rebind fault never blocks the send
                self.log("REBIND-ON-SEND-FAILED", type(exc).__name__, exc)
            by_target = {}
            for name, peer_row in self.peers.items():
                target = peer_row.get("target")
                if not engine_notice and target == req.get("as_target") and target in by_target and (
                        self.peers[by_target[target]]["vendor"] != peer_row["vendor"]):
                    return {"ok": False, "error": "sender session ID belongs to multiple registered hosts"}
                if name not in self.superseded or target not in by_target:
                    by_target[target] = name
            try:
                picked = self.pick_peer(peer)
            except ValueError as exc:
                picked, refusal = None, str(exc)
            else:
                refusal = None
            if picked is None and isinstance(peer, str):
                # A Codex v2 sub-agent cannot queue input; its sendable root parent receives it.
                ident = peer[len("codex-"):] if peer.startswith("codex-") else peer
                root = await asyncio.to_thread(self.codex_subagent_root, ident)
                if root == "":
                    return {"ok": False, "error": f"Codex sub-agent {ident} has no resolvable sendable root parent"}
                if root:
                    try:
                        picked = self.pick_peer(root)
                    except ValueError as exc:
                        return {"ok": False, "error": str(exc)}
                    if picked is None:
                        return {"ok": False, "error": f"root parent {root} of Codex sub-agent {ident} is not a live peer"}
            if picked is None and refusal:
                return {"ok": False, "error": refusal}
            peer = picked or peer
            await self._fd_rebind(peer)
            return_binding = None
            via_face = False
            if isinstance(peer, str) and (peer in self.transport_sources or peer in self.transport_origins):
                if engine_notice:
                    return {"ok": False, "error": "engine notices require a session destination"}
                # A transport face is never a delivery target: a reply to it goes to the session it carried.
                # A face a previous router carried is known only by its persisted origin, resolved live.
                origin = self.transport_origins.get(peer) or self.transport_sources.get(peer)
                if isinstance(origin, dict):
                    binding = origin
                    return_binding = binding
                    origin = binding["source"]
                    registered = bool(binding["source_id"])
                else:
                    registered = self.transport_sources.get(peer)
                    if peer not in self.transport_sources:
                        return {"ok": False, "error": f"legacy return route for {origin!r} has no session identity; "
                                "ask the original sender to send again to open a verified return route"}
                if not (origin and registered):
                    return {"ok": False, "error": f"{peer} is a transport face, not a session; its origin "
                            f"{origin or 'is unknown'} has no registered session to reply to"}
                peer = origin
                via_face = True
            # A peer's own shell knows its thread/conversation id, not the name the router gave it.
            sender = return_party or ("agent-klabauter-engine" if engine_notice else (
                by_target.get(req.get("as_target")) or str(req.get("as") or "cli")))
            as_session = req.get("as_session")
            as_target = req.get("as_target")
            session_bound = False
            if (sender not in self.peers and isinstance(as_session, str) and as_session
                    and self._session_route_bound(as_session, as_target)):
                sender, session_bound = as_session, True  # the calling session's roster name: a reply to the stamped `from` reaches it
            if (req.get("as_session_explicit") is True and sender not in self.peers
                    and (not session_bound or not as_target) and isinstance(as_session, str) and as_session):
                # An explicit --from fails closed: it never degrades to the unreplyable cli sender, and a missing as_target never binds it.
                return {"ok": False, "error": f"--from {as_session!r} is not a live session bound to this caller; "
                        "it names a session this shell does not belong to"}
            reply_to = "" if engine_notice else None
            worker_key = None
            rows = None
            if sender not in self.peers and not session_bound and isinstance(as_target, str) and as_target:
                root = await asyncio.to_thread(self.codex_subagent_root, as_target)
                if root == "":
                    return {"ok": False, "error": f"Codex sub-agent {as_target} has no resolvable sendable root parent to reply through"}
                if root:
                    reply_to = by_target.get(root) or root
                    named = self._reply_name(reply_to, root, self._session_rows())  # on the loop: it saves/restores shared resolver state
                    if not named:
                        return {"ok": False, "error": f"root parent {reply_to} of Codex sub-agent {as_target} "
                                "is not a registered session; a reply could not reach it; not sent"}
                    sender = reply_to = named
                else:
                    # A pending agy leg is unlisted in self.peers, but the router owns its record: bind the
                    # sender from it (conversation id == target) so CLI agy sessions can still send and reply.
                    pending_self = next((n for n, p in self.pending_legs.items() if p.get("target") == as_target), None)
                    sender, refusal = (pending_self, "") if pending_self else \
                        await asyncio.to_thread(self.shell_sender_binding, as_target)
                    if not sender:
                        worker = await asyncio.to_thread(self.attributed_worker_binding, req, as_target)
                        if worker is None:
                            return {"ok": False, "error": refusal}
                        sender, reply_to = worker
                        worker_key = (req.get("run"), req.get("row"))
                        if reply_to:  # the parent's address is the reply route: it must be a registered name
                            reply_to = self._reply_name(reply_to, reply_to, self._session_rows())
            if not engine_notice and sender not in self.peers and not session_bound and not reply_to and not as_target:
                rows = self._session_rows()  # also the transport send's snapshot: no await may come between
                alias = self._reply_name(sender, None, rows)
                if alias:
                    sender = alias
            if return_binding:
                sender_id = self._transport_identity(reply_to or sender)
                if sender_id and sender_id == return_binding["destination_id"]:
                    peer, expected = return_binding["source"], return_binding["source_id"]
                    sender = return_binding["destination"]
                elif sender_id and sender_id == return_binding["source_id"]:
                    peer, expected = return_binding["destination"], return_binding["destination_id"]
                    sender = return_binding["source"]
                else:
                    return {"ok": False, "error": "sender is not a registered party to this return route"}
                if not expected or self._transport_identity(peer) != expected:
                    return {"ok": False, "error": f"original session for {peer!r} is unavailable or changed; "
                            "retry when it re-registers or ask the sender to open a new conversation"}
                reply_to = None
            pending = next((p for n, p in self.pending_legs.items() if peer in (n, p["target"], *p.get("aliases", []))), None) \
                if peer not in self.peers and isinstance(peer, str) else None
            if pending is not None:
                if sender == pending["name"]:
                    return {"ok": False, "error": f"cannot send to self ({peer})"}
                if not isinstance(text, str) or is_ack(text):
                    return {"ok": False, "error": "empty or acknowledgement text is not handed off"}
                try:  # the pending leg spools the frame and acks queued; the adapter turns that into QUEUED
                    reply = await self.adapters["agy"]({**pending, "deliver_only": True, "source_name": sender},
                                                       wrap_inbound(sender, text, reply_to, vendor=pending.get("vendor")))
                except Exception as exc:
                    self.log("TURN-FAILED", pending["name"], type(exc).__name__, exc)
                    self.log_exception("turn", exc, pending["name"])
                    reply = f"not handed off: {exc}"
                if not_handed(reply):
                    return {"ok": False, "error": str(reply).strip()}
                if isinstance(reply, dict) and reply.get("queued") is True:
                    return {"ok": True, **reply}
                if isinstance(reply, dict) and reply.get("written") is True and "reply" not in reply:
                    return {"ok": True, "written": True, "msg_id": reply.get("msg_id")}
                return {"ok": True, "reply": _contract().label(pending["name"], reply)}
            if peer not in self.peers and isinstance(peer, str):
                if not isinstance(text, str) or is_ack(text):
                    return {"ok": False, "error": "empty or acknowledgement text is not handed off"}
                if engine_notice:
                    return await self._transport_send_to_session(sender, peer, text, engine_notice=True)
                if return_party:
                    return await self._transport_send_to_session(sender, peer, text, return_party=True)
                receipt_key = None
                if worker_key:
                    receipt_key = (*worker_key, peer, hashlib.sha256(text.encode("utf-8")).hexdigest())
                    if receipt_key in self.worker_receipts:
                        return {**self.worker_receipts[receipt_key], "deduplicated": True}
                    worker_label = sender
                    if reply_to:
                        sender, text = reply_to, f"[{worker_label}] {text}"
                    elif self._unsendable_source(sender, as_target, self._session_rows()):
                        # No registered originating EM: hand the fire the send to make as that EM.
                        return {"ok": True, "delivered": False,
                                "em_send_action": {"to": peer, "text": f"[{worker_label}] {text}"}}
                elif reply_to:
                    sender = reply_to
                # A dead holder's face is stopped (an agy leg that dropped to pending), so its endpoint is
                # gone: a send through it fails WinError 2. Its session still replies via a transport face.
                sender_row = self.peers.get(sender, {})
                pending_send = None
                if receipt_key:
                    # An identical concurrent send waits on the first one's outcome instead of delivering twice.
                    if receipt_key in self.worker_sends_inflight:
                        shared = await asyncio.shield(self.worker_sends_inflight[receipt_key])
                        return {**shared, "deduplicated": True} if isinstance(shared, dict) and shared.get("ok") else shared
                    pending_send = asyncio.get_running_loop().create_future()
                    self.worker_sends_inflight[receipt_key] = pending_send
                sent = {"ok": False, "error": "worker send did not complete"}
                try:
                    if sender in self.peers and sender not in self.dead_holders:
                        sent = await self._peer_send_to_session(sender, peer, text)
                    elif (as_target and sender_row.get("vendor") == "codex" and sender_row.get("target") == as_target
                            and sender_row.get("address_version")):
                        sent = await self._transport_send_to_session(sender, peer, text, bound_target=as_target)
                    else:
                        self._caller_rows.set(rows)
                        sent = await self._transport_send_to_session(sender, peer, text)
                finally:
                    if pending_send is not None:
                        self.worker_sends_inflight.pop(receipt_key, None)
                        pending_send.set_result(sent)
                if receipt_key and isinstance(sent, dict) and sent.get("ok"):
                    if len(self.worker_receipts) >= WORKER_RECEIPT_CAP:
                        self.worker_receipts.pop(next(iter(self.worker_receipts)))
                    self.worker_receipts[receipt_key] = sent
                return sent
            if peer not in self.peers:
                return {"ok": False, "error": f"no peer named {peer}", "peers": sorted(self.peers), "miss": True}
            if sender == peer:
                return {"ok": False, "error": f"cannot send to self ({peer})"}
            if not isinstance(text, str) or is_ack(text):
                return {"ok": False, "error": "empty or acknowledgement text is not handed off"}
            stale = self.peer_stale(peer)
            unaddressed = stale and ((req.get("to") != peer and not via_face) or not self.peers[peer].get("address_version"))
            if unaddressed and not self._dormant_peer(peer):
                return {"ok": False, "error": STALE_CODEX_ERROR}
            vendor = self.peers[peer]["vendor"]
            deliver_only = not engine_notice and sender in self.peers and vendor == "agy"
            hold_final = vendor == "codex" and not stale
            on_reply = self._log_final_answer_dropped(peer, sender) if hold_final else None

            wrapped = wrap_inbound(sender, text, reply_to, vendor=vendor)

            def resend_peer() -> "Awaitable":
                return self.turn(peer, wrapped, deliver_only=deliver_only,
                                 source_name=sender, **({"daemon_address": True} if stale and not unaddressed else {}),
                                 **({"on_reply": on_reply} if hold_final else {}))

            reply = await resend_peer()
            if not not_handed(reply):
                self._journal_replied(sender, peer)
            if vendor in NATIVE_DISCOVERY_VENDORS:
                return _native_receipt(peer, reply)
            if vendor == "codex" and _queue_full_depth(reply) is not None:
                reply = await self._reconcile_queue_full(
                    peer, reply, resend_peer, self._daemon_endpoint if stale else lambda codex: codex.socket_path())
                if _queue_full_depth(reply) is not None:
                    return _native_receipt(peer, reply)
            if isinstance(reply, dict) and reply.get("injected") is True:
                return {"ok": True, "injected": True, "msg_id": reply.get("msg_id"),
                        **({"steered": True} if reply.get("steered") is True else {})}
            if isinstance(reply, dict) and reply.get("user_message_chunk") is True:
                return {"ok": True, "user_message_chunk": True, "session_id": reply.get("session_id"),
                        "msg_id": reply.get("msg_id")}
            if isinstance(reply, dict) and reply.get("queued") is True:
                return _with_deliver_when(vendor, {"ok": True, **reply})
            if isinstance(reply, dict) and reply.get("written") is True and "reply" not in reply:
                return {"ok": True, "written": True, "msg_id": reply.get("msg_id"),
                        **({"channel": reply["channel"]} if isinstance(reply.get("channel"), str) else {})}
            if reply == HELD_REPLY:
                return {"ok": True, "held": True, "msg_id": getattr(reply, "msg_id", None), **self.codex_pending(peer),
                        **getattr(reply, "wake", {})}
            if not_handed(reply):
                return {"ok": False, "error": str(reply).strip()}
            if vendor == "codex":
                self.log("FINAL-ANSWER-NOT-FORWARDED", peer, "->", sender)
                return {"ok": True, "written": True}
            return {"ok": True, "reply": _contract().label(peer, reply)}
        if op == "resend":
            return await self._resend(req)
        if op == "rotate":
            peer = req.get("peer")
            if not isinstance(peer, str) or peer not in self.peers:
                return {"ok": False, "error": f"no router-owned peer named {peer}"}
            face = self.endpoint_of(peer)
            try:
                return await asyncio.to_thread(
                    request_line, face, {"op": "rotate", "grace_s": req.get("grace_s", 120)}, 15,
                    _roster().authenticated_data(face, b"", self.sessions_dir))
            except (OSError, ValueError) as exc:
                self.log_exception("rotate-face", exc, peer)
                return {"ok": False, "error": f"face unreachable: {exc}"}
        if op == "resolve":
            await self._fd_rebind(req.get("name"))
            return await asyncio.to_thread(self.resolve_relay_target, req.get("name"))
        if op == "sync-mirrors" and req.get("repull") is True:
            return await self._repull_mirrors()
        if op == "sync-mirrors":
            async with self.mirror_lock:
                return await self._sync_mirrors(req)
        if op == "shutdown":
            # Reply first; the stop runs after the connection handler has flushed it.
            asyncio.get_running_loop().call_soon(self.stop_requested.set)
            return {"ok": True, "pid": os.getpid(), "stopping": True}
        return {"ok": False, "error": "unknown op"}

    def pick_peer(self, address) -> "str | None":
        """Project safe legacy aliases and the native target onto one peer, never retarget."""
        if not isinstance(address, str):
            return None
        if address in self.refused_codex_addresses:
            raise ValueError('Codex target is not an independently sendable root')
        address = self._local_face_name(address) or address
        if address in self.refused_codex_addresses:
            raise ValueError('Codex target is not an independently sendable root')
        matches = [name for name, peer in self.peers.items()
                   if (name in self.discovered or _is_em_row(peer, legacy=False))
                   and (address == name or address == peer.get('target') or address in peer.get('aliases', [])
                        or (peer.get('vendor') == 'codex' and address == 'codex-' + peer.get('target', '')))]
        owners = {(self.peers[name]['vendor'], self.peers[name]['target']) for name in matches}
        if len(owners) > 1:
            raise ValueError(f'peer alias conflict for {address!r}')
        if address in matches:
            return address
        return next((name for name in matches if name not in self.superseded), matches[0] if matches else None)

    def peer_readiness(self) -> dict:
        """peer name -> True when a send can reach it now; an agy peer is ready only while its leg endpoint exists.

        The ListAgents liveness gates apply on every platform: an agy peer `agy_peer_rows_orphaned`
        reports, or a Codex peer whose `codex_holder_live` is False, is never ready. An unrecorded
        Codex holder (None) is unknown, not dead, and keeps its row.
        """
        ready = {}
        codex = {n: p for n, p in self.peers.items() if p.get("vendor") == "codex" and n not in self.dead_holders
                 and (n in self.discovered or _is_em_row(p, legacy=False))}
        metadata = codex_thread_metadata(self.codex_home, [p["target"] for p in codex.values()]) if codex else {}
        roots = {n: p for n, p in codex.items() if codex_is_sendable_root(metadata.get(p["target"], {}))}
        holders = _liveness().codex_holders_live(roots)
        orphaned = self._orphaned_agy_targets() if any(p.get('vendor') == 'agy' for p in self.peers.values()) else set()
        for name, p in self.peers.items():
            if name in self.dead_holders or (name not in self.discovered and not _is_em_row(p, legacy=False)):
                continue
            ok = p.get('vendor') != 'codex' or (name in holders and holders[name] is not False)
            if p.get("vendor") == "agy" and os.name != "nt":
                m = _sibling("unimatrix-peer-agy.py", "unimatrix_peer_agy_ready")
                ok = os.path.exists(m.leg_endpoint(p["target"]))
            if p.get("vendor") == "agy" and p.get("target") in orphaned:
                ok = False
            if p.get("vendor") == "mistral":
                ok = self._vibe_root_ready(p.get("target"))
            ready[name] = ok
        return ready

    @staticmethod
    def _vibe_root_ready(sid) -> bool:
        """A Vibe root is ready when its active lock is live and its spool can be appended to (no spawn)."""
        vibe = _core_module("adapters.vibe")
        if not vibe.root_live(sid):
            return False
        try:
            path = vibe.spool_path(sid)
        except (OSError, ValueError):
            return False
        probe = path if path.exists() else next((a for a in path.parents if a.exists()), None)
        return probe is not None and os.access(probe, os.W_OK)

    @staticmethod
    def _orphaned_agy_targets() -> set:
        """Targets of the agy peers.json rows ListAgents drops as orphaned; empty when the probe cannot read."""
        try:
            return {target for _, target in _liveness().agy_peer_rows_orphaned()}
        except OSError:
            return set()

    def _list_roster(self, sender, daemon_ready=()):
        snapshot = self._host_session_snapshot()
        details = self.session_details(snapshot[1])
        ready = self.peer_readiness()
        ready.update(dict.fromkeys(daemon_ready, True))
        reachable, agents = self.roster_rows(sender, ready, snapshot=snapshot, daemon_ready=daemon_ready)
        return details, ready, reachable, agents

    def roster_rows(self, sender="cli", ready=None, *, snapshot=None, daemon_ready=(),
                    include_session_ids=False, local_only=False) -> tuple:
        """(reachable names, one {name, box, vendor} row per reachable name).

        A name backed only by relay-pushed mirror rows carries `mirror_only: True` unless one such row
        holds a fresh far-liveness stamp (`unimatrixFarLiveAt`, within FAR_LIVE_TTL_S): the stamp
        evidences a live far session, never delivery, and a listing never calls a mirror-only name ready.

        Reachable: a peer that is ready, or a host-session roster session whose registered endpoint
        exists; never `sender` itself. This is the set a send from `sender` can resolve now.
        The local footer projection can also request the selected host-session entry's session IDs.
        `local_only` drops mirror entries (far-socket or remote-stamped) from the result.
        """
        ready = self.peer_readiness() if ready is None else ready
        entries, backed = {}, set()
        roster = _roster()
        loaded, eligible = self._host_session_snapshot() if snapshot is None else snapshot
        for entry in eligible:
            name = entry["name"]
            if local_only and (entry.get(roster.FAR_SOCKET_FIELD) or entry.get("unimatrixRemote")):
                continue
            # resolve_send_target refuses a mirror the listing predicate hides; listing it would print a name --to cannot reach.
            if (entry.get(roster.FAR_SOCKET_FIELD) or entry.get("unimatrixRemote")) and not roster.listed_row(entry, loaded):
                continue
            if self._misrouted_mirror(entry):
                continue
            verdict = roster.far_session_verdict(entry) if _push_only_mirror(entry) else None
            if verdict is False:
                continue
            if not _push_only_mirror(entry) or verdict or _contract().far_liveness_fresh(entry):
                backed.add(name)
            if name in entries and (entry.get("startedAt") or 0) < (entries[name].get("startedAt") or 0):
                continue
            entries[name] = entry
        names = {name for name, ok in ready.items() if ok} | set(self.pending_legs)
        for name, entry in entries.items():
            endpoint = entry.get("messagingSocketPath")
            if endpoint and _transport().endpoint_exists(endpoint):
                names.add(name)
        names.discard(sender)
        contract = _contract()
        box = contract.local_box()
        rows = [{"name": n, "box": box, "vendor": self.peers[n]["vendor"], "this_box": True,
                 **({"target": self.peers[n]["target"]} if self.peers[n]["vendor"] == "mistral" and self.peers[n].get("target") else {}),
                 **({"stale": True} if n not in daemon_ready and self.peer_stale(n) else {})} if n in self.peers
                else {"name": n, "box": box, "vendor": "agy", "this_box": True, "leg_mode": "pending"}
                if n in self.pending_legs
                else {**contract.agent_row(entries[n], box),
                      **({"title": entries[n]["unimatrixTitle"]} if entries[n].get("unimatrixTitle") else {}),
                      **({"session_ids": _session_ids({"sessionId": entries[n].get("session_id"), **entries[n]})}
                         if include_session_ids and not any(entries[n].get(k) for k in _MIRROR_MARKERS) else {}),
                      **({"mirror_only": True} if n not in backed else {})} for n in sorted(names)]
        for n, marker in sorted(self.stale_mirror_markers().items()):
            if n != sender and n not in names:
                names.add(n)
                rows.append({"name": n, "box": marker["box"], "vendor": "claude", "stale": True,
                             "this_box": marker["box"] == box})
        return sorted(names), rows

    def _misrouted_mirror(self, entry) -> bool:
        """True when `entry` is the registry row of a shared mirror route whose send drew a target mismatch."""
        route = self.mirror_routes.get((entry.get("unimatrixRemote"), entry.get(_roster().FAR_SOCKET_FIELD)))
        return (route is not None and entry.get("unimatrixSharedMirror") is True
                and route.misrouted.is_set() and route.endpoint == entry.get("messagingSocketPath"))

    mirror_stale_dir = os.environ.get("UNIMATRIX_LOOPBACK_SOCKS") or "/tmp/cc-socks"  # where the relay's `mirror-stale` mode writes its markers

    def stale_mirror_markers(self):
        """name -> marker for each unexpired mark a sending box left for its down mirror."""
        out = {}
        try:
            files = os.listdir(self.mirror_stale_dir)
        except OSError:
            return out
        for filename in files:
            if not filename.endswith(".stale.json"):
                continue
            try:
                with open(os.path.join(self.mirror_stale_dir, filename), encoding="utf-8") as fh:
                    m = json.load(fh)
            except (OSError, ValueError):
                continue
            if (isinstance(m, dict) and isinstance(m.get("name"), str) and isinstance(m.get("box"), str)
                    and isinstance(m.get("until"), int) and m["until"] > time.time()):
                out[m["name"]] = m
        return out

    def codex_pending(self, peer) -> dict:
        """What the Codex peer's outbox holds: messages queued or held and not yet echoed, the oldest's age, failures. A stale peer with a dormant hold adds `dormant` and `hold_expires_at`.

        invariant: a message already handed to the peer (an echoed inflight item, a held message whose `flushed` is set) is never counted."""
        box = self.outbox.get(peer) or {}
        inflight = box.get("inflight")
        held = [m for m in box.get("held", []) if not ("flushed" in m and m["flushed"].is_set())]
        parked = [m for it in (*box.get("superseded", ()), *box.get("aged", ())) if not it["echoed"] for m in it["msgs"]]
        msgs = parked + (inflight["msgs"] if inflight and not inflight["echoed"] else []) + held
        oldest = min((m["received"] for m in msgs), default=None)
        out = {"pending": len(msgs), "oldest_age_s": round(time.time() - oldest, 1) if oldest else 0.0,
               "failed": list(box.get("failed", []))}
        if box.get("outcomes"):
            evidence = box.get("evidence", {})
            out["outcomes"] = {i: DELIVERED_LATE_OUTCOME if v in (LATE_OUTCOME, AGED_OUTCOME) and evidence.get(i) in DELIVERY_EVIDENCE
                               else v for i, v in box["outcomes"].items()}
            if evidence:
                out["evidence"] = {i: t for i, t in evidence.items() if i in out["outcomes"]}
            out["senders"] = {i: s for i, s in box.get("senders", {}).items() if i in out["outcomes"]}
        if box.get("late_latency_s"):
            out["late_latency_s"] = dict(box["late_latency_s"])
        if box.get("late_received"):
            now = time.time()
            out["late_age_s"] = {i: round(now - t, 1) for i, t in box["late_received"].items()}
        fresh = time.time() - box.get("aged_while_sending_at", 0.0) <= INFLIGHT_AGE_BOUND_S
        if box.get("aged_while_sending") and fresh and box.get("last_send_at"):
            out["aged_while_sending"] = {"ids": list(box["aged_while_sending"]),
                                         "last_send_age_s": round(time.time() - box["last_send_at"], 1)}
        gone_since = self.holder_gone_since.get(peer) if peer in self.dead_holders else None
        expiries = [m["expires_at"] for m in held if "expires_at" in m]
        if expiries and self.peer_stale(peer):
            out["dormant"], out["hold_expires_at"] = True, max(expiries)
        bounds = [m["deliver_by"] for m in held if "deliver_by" in m]
        if gone_since is not None and msgs:
            out["holder_gone_since"] = gone_since
            out["deliver_when"] = f"receiver gone since {time.strftime('%H:%M:%S', time.localtime(gone_since))}; will deliver on return"
            if bounds:
                out["deliver_by"] = max(bounds)
        elif bounds:
            by = max(bounds)
            out["deliver_by"] = by
            out["deliver_when"] = (f"at the start of {peer}'s next turn, by "
                                   f"{time.strftime('%H:%M:%S', time.localtime(by))}")
        else:
            skipped = [m["steer_skipped"] for m in held if m.get("steer_skipped") in UNSTEERABLE_REASONS]
            if skipped:
                out["steer_skipped"] = skipped[0]
                out["deliver_when"] = f"at the start of {peer}'s next turn"
        return out

    async def _steer_msg(self, peer, p, msg) -> bool:
        """Append `msg` to the peer's running Codex turn; True when it landed (STEERED logged), never raises.

        Skipped when no steer adapter is wired (logs STEER-SKIPPED and records it on `msg["steer_skipped"]`);
        a thread the app-server does not run refuses it (None)."""
        steer = self.adapters.get("codex_steer")
        skip = "no-adapter" if steer is None else None
        if skip:
            msg["steer_skipped"] = skip
            self.log("STEER-SKIPPED", peer, msg["id"], skip)
            return False
        outcome = {}
        try:
            turn_id = await steer({**p, "steer_outcome": outcome}, self._coalesce([msg]))
        except Exception as e:
            self.log("STEER-FAILED", peer, msg["id"], type(e).__name__, e)
            return False
        if not turn_id:
            if await self._wake_idle(peer, p, msg):
                return True
            msg["steer_skipped"] = "no-turn-id"
            self.log("STEER-SKIPPED", peer, msg["id"], "no-turn-id", *([outcome["reason"]] if outcome.get("reason") else []))
            return False
        self.log("STEERED", peer, msg["id"], f"turn={turn_id}", f"latency_s={time.time() - msg['received']:.1f}")
        return True

    async def _wake_idle(self, peer, p, msg) -> bool:
        """After a steer found no running turn, start one on the idle thread; True when it started (IDLE-WOKEN logged).

        False keeps the caller's hold: no wake adapter, a turn now running, no endpoint, or a failed `turn/start`
        (IDLE-WAKE-FAILED). Never raises."""
        wake = self.adapters.get("codex_wake")
        if wake is None:
            return False

        def track(task) -> None:
            self.tasks.add(task)
            task.add_done_callback(self.tasks.discard)

        try:
            woken = await wake(p, self._coalesce([msg]), track=track,
                               on_reply=self._log_final_answer_dropped(peer, msg.get("sender")))
        except Exception as e:
            self.log("IDLE-WAKE-FAILED", peer, msg["id"], type(e).__name__, e)
            return False
        if not woken:
            return False
        self.log("IDLE-WOKEN", peer, msg["id"], f"latency_s={time.time() - msg['received']:.1f}")
        return True

    def _schedule_bound_check(self, peer, msg) -> None:
        task = asyncio.get_running_loop().create_task(self._bound_check(peer, msg))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def _bound_check(self, peer, msg) -> None:
        """At `msg`'s deliver_by, if it is still held, retry steer once; on refusal log HOLD-OVERDUE and keep it held.

        deliver_by is advisory once the inflight item has echoed: the held message then waits for the next
        _on_echo flush instead of a further bound check. A message still held past deliver_by is reported to
        its sender once (`_report_overdue`).

        invariant: the message leaves box["held"] before the steer await and returns only on a refusal, so a
        concurrent _on_echo -> _flush_held can never coalesce a message that was also steered."""
        while True:
            remaining = msg["deliver_by"] - time.time()
            try:
                await asyncio.wait_for(msg["flushed"].wait(), max(0.0, min(remaining, HOOK_CLAIM_POLL_S)))
                return
            except asyncio.TimeoutError:
                pass
            box = self.outbox.get(peer)
            if box is None or msg not in box["held"]:
                return
            self._take_hooked(peer, box)
            if msg not in box["held"]:
                return
            if remaining <= HOOK_CLAIM_POLL_S:
                break
        tui = bool((box.get("p") or {}).get("tui"))
        while True:
            if "expires_at" in msg and self.peer_stale(peer):
                msg.pop("deliver_by", None)  # the holder is gone again: the sweep owns the message and re-arms it on return
                return
            self._release_stale_claim(msg["id"])
            if self._held_spool_path(msg["id"]).with_suffix(".claimed").exists():
                pass  # a hook holds the claim: never flushed or steered, and looked at again when it settles or releases
            elif self._peer_idle(box):
                self._flush_held(peer, at_boundary=True)
                if msg not in box["held"]:
                    return
            else:
                direct = box["inflight"] is None and (tui or self._hook_capable(peer))
                running = await self._turn_running(peer, box) if direct else None
                box = self.outbox.get(peer)
                if box is None or msg not in box["held"]:
                    return
                if direct and running is not True:
                    self._flush_held(peer)
                    if msg not in box["held"]:
                        return
                elif time.time() - msg["received"] >= INFLIGHT_AGE_BOUND_S:
                    await self._notify_unread(peer)
                    if running is not True:
                        break
                elif running is not True and not tui:
                    break
                self._report_overdue(peer, msg)
            try:
                await asyncio.wait_for(msg["flushed"].wait(), HOOK_POLL_S)
                return
            except asyncio.TimeoutError:
                pass
            box = self.outbox.get(peer)
            if box is None or msg not in box["held"]:
                return
            self._take_hooked(peer, box)
            if msg not in box["held"]:
                return
        row = self._held_spool_path(msg["id"])
        if row.exists() and not self._spool_move(msg["id"], ".json", ".handed"):
            return self._schedule_bound_check(peer, msg)  # a hook claimed it between the check and the rename
        box["held"].remove(msg)
        steered = False
        try:
            steered = await self._steer_msg(peer, box["p"], msg)
        finally:
            if not steered:
                self._spool_move(msg["id"], ".handed", ".json")
                box["held"].append(msg)
                box["held"].sort(key=lambda m: m["received"])
        if steered:
            self._mark_landed(box, [msg["id"]])
            self._note_evidence(box, [msg], "INJECTED")
            self._journal_codex(peer, [msg["id"]], "injected")
            return
        age = time.time() - msg["received"]
        self.log("HOLD-OVERDUE", peer, msg["id"], f"age_s={age:.1f}", f"bound_s={HOLD_BOUND_S}",
                 f"pending={self.codex_pending(peer)['pending']}")
        self._report_overdue(peer, msg)
        stuck = box["inflight"]
        if stuck is not None and not stuck["echoed"]:
            if time.time() - stuck["received"] < INFLIGHT_AGE_BOUND_S:
                return  # the stuck item's age watch ages it out and flushes what is held
            self._age_out(peer, box, stuck)
            returned = await self._reclaim_items(peer, [stuck])
            await self._notify_unread(peer)
            if returned and await self._turn_running(peer, box) is True:
                return
        self._flush_held(peer)

    def _report_overdue(self, peer, msg) -> None:
        """Record still-held `msg` as HOLD_OVERDUE_OUTCOME for its sender's next send reply, once; it stays held.

        invariant: `_resend` refuses the id while it is live, so the report never duplicates the held text."""
        if msg.get("overdue_reported"):
            return
        msg["overdue_reported"] = True
        self._record_undelivered(peer, [msg], HOLD_OVERDUE_OUTCOME)

    async def _turn_running(self, peer, box) -> "bool | None":
        """True while the peer's thread runs a turn, False when it does not, None when no `codex_running` adapter is wired or it cannot tell; never raises."""
        running = self.adapters.get("codex_running")
        row = (box or {}).get("p") or self.peers.get(peer)
        if running is None or row is None:
            return None
        try:
            return await asyncio.wait_for(running(row), TURN_RUNNING_WAIT_S)
        except Exception as e:  # noqa: BLE001 - an unreadable turn state keeps today's path
            self.log("TURN-RUNNING-UNKNOWN", peer, type(e).__name__, e)
            return None

    @staticmethod
    def _unread_items(box) -> list:
        """The box's native-queue items that may still be unread: inflight, superseded and aged, unechoed and not already withdrawn."""
        out = []
        for item in (box.get("inflight"), *box.get("superseded", ()), *box.get("aged", ())):
            if item and not item["echoed"] and not item.get("withdrawn") and item not in out:
                out.append(item)
        return out

    def _stamp_client_id(self, item, client_id) -> None:
        """Record the native queue entry carrying `item` on the item, each of its messages and each spool row."""
        item["client_message_id"] = client_id
        for m in item["msgs"]:
            m["client_message_id"] = client_id
            self._stamp_row(m["id"], client_message_id=client_id)

    async def _reclaim_native(self, peer, item, timeout=WITHDRAW_POLL_TIMEOUT_S) -> list:
        """`_reclaim_items` for one item."""
        return await self._reclaim_items(peer, [item], timeout)

    async def _reclaim_items(self, peer, items, timeout=WITHDRAW_POLL_TIMEOUT_S) -> list:
        """Withdraw the native copy of every unechoed `items` entry with one adapter call; return the messages that went back to box["held"].

        `withdrawn`, or a second `absent` at least ABSENT_CONFIRM_S after the first, returns the item's messages to the inbox;
        `delivered` is an echo (`_on_echo`); `unknown` changes nothing: the native copy is still the one offer and the next offer point asks again.

        invariant: the native copy is withdrawn before its text is offered anywhere else; an item is marked `reclaiming` while the
        call is awaited so two sends cannot both reclaim it, and its echo is checked again after the await."""
        box = self.outbox.get(peer)
        withdraw = self.adapters.get("codex_withdraw")
        if box is None or withdraw is None or peer in self.dead_holders:
            return []
        items = [it for it in items if not it["echoed"] and not it.get("withdrawn") and not it.get("reclaiming")
                 and it.get("client_message_id")]
        if not items:
            return []
        for it in items:
            it["reclaiming"] = True
        results = {}
        try:
            since = min(m["received"] for it in items for m in it["msgs"])
            results = await withdraw(box.get("p") or self.peers[peer], [it["client_message_id"] for it in items],
                                     since=since, timeout=timeout)
        except Exception as e:  # noqa: BLE001 - an unreadable result is `unknown` for every item
            self.log("WITHDRAW-FAILED", peer, type(e).__name__, e)
        finally:
            for it in items:
                it.pop("reclaiming", None)
        returned, now = [], time.time()
        for it in items:
            if it["echoed"] or it.get("withdrawn"):
                continue
            result = (results or {}).get(it["client_message_id"], "unknown")
            if result == "absent":
                if now - it.setdefault("absent_at", now) < ABSENT_CONFIRM_S:
                    result = "unknown"
            elif result != "unknown":
                it.pop("absent_at", None)
            if result == "delivered":
                self._on_echo(peer, it)
            elif result in ("withdrawn", "absent"):
                returned += self._return_item(peer, box, it, result)
            else:
                self.log("WITHDRAW-UNKNOWN", peer, ",".join(m["id"] for m in it["msgs"]))
        return returned

    def _return_item(self, peer, box, item, result) -> list:
        """Give a withdrawn `item`'s messages back to box["held"]: rows `.flushed` become `.json` again, with a fresh `flushed` event, deliver_by and bound check.

        invariant: the item leaves inflight, superseded and aged and is never re-enqueued, failed or harvested."""
        item["withdrawn"] = True
        age_task = item.pop("age_task", None)
        if age_task is not None:
            age_task.cancel()
        if box["inflight"] is item:
            box["inflight"] = None
        for key in ("superseded", "aged"):
            if item in box.get(key, ()):
                box[key].remove(item)
        now, msgs = time.time(), item["msgs"]
        ids = [m["id"] for m in msgs]
        box["outcomes"] = {i: v for i, v in box.get("outcomes", {}).items() if i not in ids}
        box["held"] = sorted([*box["held"], *msgs], key=lambda m: m["received"])
        for m in msgs:
            m.pop("client_message_id", None)
            m["flushed"] = asyncio.Event()
            m["deliver_by"] = now + min(HOLD_BOUND_S, INFLIGHT_AGE_BOUND_S)
            self._spool_held(peer, m)
            self._held_spool_path(m["id"]).with_suffix(".flushed").unlink(missing_ok=True)
        self.log("RECLAIMED", peer, ",".join(ids), f"result={result}")
        for m in msgs:
            self._schedule_bound_check(peer, m)
        return list(msgs)

    async def _notify_unread(self, peer) -> None:
        """Tell each sender once that a message to `peer` has not been read past INFLIGHT_AGE_BOUND_S, with its text still pending.

        The row's `reported_at` is written after the notice is accepted, so a restart never repeats it, and the resend store's entry is marked reported so the send footer does not say it again. A sender that is absent, unknown, `cli` or `agent-klabauter-engine` is only logged; a refused notice is retried at the next poll. A session that has ended gets none."""
        box = self.outbox.get(peer)
        if box is None or peer in self.dead_holders:
            return
        now = time.time()
        msgs = {m["id"]: m for m in (*box.get("held", ()), *(m for it in self._unread_items(box) for m in it["msgs"]))}
        for m in msgs.values():
            age = now - m["received"]
            if age < INFLIGHT_AGE_BOUND_S or m.get("reported_at") is not None or m.get("reporting"):
                continue
            sender = m.get("sender")
            if not isinstance(sender, str) or sender in ("", "unknown", "cli", "agent-klabauter-engine"):
                self.log("NOT-READ-SKIPPED", peer, m["id"], f"sender={sender or '-'}")
                self._mark_reported(m, now)
                continue
            quote = " ".join(str(m["text"]).split())[:80]
            notice = (f'not read: your message {m["id"]} ("{quote}") to {peer} has waited {_age_text(age)} and the session has not read it. '
                      "The text is still pending and is offered again at its next turn, tool call or send. Do not resend.")
            m["reporting"] = True
            try:
                reply = await self._dispatch({"op": "send", "as": "agent-klabauter-engine", "engine_notice": True,
                                              "to": sender, "text": notice})
            except Exception as exc:  # noqa: BLE001 - a refused notice is retried at the next poll
                reply = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            finally:
                m.pop("reporting", None)
            if isinstance(reply, dict) and reply.get("ok") is True:
                self._mark_reported(m, now)
                self.log("NOT-READ-REPORTED", peer, m["id"], f"to={sender}")
            else:
                self.log("NOT-READ-NOTICE-REFUSED", peer, m["id"], f"to={sender}",
                         (reply or {}).get("error") if isinstance(reply, dict) else reply)

    def _mark_reported(self, msg, at) -> None:
        msg["reported_at"] = at
        self._stamp_row(msg["id"], reported_at=at)
        if msg["id"] in self.undelivered:
            self.undelivered[msg["id"]]["reported"] = True

    def _ensure_inbox_poll(self, peer) -> None:
        """Start the one inbox poll for `peer` while its box holds aged items or restored rows nothing else watches."""
        box = self.outbox.get(peer)
        if box is None or not box.get("aged") or (box.get("poll") is not None and not box["poll"].done()):
            return
        task = box["poll"] = asyncio.get_running_loop().create_task(self._inbox_poll(peer))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def _inbox_poll(self, peer) -> None:
        """Every HOOK_POLL_S: look for an echo of each aged item, ask again to withdraw those still queued, send due notices, and flush what came back once the peer is idle; ends when box["aged"] is empty."""
        while True:
            box = self.outbox.get(peer)
            if box is None or not box.get("aged") or peer in self.dead_holders:
                return
            await asyncio.sleep(HOOK_POLL_S)
            box = self.outbox.get(peer)
            if box is None:
                return
            for item in [it for it in box.get("aged", ()) if not it["echoed"] and not it.get("withdrawn")]:
                if not item.get("client_message_id"):
                    await self._close_by_text(peer, item)
            await self._reclaim_items(peer, [it for it in box.get("aged", ()) if it.get("client_message_id")])
            box["aged"] = [it for it in box.get("aged", ()) if not it["echoed"] and not it.get("withdrawn")]
            await self._notify_unread(peer)
            self._take_hooked(peer, box)
            if box["held"] and not box["inflight"] and not any(self._held_spool_path(m["id"]).with_suffix(".claimed").exists()
                                                                for m in box["held"]):
                if await self._turn_running(peer, box) is not True:
                    self._flush_held(peer)

    async def _close_by_text(self, peer, item) -> None:
        """An item with no client id cannot be withdrawn: close it as echoed when the rollout's user rows since it was received hold each message's text."""
        row = self.peers.get(peer) or {}
        locate = self.adapters.get("codex_user_texts")
        if locate is None:
            return
        try:
            texts = await locate(row, min(m["received"] for m in item["msgs"]))
        except Exception as e:  # noqa: BLE001 - an unreadable rollout keeps the item pending
            self.log("ECHO-SEARCH-FAILED", peer, type(e).__name__, e)
            return
        if all(any(m["text"] in t for t in texts) for m in item["msgs"]):
            self._on_echo(peer, item)

    def _age_out(self, peer, box, item) -> None:
        """Release the flow-control slot of an unechoed inflight `item` older than the bound: its messages are pending-aged (AGED_OUTCOME), never failed, and are not re-enqueued.

        invariant: the spool row owns the text until the session read it. The item joins box["aged"] with its rows kept, and its native copy is withdrawn (`_reclaim_native`) before the text is offered anywhere else; only an echo, a read or a real loss signal is terminal for the ids."""
        ids = [m["id"] for m in item["msgs"]]
        self.log("INFLIGHT-AGED", peer, ",".join(ids), f"age_s={time.time() - item['received']:.1f}",
                 f"bound_s={INFLIGHT_AGE_BOUND_S}", f"outcome={AGED_OUTCOME}")
        box["outcomes"] = {**box.get("outcomes", {}), **{i: AGED_OUTCOME for i in ids}}
        box["outcomes"] = dict(list(box["outcomes"].items())[-BOX_HISTORY_BOUND:])
        self._note_evidence(box, item["msgs"])
        self._journal_codex(peer, ids, "held", {i: {"outcome": AGED_OUTCOME} for i in ids})
        self._record_undelivered(peer, item["msgs"], AGED_OUTCOME)
        if peer in self.dead_holders:
            for i in ids:
                self._drop_held_spool(i)
        elif item not in box.setdefault("aged", []):
            box["aged"].append(item)
        if time.time() - box.get("aged_while_sending_at", 0.0) > INFLIGHT_AGE_BOUND_S:
            box.pop("aged_while_sending", None)
        sent = box.get("last_send_at")
        if sent:
            after = [m["id"] for m in item["msgs"] if sent > m["received"]]
            if after:
                box["aged_while_sending"] = ([*box.get("aged_while_sending", []), *after])[-UNDELIVERED_BOUND:]
                box["aged_while_sending_at"] = time.time()
        if box["inflight"] is item:
            box["inflight"] = None

    async def _age_watch(self, peer, item) -> None:
        """A flushed item that never echoes is aged out at its bound; held messages behind it flush or age in turn.

        invariant: a superseded item that ages out takes every other unechoed superseded item with it, whether or not that sibling has reached its own bound; each leaves box["superseded"] and a late echo of it reconciles to LATE_OUTCOME without re-delivery."""
        await asyncio.sleep(max(0.0, item["received"] + INFLIGHT_AGE_BOUND_S - time.time()))
        box = self.outbox.get(peer)
        if box is None or item["echoed"]:
            return
        if item in box.get("superseded", ()):
            box["superseded"].remove(item)
            self._age_out(peer, box, item)
            aged = [item]
            for sibling in [s for s in box["superseded"] if not s["echoed"]]:
                box["superseded"].remove(sibling)
                self._age_out(peer, box, sibling)
                aged.append(sibling)
            await self._reclaim_items(peer, aged)
            await self._notify_unread(peer)
            return
        if box["inflight"] is not item:
            # trap: an item the adapter returned for without an echo leaves inflight at once, so a held message with a
            # deliver_by that was flushed on the no-turn-id path would otherwise never age or notify its sender.
            # A message handed on the peer's own send is delivered, so it never ages (`_handed`, HANDED-ON-SEND evidence).
            handed = {*self._handed, *(i for i, t in box.get("evidence", {}).items() if t == "HANDED-ON-SEND")}
            if (item.get("returned_unechoed") and any("deliver_by" in m for m in item["msgs"])
                    and not item.get("withdrawn") and not any(m["id"] in handed for m in item["msgs"])):
                self._age_out(peer, box, item)
                await self._reclaim_items(peer, [item])
                await self._notify_unread(peer)
            return
        self._age_out(peer, box, item)
        returned = await self._reclaim_items(peer, [item])
        await self._notify_unread(peer)
        if not returned or await self._turn_running(peer, box) is not True:
            self._flush_held(peer)
        self._ensure_inbox_poll(peer)

    def _coalesce(self, msgs) -> str:
        """One queue item from held messages, oldest first, each headed with its sender and UTC send time.

        invariant: a held item drains at the peer's next turn, which can be hours after the send, and the router cannot
        retract it once enqueued; the send time and QUEUED_LATE_NOTE are what let the recipient see a late instruction is stale."""
        n = len(msgs)
        parts = [f"[{n} message{'s' if n != 1 else ''} arrived while you were mid-turn; oldest first; {QUEUED_LATE_NOTE}]"]
        for i, m in enumerate(msgs, 1):
            parts.append(f"--- {i}/{n} from {m['sender']} sent {sent_stamp(m['received'])} ---\n{m['text']}")
        return "\n\n".join(parts)

    def _journal_codex(self, peer, msg_ids, event, detail=None) -> "concurrent.futures.Future":
        """Queue one `codex-outcomes.jsonl` row per id for `event` (enqueued, held, injected, harvested, failed) on the Router's single journal worker and return its future.

        `detail`, when given, maps an id to extra row fields (`outcome`, `late_latency_s`); an id absent from it gets a plain row. Outcome transitions reuse the legacy event names so older readers rank them unchanged: aged-undelivered rides `held`, queued-late rides `injected`.

        invariant: every journal write goes through the one worker, so one id's rows land in call order and the event loop never waits on the journal lock; a journal failure never fails the delivery."""
        pool = getattr(self, "_journal_pool", None)
        if pool is None:
            pool = self._journal_pool = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="codex-journal")
            self._journal_pending = set()
        future = pool.submit(self._journal_codex_write, peer, msg_ids, event, detail)
        self._journal_pending.add(future)
        future.add_done_callback(self._journal_pending.discard)
        return future

    async def _journal_codex_wait(self, peer, msg_ids, event, detail=None) -> None:
        """`_journal_codex`, then await the row (and every earlier pending row) so a reader sees it."""
        await asyncio.wrap_future(self._journal_codex(peer, msg_ids, event, detail))

    async def _journal_flush(self) -> None:
        """Await every pending journal row; never raises."""
        pending = list(getattr(self, "_journal_pending", ()))
        if pending:
            await asyncio.gather(*(asyncio.wrap_future(f) for f in pending), return_exceptions=True)

    def _journal_after_ack(self, peer, msg_id, receipt) -> None:
        """Append the outcome of a native-discovery turn that ran after the router acked `msg_id` to `after-ack-outcomes.jsonl`; no row without a msg_id; never raises."""
        if not isinstance(msg_id, str) or not msg_id.strip():
            return
        try:
            row = self.peers.get(peer) or {}
            ok = receipt.get("ok") is True
            entry = {"at": time.time(), "peer": peer, "vendor": row.get("vendor"), "target": row.get("target"),
                     "msg_id": msg_id, "event": "turn-ok" if ok else "turn-failed"}
            if not ok:
                entry["error"] = str(receipt.get("error"))
            _core_module("journal").append(_core_module("message_status").after_ack_outcomes_path(), entry)
        except Exception as e:
            self.log("OUTCOME-JOURNAL-FAILED", peer, "after-ack", type(e).__name__, e)

    def _journal_codex_write(self, peer, msg_ids, event, detail=None) -> None:
        try:
            path = _core_module("message_status").codex_outcomes_path()
            journal = _core_module("journal")
            for msg_id in msg_ids:
                journal.append(path, {"at": time.time(), "peer": peer, "msg_id": msg_id, "event": event, **((detail or {}).get(msg_id) or {})})
                if event in ("injected", "harvested", "failed"):
                    self._drop_held_spool(msg_id)
        except Exception as e:
            self.log("OUTCOME-JOURNAL-FAILED", peer, event, type(e).__name__, e)

    @staticmethod
    def _client_witness(item, ids, detail=None) -> "dict | None":
        """`detail` for `_journal_codex` with the item's app-server `client_message_id` added to every id's row; `detail` unchanged when the enqueue left no client id (the legacy CLI path).

        invariant: a coalesced item shares one client id across its ids, and each echo resolves to that one item."""
        client_id = item.get("client_message_id")
        if not client_id:
            return detail
        return {i: {**((detail or {}).get(i) or {}), "client_message_id": client_id} for i in ids}

    def _on_echo(self, peer, item) -> None:
        """The adapter saw `item` start as a Codex turn: log each message, then flush what was held."""
        box = self.outbox.get(peer)
        if box is None or item["echoed"] or item.get("withdrawn"):
            return
        item["echoed"] = True
        if item in box.get("aged", ()):
            box["aged"].remove(item)
        age_task = item.pop("age_task", None)
        if age_task is not None:
            age_task.cancel()
        now = time.time()
        ids = [m["id"] for m in item["msgs"]]
        aged = self._reconcile_late(peer, box, item, now)
        self._mark_landed(box, ids)
        self._note_evidence(box, item["msgs"], "INJECTED")
        if aged:
            item["late"] = aged
        written = self._journal_codex(peer, ids, "injected", self._client_witness(item, ids, aged or None))
        signal = item.get("signal")
        if signal is not None:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                signal.set()
            else:
                written.add_done_callback(lambda _f: loop.call_soon_threadsafe(signal.set))
        for m in item["msgs"]:
            self.log("INJECTED", peer, m["id"], time.strftime("echo=%H:%M:%S", time.localtime(now)),
                     f"latency_s={now - m['received']:.1f}")
        if box["inflight"] is item:
            box["inflight"] = None
        if item in box.get("superseded", ()):
            box["superseded"].remove(item)
        self._flush_held(peer)

    def _reconcile_late(self, peer, box, item, now) -> dict:
        """An echo for ids `_age_out` left pending-aged: their outcome becomes LATE_OUTCOME and any earlier failed mark clears; returns `{id: row detail}` for the ids to fold into the one injected row, `{}` when none were aged.

        Records each id's inbound-to-echo latency under box["late_latency_s"]; the recipient's application response is a separate signal."""
        late = [m for m in item["msgs"] if box.get("outcomes", {}).get(m["id"]) == AGED_OUTCOME]
        if not late:
            return {}
        ids = [m["id"] for m in late]
        box["outcomes"] = {**box["outcomes"], **{i: LATE_OUTCOME for i in ids}}
        box["failed"] = [i for i in box["failed"] if i not in ids]
        lat = {**box.get("late_latency_s", {}), **{m["id"]: round(now - m["received"], 1) for m in late}}
        box["late_latency_s"] = dict(list(lat.items())[-BOX_HISTORY_BOUND:])
        recv = {**box.get("late_received", {}), **{m["id"]: m["received"] for m in late}}
        box["late_received"] = dict(list(recv.items())[-BOX_HISTORY_BOUND:])
        self.log("LATE-ECHO", peer, ",".join(ids), f"outcome={LATE_OUTCOME}",
                 f"latency_s={max(now - m['received'] for m in late):.1f}")
        return {i: {"outcome": LATE_OUTCOME, "late_latency_s": lat[i]} for i in ids}

    def _hook_capable(self, peer) -> bool:
        """True once `peer`'s Codex hook has claimed a held message: this run, or a `delivered-hook` row in the outcomes journal tail (read once)."""
        seen = getattr(self, "_hook_peers", None)
        if seen is None:
            seen = self._hook_peers = set()
            try:
                for line in self._tail_lines(_core_module("message_status").codex_outcomes_path(), 1 << 20):
                    if '"delivered-hook"' not in line:
                        continue
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(row, dict) and isinstance(row.get("peer"), str):
                        seen.add(row["peer"])
            except OSError:
                pass
        return peer in seen

    def _take_hooked(self, peer, box) -> bool:
        """Drop from box["held"] every message the peer's Codex hook claimed (spool row renamed `.hooked`) and journal `delivered-hook` for it; True when any was.

        invariant: a hooked message reached the model, so it never gets a later queue/add."""
        hooked = [m for m in box["held"] if self._held_spool_path(m["id"]).with_suffix(".hooked").exists()]
        if not hooked:
            return False
        box["held"] = [m for m in box["held"] if m not in hooked]
        self._mark_landed(box, [m["id"] for m in hooked])
        self._hook_capable(peer)
        self._hook_peers.add(peer)
        ids = [m["id"] for m in hooked]
        for m in hooked:
            if "flushed" in m:
                m["flushed"].set()
            self._held_spool_path(m["id"]).with_suffix(".hooked").unlink(missing_ok=True)
            self.log("INJECTED", peer, m["id"], "via=hook-drain", f"latency_s={time.time() - m['received']:.1f}")
        box["outcomes"] = {**box.get("outcomes", {}), **{i: "delivered-hook" for i in ids}}
        self._note_evidence(box, hooked, "INJECTED")
        self._journal_codex(peer, ids, "delivered-hook")
        return True

    @staticmethod
    def _tail_lines(path, limit=HELD_BACKLOG_TAIL_BYTES) -> list:
        """The lines of the last `limit` bytes of `path` (the first, possibly partial, line dropped when the file is longer); raises OSError when unreadable."""
        with open(path, "rb") as f:
            size = f.seek(0, os.SEEK_END)
            start = max(0, size - limit)
            f.seek(start)
            lines = f.read().decode("utf-8", "replace").splitlines()
        return lines[1:] if start else lines

    def _held_spool_path(self, msg_id) -> Path:
        return Path(self.state_dir) / HELD_SPOOL_DIR / f"{msg_id}.json"

    def _release_stale_claim(self, msg_id: str) -> None:
        """Turn `msg_id`'s `.claimed` row back into `.json` once its claim is older than HELD_CLAIM_STALE_S (a hook killed before settling); never raises."""
        path = self._held_spool_path(msg_id)
        claimed = path.with_suffix(".claimed")
        try:
            if claimed.exists() and time.time() - claimed.stat().st_mtime > HELD_CLAIM_STALE_S:
                os.replace(claimed, path)
        except OSError:
            pass

    def _drop_held_spool(self, msg_id: str) -> None:
        """Unlink `msg_id`'s held-spool row, whether still pending (`.json`), kept past the flush (`.flushed`) or taken by a send (`.handed`); a hook's `.claimed` and `.hooked` rows are the hook's."""
        path = self._held_spool_path(msg_id)
        for suffix in (".json", ".flushed", ".handed"):
            path.with_suffix(suffix).unlink(missing_ok=True)

    def _spool_move(self, msg_id, src: str, dst: str) -> bool:
        """Rename `msg_id`'s spool row from suffix `src` to `dst`; False when `src` is gone, which is how a competing claimer wins."""
        path = self._held_spool_path(msg_id)
        try:
            os.replace(path.with_suffix(src), path.with_suffix(dst))
        except OSError:
            return False
        return True

    def _live_ids(self) -> set:
        """Every message id a live box still tracks: held, inflight, superseded, aged and parked orphans."""
        live = set()
        for box in self.outbox.values():
            live.update(m["id"] for m in box.get("held", ()))
            live.update(o["id"] for o in box.get("orphans", ()))
            live.update(m["id"] for it in (box.get("inflight"), *box.get("superseded", ()), *box.get("aged", ())) if it for m in it["msgs"])
        return live

    def _peer_ended(self, peer) -> bool:
        """True when `peer`'s session has really ended: its holder is gone or the router no longer knows the peer."""
        return peer in self.dead_holders or peer not in self.peers

    def _row_peer_ended(self, path) -> bool:
        try:
            row = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return True
        return not isinstance(row, dict) or self._peer_ended(row.get("peer"))

    def _stamp_row(self, msg_id, **fields) -> None:
        """Merge `fields` into `msg_id`'s existing spool row in place, whatever its suffix; a missing row is left missing; never raises."""
        for suffix in (".json", ".flushed", ".handed", ".claimed"):
            path = self._held_spool_path(msg_id).with_suffix(suffix)
            try:
                row = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(row, dict):
                    _roster().write_json_atomic(path, {**row, **fields})
                return
            except (OSError, ValueError):
                continue

    def _spool_held(self, peer, msg, suffix=".json") -> None:
        """Write `msg`'s {id, sender, received, text} (and client_message_id, reported_at, expires_at when set) under the held spool as `<id><suffix>` so a router restart can still offer it; bounded to UNDELIVERED_BOUND*8 entries, the oldest dropped, never a row whose id a box tracks and never an unread row of a session that has not ended; never raises."""
        try:
            path = self._held_spool_path(msg["id"]).with_suffix(suffix)
            path.parent.mkdir(parents=True, exist_ok=True)
            row = {"peer": peer, "thread_id": (self.peers.get(peer) or {}).get("target"), "ctl": self.ctl,
                   **{k: msg[k] for k in ("id", "sender", "received", "text")},
                   **{k: msg[k] for k in ("client_message_id", "reported_at", "expires_at") if msg.get(k) is not None}}
            _roster().write_json_atomic(path, row)
            live = self._live_ids() | {msg["id"]}
            files = sorted(path.parent.glob("*.json"), key=lambda p: p.stat().st_mtime)
            excess = len(files) - UNDELIVERED_BOUND * 8
            for stale in [p for p in files if p.stem not in live and self._row_peer_ended(p)][:max(0, excess)]:
                stale.unlink(missing_ok=True)
        except (OSError, ValueError) as e:
            self.log("HELD-SPOOL-FAILED", peer, msg.get("id"), type(e).__name__, e)

    def _reap_stale_spool_rows(self, orphan_ids) -> None:
        """Unlink every `.hooked` row older than INFLIGHT_AGE_BOUND_S that no live box tracks, and every such `.flushed` or `.handed` row whose session has ended; never raises.

        invariant: an unread row of a session that has not ended is never reaped; a `.hooked` row belongs to a router that died, so no live router will ever journal or unlink it."""
        live = set(orphan_ids) | self._live_ids()
        cutoff = time.time() - INFLIGHT_AGE_BOUND_S
        spool = self._held_spool_path("x").parent
        try:
            for row in spool.glob("*.claimed"):
                self._release_stale_claim(row.stem)
            for suffix in (".hooked", ".flushed", ".handed"):
                for row in spool.glob(f"*{suffix}"):
                    try:
                        if row.stem not in live and row.stat().st_mtime < cutoff and (suffix == ".hooked" or self._row_peer_ended(row)):
                            row.unlink(missing_ok=True)
                    except OSError:
                        continue
        except OSError as e:
            self.log("HELD-SPOOL-REAP-FAILED", type(e).__name__, e)

    def _reconcile_held_backlog(self) -> None:
        """Find every id a prior router left `held` with no later row (an orphan) and park it under its peer's box["orphans"] until that peer's next turn boundary; an orphan whose spool row was claimed by the hook (`.hooked`) is journalled `delivered-hook` instead, and stale `.hooked`/`.flushed` rows are reaped.

        invariant: read-only on the journal and writes no row; an id whose latest row is `held` (aged or not) or `enqueued` is an orphan exactly when a spool row for it survives, since that row owns the text until the session read it. A `.json` row is offered again, a `.flushed` row goes through the native withdrawal first (`_drain_orphans`), a `.handed` row returns to `.json`, and a `.claimed` row older than HELD_CLAIM_STALE_S is released. Idempotent: an id already parked is not parked twice."""
        started = time.perf_counter()
        status = _core_module("message_status")
        try:
            lines = self._tail_lines(status.codex_outcomes_path())
        except OSError:
            return
        latest, senders = {}, {}
        for line in lines:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and isinstance(row.get("msg_id"), str) and isinstance(row.get("peer"), str):
                latest[row["msg_id"]] = row
                if isinstance(row.get("sender"), str):
                    senders[row["msg_id"]] = row["sender"]
        def has_row(mid) -> bool:
            path = self._held_spool_path(mid)
            return any(path.with_suffix(s).exists() for s in (".json", ".flushed", ".handed", ".claimed"))

        found = {mid: row for mid, row in latest.items()
                 if (row.get("event") == "held" and (not str(row.get("outcome") or "").startswith(status.AGED_PREFIX) or has_row(mid)))
                 or (row.get("event") == "enqueued" and has_row(mid))}
        parked = {o["id"] for box in self.outbox.values() for o in box.get("orphans", ())}
        found = {mid: row for mid, row in found.items() if mid not in parked}
        hooked = {mid: row for mid, row in found.items() if self._held_spool_path(mid).with_suffix(".hooked").exists()}
        for peer in {row["peer"] for row in hooked.values()}:
            ids = [mid for mid, row in hooked.items() if row["peer"] == peer]
            self._journal_codex(peer, ids, "delivered-hook")
            self.log("HOOKED-ORPHAN-CLOSED", peer, ",".join(ids))
        for mid in hooked:
            self._held_spool_path(mid).with_suffix(".hooked").unlink(missing_ok=True)
        found = {mid: row for mid, row in found.items() if mid not in hooked}
        for mid in found:
            self._spool_move(mid, ".handed", ".json")
            self._release_stale_claim(mid)
        found = {mid: row for mid, row in found.items() if not self._held_spool_path(mid).with_suffix(".claimed").exists()}
        entries = {}
        for mid in found:
            path = self._held_spool_path(mid)
            for candidate in (path, path.with_suffix(".flushed")):
                try:
                    entry = json.loads(candidate.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if isinstance(entry, dict) and isinstance(entry.get("text"), str):
                    entries[mid] = {**entry, "_flushed": candidate.suffix == ".flushed"}
                    break
        need = {mid for mid in found if not isinstance((entries.get(mid) or {}).get("sender"), str) and mid not in senders}
        if need:
            try:
                for line in self._tail_lines(self.log_path):
                    hit = inbound_log_re().search(line)
                    if hit and hit.group(2) in need:
                        senders[hit.group(2)] = hit.group(3)
            except OSError:
                pass
        for mid, row in found.items():
            entry = entries.get(mid) or {}
            sender = entry.get("sender") if isinstance(entry.get("sender"), str) else senders.get(mid)
            if sender is None:
                sender = "unknown"
                self.log("ORPHAN-SENDER-UNKNOWN", row["peer"], mid)
            received = entry.get("received") if isinstance(entry.get("received"), (int, float)) else row.get("at")
            box = self.outbox.setdefault(row["peer"], {"inflight": None, "held": [], "failed": [], "p": self.peers.get(row["peer"])})
            box.setdefault("orphans", []).append({"id": mid, "sender": sender, "received": received if received is not None else time.time(),
                                                   "text": entry.get("text"), "flushed": bool(entry.get("_flushed")),
                                                   "client_message_id": entry.get("client_message_id"),
                                                   "reported_at": entry.get("reported_at"),
                                                   "expires_at": entry.get("expires_at")})
        self._reap_stale_spool_rows(found)
        self.log("HELD-BACKLOG-RECONCILED", f"orphans={len(found)}", f"journal_lines={len(lines)}",
                 f"ms={(time.perf_counter() - started) * 1000:.1f}")

    def _drain_orphans(self, peer) -> None:
        """Give each orphan parked for `peer` its one outcome now that the peer is at a turn: a `.json` row's text joins box["held"] (with a `flushed` event, a deliver_by and a bound check, unless a hook has claimed the row), a `.flushed` row becomes an aged item in box["aged"] that the inbox poll withdraws from the native queue first, and a text-less orphan is journalled `failed` with HELD_EXPIRED_RESTART and recorded undelivered so its sender is told.

        invariant: the orphans leave box["orphans"] before anything else runs, so an id is drained once; a peer with no router row yet keeps them parked."""
        box = self.outbox.get(peer)
        if box is None or not box.get("orphans"):
            return
        row = box.get("p") or self.peers.get(peer)
        if row is None or row.get("vendor") != "codex":
            return
        box["p"] = row
        orphans, box["orphans"] = box["orphans"], []
        lost = [{k: o[k] for k in ("id", "sender", "received", "text")} for o in orphans if o["text"] is None]
        offered, groups = [], {}
        for o in orphans:
            if o["text"] is None:
                continue
            msg = {k: o[k] for k in ("id", "sender", "received", "text")}
            for key in ("reported_at", "expires_at"):
                if o.get(key) is not None:
                    msg[key] = o[key]
            if o.get("flushed"):
                groups.setdefault(o.get("client_message_id") or o["id"], []).append({**msg, **({"client_message_id": o["client_message_id"]} if o.get("client_message_id") else {})})
                continue
            path = self._held_spool_path(o["id"])
            if path.with_suffix(".claimed").exists() or path.with_suffix(".hooked").exists():
                continue  # a hook has claimed this row since the scan: it owns the text
            msg["flushed"] = asyncio.Event()
            msg["deliver_by"] = time.time() + min(HOLD_BOUND_S, INFLIGHT_AGE_BOUND_S)
            box["held"].append(msg)
            offered.append(msg)
        for msgs in groups.values():
            now = time.time()
            box.setdefault("aged", []).append({"msgs": msgs, "text": self._coalesce(msgs), "echoed": False, "started": now,
                                               "received": min(m["received"] for m in msgs), "restored": True,
                                               **({"client_message_id": msgs[0]["client_message_id"]} if msgs[0].get("client_message_id") else {})})
        box["held"].sort(key=lambda m: m["received"])
        try:
            for msg in offered:
                self._schedule_bound_check(peer, msg)
            if groups:
                self._ensure_inbox_poll(peer)
        except RuntimeError:
            pass  # no running loop (a sync caller): the rows stay on disk for the next drain
        if lost:
            ids = [m["id"] for m in lost]
            self._record_undelivered(peer, lost, HELD_EXPIRED_RESTART)
            self._journal_codex(peer, ids, "failed", {i: {"outcome": HELD_EXPIRED_RESTART} for i in ids})
            self.log("HELD-EXPIRED-RESTART", peer, ",".join(ids))

    def _on_turn_boundary(self, peer, item) -> None:
        """The peer finished a turn while `item` was still unechoed: hand everything held to the next turn now, as a fresh item.

        invariant: `item` stays tracked (box["superseded"]) so it still ages out and reconciles on a late echo; a held message already steered by `_bound_check` is not in box["held"] and is never coalesced here. A boundary seen by a superseded item is ignored: it never supersedes a newer unechoed inflight item. Orphans of a prior router drain first, before any early return."""
        self._drain_orphans(peer)
        box = self.outbox.get(peer)
        if box is not None and box["inflight"] is item and not item["echoed"]:
            item["boundary_at"] = time.time()
        if box is None or box["inflight"] is not item or item["echoed"] or not box["held"]:
            return
        self._flush_held(peer, at_boundary=True)

    @staticmethod
    def _peer_idle(box) -> bool:
        """True when the peer's turn boundary was seen for the unechoed inflight item: nothing runs for the thread, so a held message can be started as a fresh turn."""
        stuck = box["inflight"]
        return stuck is not None and not stuck["echoed"] and "boundary_at" in stuck

    def _flush_held(self, peer, at_boundary=False) -> None:
        """Enqueue everything held for `peer` as ONE item, as a router-owned task; a no-op while an item is unechoed unless `at_boundary` (the peer's turn boundary supersedes the unechoed item)."""
        box = self.outbox.get(peer)
        if box is None or not box["held"]:
            return
        self._take_hooked(peer, box)
        # invariant: a dormant hold is never flushed to a gone thread.
        dormant = [m for m in box["held"] if "expires_at" in m]
        if dormant and not self.peer_stale(peer):
            dormant = []
        if len(box["held"]) == len(dormant):
            return
        stuck = box["inflight"]
        if stuck is not None:
            if not at_boundary or stuck["echoed"]:
                return
            box.setdefault("superseded", []).append(stuck)
            box["inflight"] = None
        msgs, box["held"] = [m for m in box["held"] if m not in dormant], dormant
        claimed = []
        for m in msgs:
            self._release_stale_claim(m["id"])
            try:
                os.replace(self._held_spool_path(m["id"]), self._held_spool_path(m["id"]).with_suffix(".flushed"))
            except OSError:
                # no row (spool write failed) keeps the message; a hook claim (`.claimed` in flight, `.hooked` answered) owns it
                path = self._held_spool_path(m["id"])
                if path.with_suffix(".hooked").exists() or path.with_suffix(".claimed").exists():
                    claimed.append(m)
        if claimed:
            msgs = [m for m in msgs if m not in claimed]
            box["held"] = claimed + dormant
            self._take_hooked(peer, box)
        for m in msgs:
            if "flushed" in m:
                m["flushed"].set()
        if not msgs:
            return
        now = time.time()
        item = {"msgs": msgs, "text": self._coalesce(msgs), "echoed": False, "started": now, "received": now}
        box["inflight"] = item
        task = asyncio.get_running_loop().create_task(self._flush_task(peer, item))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        self._start_age_watch(peer, item)

    def _start_age_watch(self, peer, item) -> None:
        """Track `item`'s age watch as item["age_task"]; `_on_echo` cancels it."""
        task = asyncio.get_running_loop().create_task(self._age_watch(peer, item))
        item["age_task"] = task
        self.age_tasks.add(task)
        task.add_done_callback(self.age_tasks.discard)

    async def _flush_task(self, peer, item) -> None:
        ids = ",".join(m["id"] for m in item["msgs"])
        try:
            reply = await self._run_codex_item(peer, item)
        except Exception as e:
            self.log("TURN-FAILED", peer, type(e).__name__, e)
            self.log_exception("turn-failed", e, peer)
            return
        box = self.outbox.get(peer)
        if box is not None:
            self._note_evidence(box, item["msgs"], "HARVESTED")
        self.log("HARVESTED", peer, ids, str(reply).strip()[:200])  # held senders get no routed reply

    def _on_idle_wake(self, peer, item, receipt) -> None:
        """Keep the adapter's idle-wake `receipt` on `item`, release a held reply waiting on it, and journal a `woken` row per message when it woke the thread."""
        item.update(idle_wake=receipt)
        arrived = item.get("idle_wake_event")
        if arrived is not None:
            arrived.set()
        if isinstance(receipt, dict) and (receipt.get("woke") or {}).get("woke") is True:
            self._journal_codex(peer, [m["id"] for m in item["msgs"]], "woken")

    async def _held_wake(self, peer, msg) -> dict:
        """The idle-wake receipt of the item that just took held `msg` out of the hold, else {}.

        Waits up to WAKE_RECEIPT_WAIT_S for the adapter's receipt; the reply never claims a wake the adapter did not report."""
        box = self.outbox.get(peer)
        item = box["inflight"] if box is not None else None
        if item is None or not any(m is msg for m in item["msgs"]):
            return {}
        if "idle_wake" not in item:
            arrived = item.setdefault("idle_wake_event", asyncio.Event())
            try:
                await asyncio.wait_for(arrived.wait(), WAKE_RECEIPT_WAIT_S)
            except asyncio.TimeoutError:
                return {}
        return dict(item.get("idle_wake") or {})

    async def _run_codex_item(self, peer, item, on_queued=None) -> str:
        """Run `item` through the Codex adapter and return its reply.

        When the adapter returns without the echo having been seen (socket turn, exec fallback, no
        rollout), inflight is cleared and the held messages flush so the peer never wedges."""
        box = self.outbox[peer]
        self._drain_orphans(peer)
        p = {**box["p"], "on_queued": on_queued, "on_echoed": lambda: self._on_echo(peer, item),
             "on_turn_boundary": lambda: self._on_turn_boundary(peer, item),
             "on_idle_wake": lambda receipt: self._on_idle_wake(peer, item, receipt),
             "on_client_id": lambda client_id: self._stamp_client_id(item, client_id)}
        ids = [m["id"] for m in item["msgs"]]
        try:
            reply = await self.adapters["codex"](p, item["text"])
            if item.get("withdrawn") and not item["echoed"]:
                return reply  # the text went back to the inbox: it is neither failed, harvested nor re-enqueued
            if reply == STRANDED_REPLY and not item["echoed"]:
                self.log("STRANDED", peer, ",".join(ids), "re-enqueue")
                reply = await self.adapters["codex"](p, item["text"])
                if reply == STRANDED_REPLY and not item["echoed"]:
                    self.log("STRAND-FAILED", peer, ",".join(ids))
                    box["failed"] = (box["failed"] + ids)[-BOX_HISTORY_BOUND:]
                    self._record_undelivered(peer, item["msgs"], "failed")
                    await self._journal_codex_wait(peer, ids, "failed")
                    return "not handed off: queued item stranded twice and was not handed to the session"
            if not_handed(reply):
                self._record_undelivered(peer, item["msgs"], "failed")
                await self._journal_codex_wait(peer, ids, "failed")
            elif str(reply).strip() not in (*NO_REPLY_MARKERS, STRANDED_REPLY, HELD_REPLY):
                late = {i: d for i, d in item.get("late", {}).items() if i in ids}
                # The Router never forwards a Codex final answer (`_log_final_answer_dropped`), so every harvested row says so.
                detail = {i: {**late.get(i, {}), "forwarded": False} for i in ids}
                await self._journal_codex_wait(peer, ids, "harvested", self._client_witness(item, ids, detail))
            else:
                await self._journal_flush()
            if not item["echoed"] and not not_handed(reply) and reply != STRANDED_REPLY:
                item["returned_unechoed"] = True
            return reply
        except Exception:
            if item.get("withdrawn") and not item["echoed"]:
                return STRANDED_REPLY
            self._record_undelivered(peer, item["msgs"], "failed")
            await self._journal_codex_wait(peer, ids, "failed")
            raise
        finally:
            if item in box.get("superseded", ()):
                box["superseded"].remove(item)
            if box["inflight"] is item:
                box["inflight"] = None
                self._flush_held(peer)

    async def turn(self, peer, text, addressed=None, deliver_only=False, source_name=None, *, daemon_address=False,
                   on_reply=None, msg_id=None) -> str:
        """One adapter turn for `peer` under its lock; a failure becomes the reply text.

        `addressed`, when given, collects the names the peer sent to by its own addressed send
        during this turn, so the caller can skip the harvested reply for those. A Codex peer with an
        unechoed item in its queue holds the message instead and returns HELD_REPLY. With `on_reply`
        (an async callable taking the reply), an idle Codex peer returns {"injected"|"queued": True,
        "msg_id", "detached": True} at the echo or the enqueue and `on_reply` receives the reply later.
        """
        p = self.peers[peer]
        lock = self.locks[peer]
        await lock.acquire()
        held = True
        keep_addressed = False

        def release():
            # The lock orders enqueues, not replies: a queued Codex message must not wait on an earlier turn's reply.
            nonlocal held
            if held:
                held = False
                lock.release()

        if addressed is not None:
            self.addressed.setdefault(peer, []).append(addressed)
        try:
            try:
                stale = self.peer_stale(peer)
                if stale and not daemon_address:
                    if self._dormant_peer(peer):
                        return await self._hold_dormant(peer, text, msg_id)
                    return f"not handed off: {STALE_CODEX_ERROR}"
                if p["vendor"] == "codex":
                    metadata = await asyncio.to_thread(codex_thread_metadata, self.codex_home, [p["target"]])
                    if not codex_is_sendable_root(metadata.get(p['target'], {})):
                        return 'not handed off: Codex target is not an independently sendable root'
                if daemon_address:
                    daemon = await asyncio.to_thread(self._daemon_binding, p)
                    if daemon is None or self.peers.get(peer) != p:
                        if self.peers.get(peer) == p and self._dormant_peer(peer):
                            return await self._hold_dormant(peer, text, msg_id)
                        return f"not handed off: {STALE_CODEX_ERROR}"
                    codex = _sibling("unimatrix-peer-codex.py", "unimatrix_peer_codex")
                    try:
                        return await codex.daemon_enqueue(self._daemon_endpoint(codex), p["target"], peer, daemon,
                                                          _liveness().codex_terminal_owns_listener, text)
                    except codex.QueueFull as full:
                        return {"queue_full": True, "depth": full.cap}
                    except codex.QueueNotSubmitted:
                        if self._dormant_peer(peer):
                            return await self._hold_dormant(peer, text, msg_id)
                        raise
                if p["vendor"] == "codex" and not p.get("tui") and self.thread_held(p["target"]):
                    p = {**p, "tui": True}
                if p["vendor"] == "grok":
                    p = {**p, "source_name": source_name}
                elif p["vendor"] in ("agy", *NATIVE_DISCOVERY_VENDORS):
                    p = {**p, "source_name": source_name}
                    if deliver_only:
                        p["deliver_only"] = True
                if p["vendor"] == "codex":
                    msg_id = msg_id or uuid.uuid4().hex[:12]
                    named = re.match(r"(?:\[Unimatrix sender role: [^\]\n]*\]\n)?\[([^\]\n]+)\] ", text)
                    msg = {"id": msg_id, "sender": named.group(1) if named else "unknown",
                           "received": time.time(), "text": text}
                    self.log("INBOUND", peer, msg_id, f"from={msg['sender']}",
                             time.strftime("received=%H:%M:%S", time.localtime(msg["received"])))
                    box = self.outbox.setdefault(peer, {"inflight": None, "held": [], "failed": [], "p": p})
                    box["p"] = p
                    await self._journal_codex_wait(peer, [msg_id], "enqueued")
                    steerable = box["inflight"] is not None or p.get("tui")
                    if steerable and await self._steer_msg(peer, p, msg):
                        self._note_evidence(box, [msg], "INJECTED")
                        await self._journal_codex_wait(peer, [msg_id], "injected")
                        return {"injected": True, "steered": True, "msg_id": msg_id}
                    if box["inflight"] is not None or p.get("tui") or self._hook_capable(peer):
                        # trap: a held message is also spooled, so a TUI thread's next prompt or PostToolUse hook claims it
                        # before the bound check queues it (_take_hooked). A TUI thread's native queue drains only at
                        # its turn end, so even with nothing ahead a TUI or hook-capable peer's message is held for the hook first.
                        msg["flushed"] = asyncio.Event()
                        unsteerable = msg.get("steer_skipped") in UNSTEERABLE_REASONS
                        if not unsteerable:
                            msg["deliver_by"] = msg["received"] + min(HOLD_BOUND_S, INFLIGHT_AGE_BOUND_S)
                        box["held"].append(msg)
                        self._spool_held(peer, msg)
                        await self._journal_codex_wait(peer, [msg_id], "held")
                        if unsteerable:
                            self.log("HELD", peer, msg_id, f"pending={self.codex_pending(peer)['pending']}",
                                     f"steer_skipped={msg['steer_skipped']}", "delivers=next-turn")
                        else:
                            self.log("HELD", peer, msg_id, f"pending={self.codex_pending(peer)['pending']}",
                                     time.strftime("deliver_by=%H:%M:%S", time.localtime(msg["deliver_by"])))
                        if self._peer_idle(box):
                            self._flush_held(peer, at_boundary=True)
                        elif box["inflight"] is None and steerable and msg.get("steer_skipped") != "no-adapter":
                            # trap: the steer found no running turn and the wake did not start one, so nothing is ahead
                            # of this message; the adapter turn that flushes it reports the wake receipt. A turn the control
                            # socket cannot see (a TUI's own server) is asked for: while it runs the message stays claimable.
                            if await self._turn_running(peer, box) is True and not unsteerable:
                                self._schedule_bound_check(peer, msg)
                            else:
                                self._flush_held(peer)
                        elif not unsteerable:
                            self._schedule_bound_check(peer, msg)
                        held_reply = HeldReply(HELD_REPLY)
                        held_reply.msg_id = msg_id
                        if msg["flushed"].is_set():
                            held_reply.wake = await self._held_wake(peer, msg)
                        return held_reply
                    item = {"msgs": [msg], "text": text, "echoed": False, "started": time.time(),
                            "received": msg["received"]}
                    box["inflight"] = item
                    self._spool_held(peer, msg, ".flushed")
                    self._start_age_watch(peer, item)
                    if on_reply is None:
                        return await self._run_codex_item(peer, item, on_queued=release)
                    reply = await self._run_detached(peer, item, release, on_reply, addressed)
                    keep_addressed = isinstance(reply, dict) and reply.get("detached") is True
                    return reply
                return await self.adapters[p["vendor"]](p, text)
            except Exception as e:
                self.log("TURN-FAILED", peer, type(e).__name__, e)
                self.log_exception("turn-failed", e, peer)
                return f"not handed off: {e}"
        finally:
            release()
            if addressed is not None and not keep_addressed:
                self._close_addressed(peer, addressed)

    def _close_addressed(self, peer, addressed) -> None:
        open_turns = [t for t in self.addressed.get(peer, []) if t is not addressed]
        if open_turns:
            self.addressed[peer] = open_turns
        else:
            self.addressed.pop(peer, None)

    async def _run_detached(self, peer, item, release, on_reply, addressed) -> "str | dict":
        """Return an ack dict (detached=True) at the first echo or enqueue of `item`, else the reply as an inline turn does.

        invariant: after a detached return the task alone closes the caller's `addressed` entry."""
        signal = item["signal"] = asyncio.Event()
        state = {"detached": False}

        def queued() -> None:
            item["queued"] = True
            release()
            signal.set()

        async def run() -> "str | None":
            try:
                reply = await self._run_codex_item(peer, item, on_queued=queued)
            except Exception as e:
                self.log("TURN-FAILED", peer, type(e).__name__, e)
                self.log_exception("turn-failed", e, peer)
                reply = f"not handed off: {e}"
            finally:
                signal.set()
            if not state["detached"]:
                return reply
            try:
                await on_reply(reply)
            except Exception as e:
                self.log("TURN-FAILED", peer, type(e).__name__, e)
                self.log_exception("turn-failed", e, peer)
            finally:
                if addressed is not None:
                    self._close_addressed(peer, addressed)

        task = asyncio.get_running_loop().create_task(run())
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        try:
            await signal.wait()
        except asyncio.CancelledError:
            task.cancel()
            raise
        if task.done():
            return task.result()
        state["detached"] = True
        msg_id = item["msgs"][0]["id"]
        kind = "injected" if item["echoed"] else "queued"
        self.log("DETACHED", peer, msg_id, kind)
        return {kind: True, "msg_id": msg_id, "detached": True, **(item.get("idle_wake") or {})}

    def thread_held(self, thread_id):
        """True while a process holds the Codex writer lock of `thread_id`, so a TUI owns the thread.

        The route follows the holder, never whether the app-server socket connects: that daemon
        is up beside a TUI and rejects a turn on a thread the TUI writes.
        """
        if not self.codex_locks_dir or not thread_id:
            return False
        return lock_held(os.path.join(self.codex_locks_dir, f"{thread_id}.lock"))

    def _session_at(self, endpoint):
        """True when a roster session file registers `endpoint` as its messaging socket."""
        try:
            files = os.listdir(self.sessions_dir)
        except FileNotFoundError:
            return False
        for f in files:
            try:
                with open(os.path.join(self.sessions_dir, f), encoding="utf-8") as fh:
                    e = json.load(fh)
            except (OSError, ValueError):
                continue
            if endpoint and isinstance(e, dict) and e.get("messagingSocketPath") == endpoint:
                return True
        return False

    def session_names(self):
        """Names of the live roster sessions that are not the router's own peers."""
        names = set()
        try:
            files = os.listdir(self.sessions_dir)
        except FileNotFoundError:
            return []
        for f in files:
            if not f.endswith(".json"):
                continue
            try:
                with open(os.path.join(self.sessions_dir, f), encoding="utf-8") as fh:
                    e = json.load(fh)
            except (OSError, ValueError):
                continue
            if (isinstance(e, dict) and isinstance(e.get("name"), str) and e["name"] not in self.peers and e["name"] not in self.transport_sources
                    and isinstance(e.get("pid"), int) and _roster().pid_alive(e["pid"]) and self.external_codex_sendable(e)):
                names.add(e["name"])
        return sorted(names)

    def _host_session_snapshot(self, loaded=None, *, local_only=False) -> tuple:
        """`(loaded rows, eligible host sessions)`; `local_only` leaves mirror rows out of `eligible`.

        invariant: a `local_only` listing drops mirrors afterwards (`roster_rows`), so the idle footer projection never pays the per-mirror verdict."""
        loaded = self._cycle_rows() if loaded is None else self._minted_rows(loaded)
        roster = _roster()
        candidates = [entry for entry in loaded
                      if not (local_only and (entry.get(roster.FAR_SOCKET_FIELD) or entry.get("unimatrixRemote")))
                      and isinstance(entry.get("name"), str) and entry["name"] not in self.peers
                      and entry["name"] not in self.transport_sources and not roster.transport_row(entry)
                      and isinstance(entry.get("pid"), int)
                      and not _core_module("proc").holder_proven_dead(entry, roster.pid_alive, roster.proc_start)]
        uuids = {}
        for entry in candidates:
            decided, value = Router._external_codex_local_verdict(entry)
            if not decided:
                uuids[value] = None
        metadata = codex_thread_metadata(self.codex_home, uuids) if uuids else {}
        eligible = [entry for entry in candidates if self.external_codex_sendable(entry, metadata=metadata)]
        return loaded, eligible

    def session_details(self, eligible=None):
        """Identity metadata for host sessions, keyed by their unchanged routable names."""
        details, latest = {}, {}
        if eligible is None:
            _, eligible = self._host_session_snapshot()
        for entry in eligible:
            name = entry["name"]
            rank = entry.get("startedAt") or 0
            if name in latest and latest[name] > rank:
                continue
            latest[name] = rank
            details[name] = {**_roster().session_identity(entry), "status": entry.get("status") or "unknown"}
        return details

    def _transport_origins_path(self) -> str:
        return os.path.join(self.state_dir, "transport-origins.json")

    def _load_transport_origins(self) -> None:
        """Re-read the face -> origin map a previous router wrote, so a reply to a face name sent before a restart still finds its origin."""
        try:
            with open(self._transport_origins_path(), encoding="utf-8") as fh:
                saved = json.load(fh)
        except (OSError, ValueError):
            saved = {}
        for path in (Path(self.state_dir) / "transport-origins").glob("*.json"):
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(saved, dict):
                saved[path.stem] = record
        if isinstance(saved, dict):
            for face, origin in saved.items():
                if (isinstance(face, str) and
                        ((isinstance(origin, str) and origin) or
                         (isinstance(origin, dict) and isinstance(origin.get("source"), str)
                          and isinstance(origin.get("destination"), str)
                          and all(key in origin and (origin[key] is None or
                                  (isinstance(origin[key], list) and len(origin[key]) in (3, 6)
                                   and all(v is None or isinstance(v, (str, int)) for v in origin[key])))
                                  for key in ("source_id", "destination_id"))))):
                    self.transport_origins.setdefault(face, origin)

    def _transport_identity(self, name, *, rows=None) -> list | None:
        owned = self._daemon_addressed_identity(name)
        if owned:
            return owned
        endpoint = self.resolve_sender(name, rows=rows)
        return self.last_transport_identity if endpoint else None

    def _daemon_addressed_identity(self, name) -> list | None:
        """Transport identity of a daemon-addressed Codex peer, else None.

        invariant: the gate is the one the direct send's stale branch applies (address_version), so a
        binding variant `_daemon_list_ready` accepts or refuses never changes who may send or reply."""
        peer = self.peers.get(name) if isinstance(name, str) else None
        if (not peer or peer.get("vendor") != "codex" or name not in self.dead_holders
                or not peer.get("address_version") or not peer.get("target")):
            return None
        return ["codex", _contract().local_box(), peer["target"]]

    @staticmethod
    def _transport_name(binding):
        return readable_peer_name("unimatrix", json.dumps(binding, sort_keys=True), "transport")

    @staticmethod
    def _row_transport_identity(row, box):
        session = row.get("target") or row.get("sessionId")
        identity = [row.get("vendor") or "claude", box, session]
        if not session:
            identity.extend([row.get("messagingSocketPath"), row.get("pid"), row.get("procStart") or row.get("startedAt")])
        return identity

    def _live_transport_identities(self, wanted) -> set:
        roster = _roster()
        local = _contract().local_box()
        live, holders = set(), {}
        snapshot = self._scan_rows.get()
        for row in (snapshot if snapshot is not None else self._session_rows(strict=True)):
            if not row.get("messagingSocketPath") or row.get("unimatrixTransport"):
                continue
            box = _contract().agent_row(row, local)["box"]
            identity = self._row_transport_identity(row, box)
            if (not all(value is None or isinstance(value, (str, int)) for value in identity)
                    or tuple(identity) not in wanted):
                continue
            holder = (row.get("pid"), row.get("procStart"))
            if type(holder[0]) is not int or not isinstance(holder[1], (str, type(None))):
                continue
            if holder not in holders:
                holders[holder] = roster.entry_live(row)
            if holders[holder] and not roster.mirror_orphaned(row) and not roster.mirror_unbacked(row):
                live.add(tuple(identity))
        return live

    def _remove_or_owe(self, *paths) -> None:
        """Unlink each path; one in use stays in `owed_removals`. Logs other OS errors and never raises them."""
        for path in map(str, paths):
            try:
                _unlink(path)
            except PermissionError as exc:
                if path not in self.owed_removals:
                    if len(self.owed_removals) >= MAX_OWED_REMOVALS:
                        oldest = next(iter(self.owed_removals))
                        del self.owed_removals[oldest]
                        self.log("REMOVE-OWED-DROPPED", oldest)
                    self.owed_removals[path] = None
                    self.log("REMOVE-OWED", path, exc)
                continue
            except OSError as exc:
                self.log("REMOVE-FAILED", path, exc)
            self.owed_removals.pop(path, None)

    def _settle_owed(self) -> None:
        """One attempt at every owed removal and write; runs on the loop, so no rebind can interleave."""
        self._remove_or_owe(*self.owed_removals)
        for name, reg in list(self.owed_writes.items()):
            if self.transport_servers.get(name, (None, None))[1] is reg:
                try:
                    if reg.write_once():
                        continue
                except OSError as exc:
                    self.log("TRANSPORT-WRITE-FAILED", name, exc)
            del self.owed_writes[name]

    def _settle_owed_soon(self) -> None:
        loop, due = asyncio.get_running_loop(), 0.0
        for delay in OWED_RETRY_SECONDS:
            due += delay
            loop.call_later(due, self._settle_owed)

    def _release_transport(self, name, *, forget) -> None:
        listener = self.transport_servers.pop(name, None)
        self.owed_writes.pop(name, None)
        if listener:
            server, reg = listener
            if server:
                server.close()
                self._remove_or_owe(reg.endpoint)
            if reg is not None:
                self._remove_or_owe(reg.entry, reg.key)
            if self.owed_removals:
                self._settle_owed_soon()
        self.transport_sources.pop(name, None)
        self.transport_targets.pop(name, None)
        self.fd_budget.release(name)
        if forget:
            self.transport_released.discard(name)
            if isinstance(self.transport_origins.get(name), dict):
                self._remove_or_owe(Path(self.state_dir) / "transport-origins" / (name + ".json"))
            self.transport_origins.pop(name, None)
            self.transport_used.pop(name, None)
            self.transport_used_at.pop(name, None)

    def _observe_far_inventory(self, remote, generation, inventory):
        box = _contract().box_id(remote)
        previous = self.transport_far_absences.pop(box, {})
        if not isinstance(inventory, list) or not all(isinstance(sid, str) and sid for sid in inventory):
            return
        advertised = set(inventory)
        now = time.monotonic()
        missing = {}
        for binding in self.transport_origins.values():
            if not isinstance(binding, dict):
                continue
            for identity in (binding["source_id"], binding["destination_id"]):
                if not identity or not identity[2] or _contract().box_id(identity[1]) != box:
                    continue
                sid = identity[2]
                if sid in advertised:
                    continue
                prior = previous.get(sid)
                continuous = prior and prior[2] == generation and now - prior[1] <= 2 * _roster().POLL_SECONDS
                missing[sid] = (prior[0] if continuous else now, now, generation)
        if missing:
            self.transport_far_absences[box] = missing

    def _transport_identity_expired(self, identity, local):
        box = _contract().box_id(identity[1])
        if box == local:
            return True
        absent = self.transport_far_absences.get(box, {}).get(identity[2])
        return bool(absent and absent[1] - absent[0] >= _roster().FAR_SEEN_MAX_AGE_SECONDS
                    and time.monotonic() - absent[1] <= 2 * _roster().POLL_SECONDS)

    async def _reconcile_transports(self) -> None:
        async with self.transport_lock:
            if self.draining:
                return
            for name, source in tuple(self.transport_sources.items()):
                if source is None and not self.transport_sending.get(name):
                    self._release_transport(name, forget=True)
            self._reap_stale_transports()
            bindings = [(name, binding) for name, binding in self.transport_origins.items()
                        if isinstance(binding, dict) and binding.get("source_id")]
            if not bindings:
                return
            wanted = {tuple(identity) for _, binding in bindings for identity in
                      (binding["source_id"], binding["destination_id"]) if identity}
            try:
                live = await asyncio.to_thread(self._live_transport_identities, wanted)
            except (OSError, ValueError):
                return
            local = _contract().local_box()
            for name, binding in bindings:
                if self.transport_sending.get(name) or name != self._transport_name(binding):
                    continue
                ids = [identity for identity in (binding["source_id"], binding["destination_id"]) if identity]
                missing = [identity for identity in ids if tuple(identity) not in live]
                if missing:
                    self._release_transport(name, forget=any(self._transport_identity_expired(identity, local)
                                                             for identity in missing))
                elif (name not in self.transport_sources and name not in self.transport_released
                        and len(self.transport_sources) < self._transport_keep_limit()):
                    self.transport_sources[name] = binding["source"]
                    self.transport_targets[name] = binding["destination"]
                    try:
                        await self._bind_transport_face(name)
                    except (OSError, RuntimeError) as exc:
                        self._release_transport(name, forget=False)
                        self.log("TRANSPORT-RESTORE-FAILED", name, exc)

    @staticmethod
    def _transport_keep_limit() -> int:
        """Open listeners kept regardless of idle time: 7/8 of the cap, at least 1."""
        return max(1, MAX_TRANSPORT_LISTENERS * 7 // 8)

    def _release_listener_for_room(self, name) -> None:
        """Unbind `name` to free a slot; a registered caller's return is kept and the tick does not rebind it."""
        registered = self.transport_sources.get(name) is not None
        self._release_transport(name, forget=not registered)
        if registered:
            self.transport_released.add(name)

    def _reap_stale_transports(self) -> None:
        """invariant: idle time never unbinds a listener below the keep limit; a send in flight is never released."""
        excess = len(self.transport_sources) - self._transport_keep_limit()
        if excess > 0:
            idle = sorted((self.transport_used.get(name, 0), name) for name in self.transport_sources
                          if not self.transport_sending.get(name))
            for _, name in idle[:excess]:
                self._release_listener_for_room(name)
        now = time.monotonic()
        for name in tuple(self.transport_origins):
            if self.transport_sending.get(name):
                continue
            if now - self.transport_used_at.setdefault(name, now) >= TRANSPORT_RETURN_WINDOW_SECONDS:
                self._release_transport(name, forget=True)

    def _transport_capacity_refusal(self, listeners_full: bool) -> RuntimeError:
        by_box = {}
        for binding in self.transport_origins.values():
            identity = binding.get("source_id") if isinstance(binding, dict) else None
            box = identity[1] if identity and isinstance(identity[1], str) else "unregistered"
            by_box[box] = by_box.get(box, 0) + 1
        idle = [(self.transport_used.get(name, 0), name) for name in self.transport_sources
                if not self.transport_sending.get(name)]
        oldest = min(idle)[1] if idle else None
        busy = sum(1 for name in self.transport_sources if self.transport_sending.get(name))
        cause = (f"listener cap {MAX_TRANSPORT_LISTENERS} reached ({len(self.transport_sources)} open, {busy} with a send in flight)"
                 if listeners_full else f"saved-return cap {MAX_TRANSPORT_ORIGINS} reached ({len(self.transport_origins)} saved)")
        top = ", ".join(f"{box}={count}" for box, count in sorted(by_box.items(), key=lambda kv: (-kv[1], kv[0]))[:5]) or "none"
        return RuntimeError(f"transport capacity reached: {cause}; saved returns per origin box: {top}; "
                            f"oldest idle listener: {oldest or 'none'}; retry the existing conversation "
                            "or send directly to the registered peer")

    def _transport_touch(self, name) -> None:
        self.transport_tick += 1
        self.transport_used[name] = self.transport_tick
        self.transport_used_at[name] = time.monotonic()
        self.fd_budget.touch(name)

    def _transport_started(self, name):
        self._transport_touch(name)
        self.transport_sending[name] = self.transport_sending.get(name, 0) + 1

    def _transport_done(self, name, *, release=True) -> None:
        """End one send. With `release`, only a listener with no registered caller is unbound."""
        self.transport_sending[name] -= 1
        if not self.transport_sending[name]:
            del self.transport_sending[name]
            if (release and name in self.transport_servers and self.transport_sources.get(name) is None
                    and not self.draining):
                self._release_transport(name, forget=False)
                self.transport_released.add(name)

    def _reclaim_transport_listener(self):
        idle = [(source is not None, self.transport_used.get(name, 0), name)
                for name, source in self.transport_sources.items() if not self.transport_sending.get(name)]
        if idle:
            self._release_listener_for_room(min(idle)[2])

    def _reclaim_transport_origin(self):
        idle = [(self.transport_used.get(name, 0), name) for name in self.transport_origins
                if name not in self.transport_sources and not self.transport_sending.get(name)]
        if idle:
            self._release_transport(min(idle)[1], forget=True)

    def _transport_binding(self, source, destination, rows):
        return {"source": source, "destination": destination,
                "source_id": self._transport_identity(source, rows=rows),
                "destination_id": self._transport_identity(destination, rows=rows)}

    def _existing_transport(self, binding):
        name = self._transport_name(binding)
        if binding["source_id"] and binding["destination_id"]:
            reverse = {"source": binding["destination"], "destination": binding["source"],
                       "source_id": binding["destination_id"], "destination_id": binding["source_id"]}
            reverse_name = self._transport_name(reverse)
            if self.transport_origins.get(reverse_name) == reverse and reverse_name in self.transport_sources:
                return reverse_name
        if name in self.transport_origins and self.transport_origins[name] != binding:
            raise RuntimeError("transport return address conflicts with another conversation")
        if name in self.transport_sources:
            return name
        return None

    def _released_reverse(self, binding) -> tuple | None:
        """(name, binding) of the released face that carried the opposite direction of `binding`, else None."""
        if not (binding["source_id"] and binding["destination_id"]):
            return None
        reverse = {"source": binding["destination"], "destination": binding["source"],
                   "source_id": binding["destination_id"], "destination_id": binding["source_id"]}
        name = self._transport_name(reverse)
        if name in self.transport_released and self.transport_origins.get(name) == reverse:
            return name, reverse
        return None

    async def _transport_face(self, source, destination) -> str:
        """Lazily register a genuine transport sender for one source/destination conversation."""
        async with self.transport_lock:
            if self.draining:
                raise RuntimeError("router generation cannot open a transport route")
            binding = self._transport_binding(source, destination, self._send_rows.get() or self._session_rows())
            existing = self._existing_transport(binding)
            if existing is not None:
                # invariant: every bind holds this lock, so a name with no listener here is dead, not in progress.
                if existing not in self.transport_servers:
                    try:
                        await self._spawn_face(existing)
                    except Exception as exc:
                        self._release_transport(existing, forget=False)
                        self.transport_released.add(existing)
                        raise OSError(f"sender face {self.endpoint_of(existing)} is missing: {exc}") from exc
                self._transport_touch(existing)
                return existing
            released = self._released_reverse(binding)
            if released is not None:
                name, reverse = released
                if len(self.transport_sources) >= MAX_TRANSPORT_LISTENERS:
                    self._reclaim_transport_listener()
                if len(self.transport_sources) >= MAX_TRANSPORT_LISTENERS:
                    raise self._transport_capacity_refusal(True)
                self.transport_sources[name], self.transport_targets[name] = reverse["source"], reverse["destination"]
                self.transport_released.discard(name)
                try:
                    await self._bind_transport_face(name)
                except BaseException as exc:
                    self.transport_sources.pop(name, None)
                    self.transport_targets.pop(name, None)
                    self.transport_released.add(name)
                    if isinstance(exc, Exception):
                        raise OSError(f"sender face {self.endpoint_of(name)} is missing: {exc}") from exc
                    raise
                self._transport_touch(name)
                return name
            name = self._transport_name(binding)
            new = name not in self.transport_origins
            if len(self.transport_sources) >= MAX_TRANSPORT_LISTENERS:
                self._reclaim_transport_listener()
            if new and binding["source_id"] and len(self.transport_origins) >= MAX_TRANSPORT_ORIGINS:
                self._reclaim_transport_origin()
            listeners_full = len(self.transport_sources) >= MAX_TRANSPORT_LISTENERS
            if listeners_full or (new and binding["source_id"] and len(self.transport_origins) >= MAX_TRANSPORT_ORIGINS):
                raise self._transport_capacity_refusal(listeners_full)
            self.transport_sources[name] = source if binding["source_id"] else None
            self.transport_targets[name] = destination
            self.transport_released.discard(name)
            self._transport_touch(name)
            try:
                if new and binding["source_id"]:
                    receipts = Path(self.state_dir) / "transport-origins"
                    _private_dir(receipts)
                    self.owed_removals.pop(str(receipts / (name + ".json")), None)
                    _roster().write_json_atomic(str(receipts / (name + ".json")), binding)
                    self.transport_origins[name] = binding
                await self._spawn_face(name)
            except BaseException as exc:
                self.transport_sources.pop(name)
                self.transport_targets.pop(name)
                if new and name in self.transport_origins:
                    self.transport_origins.pop(name)
                    _unlink(str(receipts / (name + ".json")))
                if isinstance(exc, Exception):
                    raise OSError(f"sender face {self.endpoint_of(name)} is missing: {exc}") from exc
                raise
        return name

    async def _bind_transport_face(self, name) -> None:
        if self.lease is None or not self.owner_start:
            raise RuntimeError("router generation cannot open a transport route")
        if not await self._fd_admit("transport", name, ("face", "transport")):
            raise RuntimeError(f"transport route {name} shed: listener fd budget {self.fd_budget.capacity} is full")
        endpoint = self.endpoint_of(name)
        reg = Registration(name, endpoint, self.sessions_dir, vendor="transport", owner_start=self.owner_start)
        reg.data.update(unimatrixRouterPid=reg.pid, unimatrixRouterStart=self.owner_start, unimatrixTransport=True)
        handler = face_handler(reg, self._dispatch)

        async def receive(reader, writer) -> None:
            self.inflight += 1
            self.activity += 1
            self._transport_started(name)
            try:
                await handler(reader, writer)
            finally:
                self._transport_done(name, release=False)
                self.inflight -= 1

        try:
            server = await start_private_server(receive, endpoint)
        except OSError as exc:
            self.fd_budget.release(name)
            if exc.errno in FD_EXHAUSTED_ERRNOS:
                self.fd_budget.alarm(exc)
                self.fd_budget.shed("transport", name)
                raise RuntimeError(f"transport route {name} shed: out of file descriptors") from exc
            raise
        except BaseException:
            self.fd_budget.release(name)
            raise
        try:
            if self.draining:
                raise RuntimeError("router generation is draining")
            # invariant: a rebind reuses the released face's paths, so no removal may stay owed for them;
            # they are dropped only once the listener is bound, and the handler below owes them again.
            for path in (endpoint, reg.entry, reg.key):
                self.owed_removals.pop(path, None)
            held = reg.write_once()
            if held:
                if not (os.path.exists(reg.entry) or os.path.exists(reg.key)):
                    raise held
                reg.adopt_disk_token()
                self.owed_writes[name] = reg
                self.log("TRANSPORT-WRITE-OWED", name, held)
        except BaseException:
            server.close()
            self._remove_or_owe(endpoint, reg.entry, reg.key)
            self.fd_budget.release(name)
            raise
        self.transport_servers[name] = server, reg
        if name in self.owed_writes:
            self._settle_owed_soon()

    def _close_transport_servers(self):
        for server, reg in self.transport_servers.values():
            if server is not None:
                server.close()
                _unlink(reg.endpoint)
        self.transport_servers = {name: (None, reg) for name, (_, reg) in self.transport_servers.items()}

    async def _sync_mirrors(self, req) -> dict:
        if self.draining or self.lease is None or not self.owner_start:
            return {"ok": False, "error": "router generation cannot reconcile mirrors"}
        remote, key, tunnel = req.get("remote"), req.get("key"), req.get("tunnel_remote")
        owner, records = req.get("owner"), req.get("routes")
        if (not isinstance(remote, str) or not remote or not isinstance(key, str) or not key
                or (tunnel is not None and not isinstance(tunnel, str))
                or not isinstance(owner, dict) or not isinstance(records, list)):
            return {"ok": False, "error": "invalid mirror roster"}
        roster = _roster()
        pid, birth = owner.get("unimatrixRosterPid"), owner.get("unimatrixRosterProcStart")
        if not roster._liveness().supervisor_live({"pid": pid, "procStart": birth}):
            return {"ok": False, "error": "mirror roster owner generation is stale"}
        generation = remote, pid, birth
        target = {}
        for entry in records:
            if not isinstance(entry, dict):
                return {"ok": False, "error": "invalid mirror route"}
            sock, far_pid = entry.get(roster.FAR_SOCKET_FIELD), entry.get("farPid")
            if (not isinstance(sock, str) or not sock or sock in target or type(far_pid) is not int
                    or far_pid <= 0 or entry.get("unimatrixRemote") != remote
                    or entry.get("unimatrixRosterPid") != pid or entry.get("unimatrixRosterProcStart") != birth):
                return {"ok": False, "error": "invalid or duplicate mirror destination"}
            if roster.claude_worker(entry, remote=True):
                continue
            target[sock] = entry

        for locator, route in list(self.mirror_routes.items()):
            if route.owner == generation and route.misrouted.is_set() and locator[1] in target:
                self._close_mirror_route(route)
                del self.mirror_routes[locator]
        added = {}
        try:
            for sock, entry in target.items():
                locator = remote, sock
                current = self.mirror_routes.get(locator)
                if current and current.owner == generation:
                    await self._ensure_mirror_listener(current)
                    continue
                if current and not roster.mirror_orphaned(current.entry):
                    raise ValueError("mirror route belongs to another live roster generation")
                bound = await self._bind_mirror_route(locator, generation, entry, key, tunnel)
                if bound is not None:
                    added[locator] = bound
            if self.draining:
                raise RuntimeError("router generation is draining")
            for route in added.values():
                route.reg.write()
        except (OSError, ValueError, RuntimeError) as exc:
            for route in added.values():
                self._close_mirror_route(route)
            return {"ok": False, "error": f"mirror takeover failed: {exc}"}

        for locator, route in list(self.mirror_routes.items()):
            if (route.owner == generation and locator[1] not in target) or locator in added:
                self._close_mirror_route(route)
                del self.mirror_routes[locator]
        self.mirror_routes.update(added)
        for sock, entry in target.items():
            locator = remote, sock
            held = self.mirror_routes.get(locator)
            if locator not in added and held is not None:
                self._refresh_mirror_route(held, entry, key, tunnel)
        self._observe_far_inventory(remote, generation, req.get("far_inventory"))
        return {"ok": True, "pid": os.getpid(), "procStart": self.owner_start,
                "routes": [sock for sock in target if (remote, sock) in self.mirror_routes]}

    REPULL_WAIT_SECONDS = 25.0
    REPULL_POLL_SECONDS = 0.25

    async def _repull_mirrors(self) -> dict:
        """Ask each live roster supervisor that owns a mirror route here to run one mirror pass now, and wait for each to acknowledge.

        {"ok": True, "repulled": <supervisors that acknowledged>, "asked": <supervisors asked>}. Never holds `mirror_lock`: the
        supervisor's own `sync-mirrors` takes it. A supervisor that does not answer within REPULL_WAIT_SECONDS is left to its next poll."""
        roster = _roster()
        owners = {route.owner[1:] for route in self.mirror_routes.values()
                  if isinstance(route.owner, tuple) and len(route.owner) == 3}
        asked = [(pid, birth) for pid, birth in sorted(owners, key=repr)
                 if roster._liveness().supervisor_live({"pid": pid, "procStart": birth})]
        for pid, birth in asked:
            try:
                await asyncio.to_thread(roster.request_repull, pid, birth)
            except OSError as exc:
                self.log("REPULL-REQUEST-FAILED", pid, type(exc).__name__, exc)
        deadline = time.monotonic() + self.REPULL_WAIT_SECONDS
        waiting = list(asked)
        while waiting and time.monotonic() < deadline:
            waiting = [(pid, birth) for pid, birth in waiting if await asyncio.to_thread(roster.repull_pending, pid, birth)]
            if waiting:
                await asyncio.sleep(self.REPULL_POLL_SECONDS)
        return {"ok": True, "asked": len(asked), "repulled": len(asked) - len(waiting)}

    def _shared_mirror_endpoint(self, locator, owner):
        return endpoint_path(f"shared-mirror:{locator!r}:{owner[1:]!r}", self.endpoint_dir)

    async def _bind_mirror_route(self, locator, owner, entry, key, tunnel) -> SimpleNamespace | None:
        """Bind one far-box mirror listener, or return None when the fd budget sheds it (a mirror may evict an idle face, which rebinds on demand)."""
        # A separate endpoint allows a candidate to bind while the legacy bridge is still serving.
        endpoint = self._shared_mirror_endpoint(locator, owner)
        fd_key = "mirror:" + endpoint
        if not await self._fd_admit("mirror", fd_key, ("face",), label=entry.get("name") or locator[1]):
            return None
        reg = Registration(entry.get("name") or locator[1], endpoint, self.sessions_dir,
                           owner_start=self.owner_start)
        tag = hashlib.sha256(endpoint.encode("utf-8")).hexdigest()[:16]
        reg.entry = os.path.join(self.sessions_dir, f"{reg.pid}.{tag}.json")
        route = SimpleNamespace(owner=owner, endpoint=endpoint, remote=locator[0], reg=reg, fd_key=fd_key,
                                restarted={}, misrouted=threading.Event(),
                                log=SimpleNamespace(write=lambda message: self.log("MIRROR", message.rstrip())),
                                deliver=lambda endpoint, data: deliver(endpoint, data, self.sessions_dir))
        self._refresh_mirror_route(route, entry, key, tunnel, publish=False)
        try:
            route.server = await start_private_server(lambda reader, writer: self._serve_mirror(route, reader, writer),
                                                     endpoint)
        except OSError as exc:
            self.fd_budget.release(fd_key)
            if exc.errno not in FD_EXHAUSTED_ERRNOS:
                raise
            self.fd_budget.alarm(exc)
            self.fd_budget.shed("mirror", entry.get("name") or locator[1])
            return None
        except BaseException:
            self.fd_budget.release(fd_key)
            raise
        if not _transport().is_pipe(endpoint):
            try:
                bound = os.lstat(endpoint)
                route.reg.data["unimatrixLocalSocketId"] = [bound.st_dev, bound.st_ino]
            except OSError:
                self._close_mirror_route(route, unregister=False)
                raise
        return route

    @staticmethod
    def _mirror_socket_id(endpoint):
        try:
            bound = os.lstat(endpoint)
        except FileNotFoundError:
            return None
        if not stat.S_ISSOCK(bound.st_mode):
            raise FileExistsError(f"shared mirror endpoint is not a socket: {endpoint}")
        return [bound.st_dev, bound.st_ino]

    async def _ensure_mirror_listener(self, route):
        self.fd_budget.touch(route.fd_key)
        if _transport().is_pipe(route.endpoint):
            return
        try:
            stamp = self._mirror_socket_id(route.endpoint)
            if stamp is not None:
                if stamp == route.reg.data.get("unimatrixLocalSocketId"):
                    return
                raise FileExistsError(f"shared mirror endpoint was replaced: {route.endpoint}")
        except FileExistsError:
            route.reg.remove()
            raise

        # invariant: a concurrent replacement wins the name; bind never unlinks an occupant.
        try:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        except OSError as exc:
            if exc.errno not in FD_EXHAUSTED_ERRNOS:
                raise
            self.fd_budget.alarm(exc)
            return
        server = None
        try:
            old = os.umask(0o177)
            try:
                sock.bind(route.endpoint)
            finally:
                os.umask(old)
            stamp = self._mirror_socket_id(route.endpoint)
            if stamp is None:
                raise FileNotFoundError(route.endpoint)
            server = await asyncio.start_unix_server(
                lambda reader, writer: self._serve_mirror(route, reader, writer), sock=sock, limit=FRAME_LIMIT)
            route.reg.data["unimatrixLocalSocketId"] = stamp
            route.reg.write()
        except BaseException:
            if server is None:
                sock.close()
            else:
                server.close()
            if stamp is not None:
                try:
                    if self._mirror_socket_id(route.endpoint) == stamp:
                        _unlink(route.endpoint)
                except FileExistsError:
                    pass
            raise
        route.server.close()
        route.server = server

    def _refresh_mirror_route(self, route, entry, key, tunnel, publish=True):
        roster = _roster()
        local = {field: route.reg.data[field] for field in ("pid", "procStart", "pidDomain", "messagingSocketPath")}
        data = {**entry, **local, "unimatrixSharedMirror": True}
        data.pop("unimatrixLocalSocketId", None)
        if "unimatrixLocalSocketId" in route.reg.data:
            data["unimatrixLocalSocketId"] = route.reg.data["unimatrixLocalSocketId"]
        data.pop("unimatrixRouterPid", None)
        data.pop("unimatrixRouterStart", None)
        if publish:
            try:
                registered = roster.read_session_json(route.reg.entry)
            except (OSError, ValueError):
                registered = None
            seen = roster.FAR_SEEN_FIELD
            refresh_age = roster.FAR_SEEN_MAX_AGE_SECONDS / 2
            fresh = roster._liveness().stamp_fresh
            if fresh(registered, seen, refresh_age) and fresh(data, seen, refresh_age):
                registered = {**registered, seen: data[seen]}
            if registered != data:
                roster.write_json_atomic(route.reg.entry, data)
            identity = ("farPid", "sessionId", "name", "unimatrixFarName", "box", roster.FAR_SOCKET_FIELD)
            if any(route.entry.get(field) != data.get(field) for field in identity):
                route.misrouted = threading.Event()
                route.restarted = {}
        route.reg.data = route.entry = data
        route.key, route.tunnel_remote = key, tunnel

    async def _serve_mirror(self, route, reader, writer) -> None:
        self.inflight += 1
        self.activity += 1
        fd_key = getattr(route, "fd_key", None)
        self.fd_budget.touch(fd_key)
        self.fd_active[fd_key] = self.fd_active.get(fd_key, 0) + 1
        try:
            try:
                raw = await reader.readexactly(FRAME_LIMIT + 1)
            except asyncio.IncompleteReadError as exc:
                raw = exc.partial
            if not raw.strip():
                return
            token = getattr(reader, "auth_token", None)
            if token is None and len(raw) <= FRAME_LIMIT:
                try:
                    lead = json.loads(raw.split(b"\n", 1)[0])
                except ValueError:
                    lead = None
                if isinstance(lead, dict) and lead.get("type") == "auth":
                    token = lead.get("token")
            if len(raw) > FRAME_LIMIT or not route.reg.accepts(token):
                verdict = {"ok": False, "error": "mirror authentication or frame size refused"}
            elif route.misrouted.is_set() or not _roster().entry_listed(route.entry):
                verdict = {"ok": False, "error": "mirror route is stale"}
            else:
                loop = asyncio.get_running_loop()
                custody = loop.create_future()
                bridge = _sibling("unimatrix-bridge.py", "unimatrix_bridge")

                def answer(verdict):
                    loop.call_soon_threadsafe(custody.set_result, verdict)

                # Freeze the selected destination while the roster refreshes this route.
                frozen = SimpleNamespace(**vars(route))
                frozen.notice_endpoint = self._notice_lookup(raw, frozen.entry)
                task = asyncio.create_task(asyncio.to_thread(bridge.relay_payload, raw, answer, frozen))
                self.tasks.add(task)
                task.add_done_callback(self.tasks.discard)
                done, _ = await asyncio.wait((custody, task), return_when=asyncio.FIRST_COMPLETED)
                verdict = custody.result() if custody in done else {"ok": False, "error": "mirror worker failed"}
            if verdict:
                writer.write((json.dumps(verdict) + "\n").encode("utf-8"))
                await writer.drain()
        except (OSError, ValueError):
            pass
        finally:
            writer.close()
            self.fd_active[fd_key] -= 1
            if not self.fd_active[fd_key]:
                del self.fd_active[fd_key]
            self.inflight -= 1

    def _close_mirror_route(self, route, unregister=True):
        if route.server is not None:
            owned = False
            if not _transport().is_pipe(route.endpoint):
                try:
                    stamp = self._mirror_socket_id(route.endpoint)
                    owned = stamp is not None and stamp == route.reg.data.get("unimatrixLocalSocketId")
                except FileExistsError:
                    pass
            route.server.close()
            if owned:
                _unlink(route.endpoint)
            route.server = None
        self.fd_budget.release(getattr(route, "fd_key", None))
        if unregister:
            route.reg.remove()

    def _expire_mirror_routes(self):
        roster = _roster()
        live = {}
        for locator, route in list(self.mirror_routes.items()):
            if route.owner not in live:
                live[route.owner] = not roster.mirror_orphaned(route.entry)
            if not live[route.owner] or roster.mirror_unbacked(route.entry):
                self._close_mirror_route(route)
                del self.mirror_routes[locator]

    def _local_face_name(self, name) -> str:
        """The `self.peers` key `name` addresses: `name` itself, or its stem when the suffix is this box's own id; "" otherwise.

        invariant: only the LOCAL box suffix is stripped; a far-box suffix or an unknown stem never maps to a peer."""
        if not isinstance(name, str) or not name:
            return ""
        if name in self.peers:
            return name
        stem, dot, label = name.rpartition(".")
        if dot and stem in self.peers and _contract().box_id(label) == _contract().local_box():
            return stem
        return ""

    def resolve_relay_target(self, name) -> dict:
        """Strict relay target for the live local session called `name`; the answer an inbound relay delivers by.

        {"ok": True, "endpoint", "name", "box"} for exactly one live session. Otherwise a refusal
        that is logged either way (RELAY-TARGET / RELAY-REFUSED); an unknown or ambiguous name is
        never mapped to another session or a default inbox.
        """
        if isinstance(name, str) and name in self.transport_servers and not self.draining:
            return {"ok": True, "endpoint": self.endpoint_of(name), "name": name, "box": _contract().local_box()}
        endpoint = self.resolve_sender(name) if isinstance(name, str) and name else ""
        if not endpoint:
            endpoint = self._released_origin_endpoint(name)
        face = self._local_face_name(name)
        if not endpoint and face:
            # resolve_sender skips the router's own faces (they are never a Claude reply target), but a
            # Codex/agy peer's inbox IS its face: an inbound relay delivers there, as a local send does.
            if self.peer_stale(face):
                self.last_refusal = STALE_CODEX_ERROR
            elif (self.faces.get(face) is not None and self.faces[face].poll() is None
                    and face not in self.dead_holders):
                endpoint = self.endpoint_of(face)
                self.last_resolved_row = (face, _contract().local_box())
        if not endpoint and not self.last_refusal and isinstance(name, str) and name not in self.peers:
            endpoint, ambiguous = self._resolve_self_name(name, self._session_rows())
            if ambiguous:
                self.log("RELAY-REFUSED", name, ambiguous)
                return {"ok": False, "error": ambiguous, "recorded": True}
        if not endpoint:
            reason = self.last_refusal or "no live session"
            self.log("RELAY-REFUSED", name, reason)
            error = (f"no unique live session named {name}: {reason}" if self.last_refusal
                     else f"no session is registered under the name {name}{self._did_you_mean(name, self._session_rows())}")
            return {"ok": False, "error": error, "recorded": True}
        row = self.last_resolved_row or (name, "")
        self.log("RELAY-TARGET", name, "->", row[0], row[1])
        return {"ok": True, "endpoint": endpoint, "name": row[0], "box": row[1]}

    def _session_rows(self, *, strict=False) -> list:
        """Every readable session entry in the registry, listed or not.

        One listing and one stat per file on every call; a file is read again when its stamp moved, or when it was
        last read within ROW_SETTLE_NS of its mtime. Each caller gets its own row copies."""
        rows = []
        try:
            files = os.listdir(self.sessions_dir)
        except OSError:
            if strict:
                raise
            return rows
        prior, parsed = getattr(self, "_parsed_rows", {}), {}
        abortable = self._scan_abortable.get()
        for f in files:
            if not f.endswith(".json"):
                continue
            if abortable and self.stop_requested.is_set():
                raise _ScanAborted()
            try:
                path = os.path.join(self.sessions_dir, f)
                st = os.stat(path)
                stamp = (st.st_ino, st.st_mtime_ns, st.st_size)
                hit = prior.get(path)
                if hit is None or hit[0] != stamp or not hit[2]:
                    # trap: a same-length rewrite inside one clock tick keeps the stamp, so a fresh file is not cached
                    settled = time.time_ns() - st.st_mtime_ns > ROW_SETTLE_NS
                    with open(path, encoding="utf-8") as stream:
                        hit = (stamp, json.load(stream), settled)
                row = hit[1]
                parsed[path] = hit
            except FileNotFoundError:
                continue
            except (OSError, ValueError):
                if strict:
                    raise
                continue
            if isinstance(row, dict):
                rows.append(dict(row))
        self._parsed_rows = parsed
        return self._minted_rows(rows, record=True)

    def _cycle_rows(self) -> list:
        """The discovery cycle's registry snapshot (row copies) inside the scan task, else a fresh `_session_rows()`."""
        snapshot = self._scan_rows.get()
        return [dict(row) for row in snapshot] if snapshot is not None else self._session_rows()

    async def _take_scan_rows(self) -> None:
        """Read the registry once for the rest of this cycle's phases; None when it cannot be read cleanly, so each
        phase reads for itself. Raises `_ScanAborted` when shutdown is requested mid-read."""
        self._scan_shape = self._registry_shape()
        try:
            rows = await asyncio.to_thread(self._session_rows, strict=True)
        except (OSError, ValueError):
            rows = None
        self._scan_rows.set(rows)

    async def _refresh_scan_rows(self) -> None:
        """Read the snapshot again when a phase spawned or retired a registration since it was taken, so no later
        phase acts on a row this cycle removed; does nothing outside the scan task or without a snapshot."""
        if self._scan_rows.get() is not None and self._registry_shape() != self._scan_shape:
            await self._take_scan_rows()

    def _registry_shape(self) -> tuple:
        """What this router has registered in the session registry; a change means the snapshot is out of date."""
        return (frozenset(self.faces), frozenset(self.transport_servers), frozenset(self.mirror_routes))

    def _minted_rows(self, rows, *, record=False) -> list:
        """`rows` with each retitled local Claude row presented under its minted `<repo>-<id>` name.

        The copy carries the harness name as `unimatrixTitle`, nameSource `derived` (so every later projection keeps
        the name), and `unimatrixProjectedAlias` when the minted name came from the memo. `record` first remembers
        each derived row's name so a later retitle maps back. invariant: the registry file's `name` is never written."""
        contract = _contract()
        roster = _roster()
        memo = (contract.record_minted(self.state_dir, [r for r in rows if not any(r.get(k) for k in _MIRROR_MARKERS)
                                                        and not roster.claude_worker(r)]) if record else None)
        if not any(_is_retitled_claude(r) for r in rows):
            return rows
        memo = contract.read_minted_memo(self.state_dir) if memo is None else memo
        out = []
        for row in rows:
            if _is_retitled_claude(row) and not roster.claude_worker(row):
                minted = contract.minted_name(row, memo)
                if minted and minted != row.get("name"):
                    projected = contract.minted_name(row)
                    row = {**row, "name": minted, "unimatrixTitle": row.get("name"), "nameSource": "derived",
                           **({"unimatrixProjectedAlias": projected} if projected and projected != minted else {})}
            out.append(row)
        return out

    def _released_origin_endpoint(self, name, *, rows=None) -> str:
        """Endpoint of the live session a released transport face carried, else "".

        invariant: the saved binding pins the origin by session id, so a same-named session with another id never matches."""
        binding = self.transport_origins.get(name) if isinstance(name, str) else None
        if not isinstance(binding, dict) or name in self.transport_sources:
            return ""
        return self._pinned_endpoint(binding.get("source"), binding.get("source_id"), rows=rows)

    def _pinned_endpoint(self, name, identity, *, rows=None, by_target=False) -> str:
        """Endpoint of the live session called `name` whose session id `identity` carries, else "".

        `by_target` matches a row on its `target` before its `sessionId`, as a transport identity is minted."""
        if not (isinstance(name, str) and name and identity and len(identity) > 2 and identity[2]):
            return ""
        pinned = [r for r in (self._session_rows() if rows is None else rows)
                  if ((by_target and r.get("target")) or r.get("sessionId")) == identity[2]]
        if not pinned:
            return ""
        return self.resolve_sender(name, rows=pinned)

    def _notice_lookup(self, raw, entry) -> Callable[[str], str]:
        """For a mirror frame `raw`, a lookup from its `from` endpoint to the endpoint its sender notice belongs at.

        invariant: face bindings are captured now, while the frame is served, because a saved origin can be evicted
        before the far leg ends. A `from` that is no transport face is returned unchanged. A face answers the end of
        its binding that is not the session mirrored by `entry`, and "" when that end is not exactly one or does not
        resolve: a notice never goes to a guessed session."""
        senders = set()
        for line in raw.split(b"\n"):
            try:
                sender = json.loads(line).get("from")
            except (ValueError, AttributeError):
                continue
            if isinstance(sender, str):
                senders.add(sender.removeprefix("uds:"))
        faces = {}
        for name in {*self.transport_sources, *self.transport_origins, *self.transport_released}:
            endpoint = self.endpoint_of(name)
            if endpoint in senders:
                binding = self.transport_origins.get(name)
                faces[endpoint] = dict(binding) if isinstance(binding, dict) else {}
        mirrored = {entry.get("target"), entry.get("sessionId")} - {None, ""}

        def lookup(endpoint) -> str:
            binding = faces.get(endpoint)
            if binding is None:
                return endpoint
            ends = [(binding.get(end), binding.get(end + "_id")) for end in ("source", "destination")]
            far = [bool(identity and len(identity) > 2 and identity[2] in mirrored) for _, identity in ends]
            if far.count(True) != 1:
                return ""
            return self._pinned_endpoint(*ends[far.index(False)], by_target=True)

        return lookup

    def _did_you_mean(self, name, rows, *, names=None) -> str:
        """`; did you mean <name>` when exactly one near-miss of `name` among `names` (default: the `rows` names) is
        one a send would take now, else ''."""
        if not isinstance(name, str) or not name:
            return ""
        try:
            addressing = _core_module("addressing")
            near = addressing.near_misses(name, [r.get("name") for r in rows] if names is None else names)
            return addressing.did_you_mean(name, [c for c in near if self._send_accepts(c, rows)])
        except Exception as exc:  # noqa: BLE001 - a hint never turns a miss into a fault
            self.log("NEAR-MISS-FAILED", name, type(exc).__name__, exc)
            return ""

    def _send_accepts(self, name, rows) -> bool:
        """True when a send to `name` would be taken now. Never hints; the resolver state is left as it was."""
        if name in self.peers:
            return not self._peer_inbox_dead(name)
        if name in self.pending_legs:
            return True
        if name in self.transport_sources:
            return bool(self.transport_sources[name]) or isinstance(self.transport_origins.get(name), dict)
        saved =(self.last_refusal, self.last_resolved_far, self.last_resolved_row, self.last_transport_identity)
        try:
            return bool(self._send_endpoint(name, rows)[0])
        finally:
            (self.last_refusal, self.last_resolved_far, self.last_resolved_row, self.last_transport_identity) = saved

    def resolve_send_target(self, name, *, rows=None) -> dict:
        """{"ok": True, "endpoint", "name", "box"} when `name` is a session the roster listing shows, else
        {"ok": False, "error"} naming it. A ghost or unknown name never reaches a bridge."""
        rows = self._session_rows() if rows is None else self._minted_rows(rows)
        endpoint, ambiguous = self._send_endpoint(name, rows)
        if ambiguous:
            self.last_resolved_far, self.last_resolved_row = False, None
            return {"ok": False, "error": ambiguous}
        if not endpoint:
            self.last_resolved_far, self.last_resolved_row = False, None
            if self.last_refusal:
                return {"ok": False, "error": f"no unique live session named {name}" + self._refusal_suffix()}
            return {"ok": False, "error": f"no session is registered under the name {name}{self._did_you_mean(name, rows)}",
                    "miss": True}
        row = self.last_resolved_row or (name, "")
        return {"ok": True, "endpoint": endpoint, "name": row[0], "box": row[1]}

    def _send_endpoint(self, name, rows) -> tuple:
        """(endpoint, "") for the listed session `name` addresses, ("", "") for none, ("", error) for an ambiguous
        self-name; `last_refusal` says why a known name was refused."""
        endpoint = self._resolve_addressed(name, rows) if isinstance(name, str) and name else ""
        if not endpoint:
            endpoint = self._released_origin_endpoint(name, rows=rows)
        if endpoint:
            held = [r for r in rows if r.get("messagingSocketPath") == endpoint]
            if not any(_roster().listed_row(r, rows) for r in held):
                endpoint = ""
                self.last_refusal = "not in the live listing"
        if not endpoint and not self.last_refusal:
            endpoint, ambiguous = self._resolve_self_name(name, rows)
            if ambiguous:
                return "", ambiguous
        if not endpoint and not self.last_refusal and isinstance(name, str):
            endpoint = self._recent_sender_endpoint(name)
        return endpoint, ""

    SID_ADDRESS_PREFIX = "sid:"

    def _resolve_addressed(self, name, rows) -> str:
        """The endpoint `name` addresses: a plain name, `sid:<session id>` (what `--sid` sends), or the `<name>@<endpoint>` form an ambiguity error lists.

        A pinned form narrows `rows` to one session id or one endpoint before the ordinary name resolution runs, so it
        selects among live carriers and never reaches a row the plain name would refuse. Several distinct endpoints
        under one `sid:` leave `last_refusal` set and return ''."""
        pinned, names = None, [name]
        if name.startswith(self.SID_ADDRESS_PREFIX):
            sid = name[len(self.SID_ADDRESS_PREFIX):]
            pinned = [r for r in rows if sid and sid in (r.get("sessionId"), r.get("target"))]
            names = list(dict.fromkeys(r["name"] for r in pinned if isinstance(r.get("name"), str)))
        elif "@" in name:
            left, _, endpoint = name.rpartition("@")
            pinned = [r for r in rows if left and r.get("messagingSocketPath") == endpoint]
            names = [left]
        if pinned is None:
            return self.resolve_sender(name, rows=rows)
        hits = {}
        for candidate in names:
            endpoint = self.resolve_sender(candidate, rows=pinned)
            if endpoint:
                hits.setdefault(endpoint, candidate)
        if len(hits) > 1:
            self.last_refusal = f"ambiguous: {len(hits)} live sessions carry {name}: " + ", ".join(sorted(hits))
            return ""
        if hits:
            endpoint, candidate = next(iter(hits.items()))
            return self.resolve_sender(candidate, rows=pinned)
        self.last_refusal = ""
        return ""

    def stamp_address(self, name, far, *, rows=None) -> str:
        """The `from=` address a receiver is handed for the roster session `name`: "" when `name` is empty.

        A far receiver gets the roster's labelled spelling of this box. A receiver on this box gets the first of
        `name` and the labelled spelling that `resolve_sender` resolves, so a reply to it reaches the sender."""
        if not name:
            return ""
        labelled = far_session_name(name)
        if far:
            return labelled
        saved = (self.last_refusal, self.last_resolved_far, self.last_resolved_row, self.last_transport_identity)
        try:
            return next((c for c in (name, labelled) if self.resolve_sender(c, rows=rows)), labelled)
        finally:
            (self.last_refusal, self.last_resolved_far, self.last_resolved_row, self.last_transport_identity) = saved

    SELF_NAME_PREFIX_MIN = 8

    def _resolve_self_name(self, name, rows) -> tuple:
        """(endpoint, "") for the one live row a Codex self-reported name or unambiguous prefix addresses; ("", "") when none does.

        A name whose repo component exceeds the engine's cap matches the capped registered name first; a prefix is
        tried only when that finds nothing. Several distinct sessions answer ("", "<ambiguous error listing them>").
        """
        if not isinstance(name, str) or len(name) < self.SELF_NAME_PREFIX_MIN:
            return "", ""
        contract = _contract()
        capped = contract.capped_codex_name(name)
        addresses = []
        for row in rows:
            for addr in (*contract.mirror_addresses(row), *contract.projected_addresses(row), *_box_id_aliases(row),
                         *_projection_alias(row)):
                if isinstance(addr, str) and addr and addr not in addresses and addr not in self.peers:
                    addresses.append(addr)
        tiers = []
        if capped != name:
            tiers.append([a for a in addresses if a == capped or a.startswith(capped + ".")])
        tiers.append([a for a in addresses if a != name
                      and any(a.startswith(stem) and a[len(stem):len(stem) + 1] in ("-", ".") for stem in (name, capped))])
        for tier in tiers:
            hits = {}
            for addr in tier:
                endpoint = self.resolve_sender(addr, rows=rows)
                if endpoint:
                    resolved = self.last_resolved_row or (addr, "")
                    hits.setdefault(resolved, (endpoint, self.last_resolved_far))
            if len(hits) > 1:
                return "", (f"ambiguous: {len(hits)} live sessions match {name}: "
                            + ", ".join(sorted(f"{row[0]}" for row in hits)))
            if hits:
                (resolved, (endpoint, far)), = hits.items()
                self.last_resolved_row, self.last_resolved_far = resolved, far
                self.last_refusal = ""
                return endpoint, ""
        self.last_refusal, self.last_resolved_far, self.last_resolved_row = "", False, None
        return "", ""

    def _refusal_suffix(self):
        return f" ({self.last_refusal})" if self.last_refusal else ""

    def relay_route(self, endpoint, to):
        """(endpoint, error): where a frame for the session at `endpoint` may be written on this box.

        A pipe address is never opened off Windows; the frame goes to a live local mirror row carrying
        the same far session id (its bridge relays by session id), else the send is refused."""
        if not _off_windows() or not _transport().is_pipe(endpoint):
            return endpoint, ""
        rows = []
        try:
            for f in os.listdir(self.sessions_dir):
                if f.endswith(".json"):
                    with open(os.path.join(self.sessions_dir, f), encoding="utf-8") as fh:
                        rows.append(json.load(fh))
        except (OSError, ValueError):
            pass
        rows = [r for r in rows if isinstance(r, dict)]
        sid = next((r.get("sessionId") for r in rows if r.get("messagingSocketPath") == endpoint), None)
        for r in rows:
            ep, pid = r.get("messagingSocketPath"), r.get("pid")
            if (sid and r.get("sessionId") == sid and r.get("unimatrixRemote") and ep and not _transport().is_pipe(ep)
                    and isinstance(pid, int) and _roster().pid_alive(pid)):
                return ep, ""
        return "", f"{to} is a Windows pipe endpoint and this box has no relay route to it"

    def _session_route_bound(self, name, as_target) -> bool:
        """True when `name` is a live roster session, and bound to `as_target` when the caller names one."""
        if not self.resolve_sender(name):
            return False
        if not as_target:
            return True
        rows = [r for r in self._session_rows() if r.get("name") == name]
        return any(as_target in (r.get("sessionId"), r.get("target")) for r in rows)

    def _reply_name(self, sender, as_target, rows) -> str:
        """The registered roster name a reply to `sender` reaches, or '' when none does.

        A transport face aliases to the live session it carries; a peer or live roster session is its own
        name; else the one live roster session bound to `as_target`. Leaves the `last_*` resolver state as found."""
        before = (self.last_refusal, self.last_resolved_far, self.last_resolved_row, self.last_transport_identity)
        try:
            if isinstance(sender, str) and sender:
                if sender in self.transport_sources or sender in self.transport_origins:
                    origin = self.transport_origins.get(sender) or self.transport_sources.get(sender)
                    if isinstance(origin, dict):
                        origin = origin.get("source") if origin.get("source_id") else ""
                    if isinstance(origin, str) and origin and (
                            origin in self.peers or self.resolve_sender(origin, rows=rows)):
                        return origin
                    return ""
                if sender in self.peers or self.resolve_sender(sender, rows=rows):
                    return sender
            if isinstance(as_target, str) and as_target:
                bound = {n for n, p in self.peers.items() if p.get("target") == as_target}
                bound |= {r["name"] for r in rows if isinstance(r.get("name"), str) and r["name"]
                          and as_target in (r.get("sessionId"), r.get("target"))
                          and self.resolve_sender(r["name"], rows=rows)}
                if len(bound) == 1:
                    return next(iter(bound))
            return ""
        finally:
            (self.last_refusal, self.last_resolved_far,
             self.last_resolved_row, self.last_transport_identity) = before

    def _unsendable_source(self, source, bound_target, rows) -> str:
        """Refusal text when no live registered session owns `source`, else ''; a listed peer (a dead holder included) sends."""
        if source in self.peers or self._reply_name(source, bound_target, rows):
            return ""
        if any(r.get("name") == source for r in rows):
            return f"{source} has no live process; not sent"
        return f"{source} is not a registered session, so a reply to it could not be delivered; not sent"

    def _sender_route(self, source, rows) -> tuple:
        """(route name, repo) of the roster session `source` in the `rows` snapshot, or ("", "") when it is no live roster session."""
        if not isinstance(source, str) or not source or not self.resolve_sender(source, rows=rows):
            return "", ""
        held = next((r for r in rows if r.get("name") == source), {})
        cwd = held.get("cwd") or self.peers.get(source, {}).get("cwd") or ""
        return source, (held.get("repo") or (Path(str(cwd)).name if cwd else ""))

    def _roll_call_party_refusal(self, req) -> str:
        """Refusal text unless `req` is a send as `roll-call-<roll_call_id>` for a roll call still open on this box, else ''.

        Reads the record lazily, per send; a roll call is open until its latest deadline. Carries no session binding."""
        rid, name = req.get("roll_call_id"), req.get("as")
        if not isinstance(rid, str) or not rid:
            return "a roll-call sender requires roll_call_id"
        if name != ROLL_CALL_PARTY_PREFIX + rid:
            return f"roll_call_id {rid!r} requires the sender {ROLL_CALL_PARTY_PREFIX + rid}"
        if req.get("engine_notice") is True or any(
                key in req for key in ("as_target", "as_session", "as_session_explicit")):
            return "a roll-call sender carries no engine-notice flag or session binding"
        try:
            invoke = _sibling("lib/cc_invoke.py", "unimatrix_cc_invoke")
            root = invoke.resolve_engine_root(__file__)
        except Exception as exc:  # noqa: BLE001 - no resolvable engine is refused, never trusted
            return f"roll call {rid} cannot be verified: no engine root ({type(exc).__name__})"
        if not root or not os.path.isdir(os.path.join(root, "coordinator_core")):
            return f"roll call {rid} cannot be verified: coordinator_core is not under the resolved engine root"
        invoke.place_engine_root_on_path(root)
        try:
            from coordinator_core.group_em import roll_call
            record = roll_call.load_record(rid)
        except Exception as exc:  # noqa: BLE001 - an unreadable record is refused, never trusted
            return f"roll call {rid} cannot be verified: {type(exc).__name__}"
        if not isinstance(record, dict):
            return f"roll call {rid} is not open on this box"
        deadlines = [record.get("deadline"), *(record.get("deadlines") or {}).values()]             if isinstance(record.get("deadlines"), dict) else [record.get("deadline")]
        finals = [d for d in deadlines if isinstance(d, (int, float)) and not isinstance(d, bool)]
        if not finals or time.time() >= max(finals):
            return f"roll call {rid} is closed"
        return ""

    async def _transport_send_to_session(self, source, to, text, *, bound_target=None, engine_notice=False,
                                         return_party=False) -> dict:
        unbound = engine_notice or return_party
        rows = self._caller_rows.get()
        self._caller_rows.set(None)  # consumed: a later send or a task spawned here reads afresh
        rows = self._session_rows() if rows is None else rows
        target = self.resolve_send_target(to, rows=rows)
        resolved_to = ""
        if not target.get("endpoint") and target.get("miss") is True:
            resolved_to, refusal = await self._fold_send_miss(source, to)
            if refusal is not None:
                return refusal
            if resolved_to:
                to = resolved_to
                target = self.resolve_send_target(to, rows=rows)
        endpoint = target.get("endpoint", "")
        if not endpoint:
            self.log("RELAY-REFUSED", to, self.last_refusal or "no live session")
            return {**target, "peers": sorted(self.peers)}
        far, reached = self.last_resolved_far, self.last_resolved_row
        session_id = self._session_id_at(rows, endpoint)
        endpoint, refusal = self.relay_route(endpoint, to)
        if refusal:
            return {"ok": False, "error": refusal}
        bare_cli = source == "cli" and not bound_target and not any(r.get("name") == "cli" for r in rows)
        refused = "" if unbound or bare_cli else self._unsendable_source(source, bound_target, rows)
        if refused:
            return {"ok": False, "error": refused}
        transport = None
        try:
            # Engine notices use an unbound face so a same-named roster row cannot receive replies.
            origin = "" if unbound else source
            if self.transport_sources and not self.draining and not self.transport_lock.locked():
                binding = self._transport_binding(origin, to, rows)
                transport = self._existing_transport(binding)
                if transport not in self.transport_servers:
                    transport = None
            if transport is None:
                token = self._send_rows.set(rows)
                try:
                    transport = await self._transport_face(origin, to)
                finally:
                    self._send_rows.reset(token)
            self._transport_started(transport)
            face_reg = self.transport_servers.get(transport, (None, None))[1]
            content = text if unbound else f"[{source} via Unimatrix transport] {text}"
            if not unbound and self._daemon_addressed_identity(source):
                content += f"\n[reply to this Codex at its listed address: unimatrix-send --to {source}]"
            box = _contract().local_box()
            route, repo = ("", "") if unbound else self._sender_route(source, rows)
            stamped = source if unbound else (far_session_name(route) if far else route) or transport
            frame = _sender_role().escape_frame(
                _contract().build_frame(self.endpoint_of(transport), stamped, content, from_box=box,
                                        from_repo=repo if route else None))
            # A sender with no registered session has no `<source>.<box>` row anywhere; the face is the
            # only addressable identity carrying this frame, so a reply goes to it, not to a ghost.
            peer = self.peers.get(source, {})
            registered = (bound_target and peer.get("target") == bound_target
                          and self._registered_codex_binding(peer) is not None)
            before = (self.last_refusal, self.last_resolved_far, self.last_resolved_row, self.last_transport_identity)
            named = not unbound and (registered or self.resolve_sender(source, rows=rows))
            if not far:  # resolve_sender's last answer belongs to the far path; a local send must not clobber it
                (self.last_refusal, self.last_resolved_far,
                 self.last_resolved_row, self.last_transport_identity) = before
            if far:
                frame = routable_from(frame, self.stamp_address(source, True) if named else transport)
            elif named:
                frame = routable_from(frame, self.stamp_address(source, False, rows=rows))  # frame["from"] stays the face
            frame = _contract().stamp(frame, transport, "transport", origin, os.getpid(), from_box=box)
            endpoint = await self._deliver_to_session(transport, to, endpoint, frame, session_id)
        except Exception as exc:
            return {"ok": False, "error": f"transport delivery to {to} failed: {exc}"}
        finally:
            if transport is not None:
                self._transport_done(transport)
        self.log("SENT-TRANSPORT", source, "->", to, frame["msg_id"], "face", transport, "endpoint", endpoint)
        entry_error = getattr(face_reg, "entry_error", None)
        return {"ok": True, "msg_id": frame["msg_id"], "sender": transport, "written": True,
                **({"sender_unregistered": f"the registry entry of sender face {transport} could not be written, "
                                           f"so a reply may not reach it: {entry_error}"} if entry_error else {}),
                **({"resolved_to": resolved_to} if resolved_to else {}), **_receipt(reached, frame, far)}

    def _is_face_target(self, transport, sender, sender_endpoint):
        """True when the frame comes from the session the face was opened to reach."""
        target = self.transport_targets.get(transport)
        target_endpoint = self.resolve_sender(target) if target else ""
        return bool(target_endpoint and sender_endpoint == target_endpoint) if sender_endpoint else sender == target

    def _holds_receiver(self, session_name, receiver):
        """True when the session called `session_name` is `receiver` by name or role.

        A slot-admission receiver resolves by role to the roster's group-em session on any box."""
        wanted = SLOT_ROLE if receiver in SLOT_RECEIVERS else receiver
        return _contract().holds_receiver(session_name, wanted)

    async def handle_transport_inbound(self, transport, frame) -> None:
        """Bridge both reply directions without pretending to be either endpoint's vendor."""
        source = self.transport_sources.get(transport)
        if not source:
            self.log("NO-TRANSPORT-RETURN", transport)
            return
        sender_endpoint, sender, body = _contract().parse_inbound(frame)
        if is_ack(body):
            return
        if hop_count(body) >= TRANSPORT_HOP_LIMIT:
            self.log("TRANSPORT-LOOP-DROPPED", transport, sender, hop_count(body))
            return
        source_endpoint = self.resolve_sender(source)
        binding = self.transport_origins.get(transport)
        if isinstance(binding, dict) and (not source_endpoint or self.last_transport_identity != binding["source_id"]):
            self.log("TRANSPORT-ORIGIN-CHANGED", transport)
            return
        from_source = bool(source_endpoint and sender_endpoint == source_endpoint) if sender_endpoint else sender == source
        if isinstance(binding, dict) and not from_source:
            target = binding["destination"]
            target_endpoint = self.resolve_sender(target)
            if (not target_endpoint or self.last_transport_identity != binding["destination_id"]
                    or (sender_endpoint != target_endpoint if sender_endpoint else sender != target)):
                self.log("TRANSPORT-SENDER-CHANGED", transport)
                return
        destination = self.transport_targets[transport] if from_source else source
        endpoint = self.resolve_sender(destination)
        if isinstance(binding, dict):
            expected = binding["destination_id" if from_source else "source_id"]
            if not expected or self.last_transport_identity != expected:
                self.log("TRANSPORT-RECIPIENT-CHANGED", transport)
                return
        resolved_row = self.last_resolved_row
        reflected = (endpoint == sender_endpoint if self._session_at(sender_endpoint)
                     else destination == sender)
        if reflected or destination in hop_chain(body):
            self.log("TRANSPORT-LOOP-DROPPED", transport, sender, "self" if reflected else "chain")
            return
        if not endpoint:
            self.log("NO-TRANSPORT-RETURN", transport)
            return
        receiver = _contract().intended_receiver(frame)
        if not from_source and not receiver and not self._is_face_target(transport, sender, sender_endpoint):
            self.log("TRANSPORT-RECEIVER-REFUSED", transport, sender, "->", destination, "names no intended receiver")
            return
        if self._seen_direct_reply(body, endpoint, destination):
            self.log("TRANSPORT-REPLY-ALREADY-DELIVERED", transport, sender, "->", destination)
            return
        receiver = receiver or destination
        held = resolved_row[0] if resolved_row else destination
        if not self._holds_receiver(held, receiver):
            self.log("TRANSPORT-RECEIVER-REFUSED", transport, sender, "->", held, "intended", receiver)
            return
        box = _contract().local_box()
        outgoing = _sender_role().escape_frame(_contract().build_frame(
            self.endpoint_of(transport), transport, f"[forwarded message from {sender}] {body}", from_box=box,
            to_name=receiver))
        at_face = bool(sender_endpoint) and (from_source or self._is_face_target(transport, sender, sender_endpoint))
        attested_endpoint = sender_endpoint if at_face else ""
        verdict = relayed_role(sender, attested_endpoint, self._session_rows(), box)
        if verdict:
            outgoing = _sender_role().annotate(outgoing, verdict)
        outgoing = _contract().stamp(outgoing, transport, "transport", source, os.getpid(), from_box=box)
        try:
            await self._deliver_as_peer(transport, endpoint, outgoing)
        except Exception as exc:
            self.log("TRANSPORT-RETURN-FAILED", transport, type(exc).__name__)
            return
        self.log("TRANSPORT-RETURNED", transport, sender, "->", receiver, "endpoint", endpoint)

    def _note_direct_reply(self, text, *addresses) -> None:
        """Remember a `[reply]` text delivered straight to these addresses, so its transport copy is dropped once."""
        text = text.strip()
        for address in addresses:
            self.direct_replies.pop((address, text), None)
            self.direct_replies[(address, text)] = None
        while len(self.direct_replies) > MAX_DIRECT_REPLIES:
            del self.direct_replies[next(iter(self.direct_replies))]

    def _seen_direct_reply(self, body, *addresses) -> bool:
        """True (consuming the note) when `body` is a reply already delivered directly to one of `addresses`."""
        if not body.lstrip().lower().startswith("[reply]"):
            return False
        hit = False
        for address in addresses:
            hit = self.direct_replies.pop((address, body.strip()), 0) is None or hit
        return hit

    async def _deliver_as_peer(self, peer, endpoint, frame) -> None:
        """Send through the registered face so the OS client PID matches frame.from."""
        face = self.endpoint_of(peer)
        await self._fd_rebind(peer)
        if peer in self.transport_servers or isinstance(self.faces.get(peer), HostedFace):
            if frame.get("from") != f"uds:{face}":
                raise ValueError("outbound frame must originate from this face")
            await asyncio.to_thread(deliver, endpoint, _wire_frame(frame) + b"\n", self.sessions_dir)
            return
        try:
            response = await asyncio.to_thread(request_line, face,
                {"op": "deliver", "endpoint": endpoint, "frame": frame}, 15,
                _roster().authenticated_data(face, b"", self.sessions_dir))
        except (FileNotFoundError, ConnectionRefusedError) as exc:
            exc.own_face = face  # the sender's face is missing, not the target
            raise
        if not response.get("ok"):
            raise (FileNotFoundError if response.get("endpoint_missing") else OSError)(
                response.get("error", "face hand-off failed"))

    @staticmethod
    def _session_id_at(rows, endpoint) -> str:
        """The one session id the `rows` holding `endpoint` carry, else ""."""
        found = {r.get("target") or r.get("sessionId") for r in rows if r.get("messagingSocketPath") == endpoint}
        found.discard(None)
        return found.pop() if len(found) == 1 else ""

    async def _deliver_to_session(self, peer, to, endpoint, frame, session_id) -> str:
        """Write `frame` to the session `to` at `endpoint` and return the endpoint written.

        A missing or refusing target is resolved again and tried once more, only at a different endpoint that the
        same `session_id` holds; no other error is retried, since the frame may have been written."""
        try:
            await self._deliver_as_peer(peer, endpoint, frame)
            return endpoint
        except (FileNotFoundError, ConnectionRefusedError) as exc:
            if getattr(exc, "own_face", None):
                raise OSError(f"sender face {exc.own_face} is missing: {exc}") from exc
            missing = exc
        if not session_id:
            raise OSError(f"no live endpoint for {to} at {endpoint}: {missing}") from missing
        saved = (self.last_refusal, self.last_resolved_far, self.last_resolved_row, self.last_transport_identity)
        try:
            rows = self._session_rows()
            found = self.resolve_send_target(to, rows=rows).get("endpoint", "")
        finally:
            (self.last_refusal, self.last_resolved_far,
             self.last_resolved_row, self.last_transport_identity) = saved
        fresh, refusal = "", ""
        if found and self._session_id_at(rows, found) == session_id:
            fresh, refusal = self.relay_route(found, to)
        if not fresh or fresh == endpoint:
            raise OSError(f"no live endpoint for {to} at {endpoint}: {refusal or missing}") from missing
        try:
            await self._deliver_as_peer(peer, fresh, frame)
        except (FileNotFoundError, ConnectionRefusedError) as exc:
            raise OSError(f"no live endpoint for {to} at {fresh}: {exc}") from exc
        self.log("SEND-RE-RESOLVED", peer, "->", to, frame["msg_id"], "from", endpoint, "to", fresh)
        return fresh

    async def _peer_send_to_session(self, peer, to, text) -> dict:
        """A peer's own addressed send to a Claude session `to`; marks the peer's open turn as answered."""
        target = self.resolve_send_target(to)
        resolved_to = ""
        if not target.get("endpoint") and target.get("miss") is True:
            resolved_to, refusal = await self._fold_send_miss(peer, to)
            if refusal is not None:
                return refusal
            if resolved_to:
                to = resolved_to
                target = self.resolve_send_target(to)
        ep = target.get("endpoint", "")
        if not ep:
            self.log("RELAY-REFUSED", to, self.last_refusal or "no live session")
            return {**target, "peers": sorted(self.peers)}
        far, reached = self.last_resolved_far, self.last_resolved_row
        session_id = self._session_id_at(self._session_rows(), ep)
        ep, refusal = self.relay_route(ep, to)
        if refusal:
            return {"ok": False, "error": refusal}
        p = self.peers[peer]
        await self._fd_rebind(peer)
        if peer in self.fd_unbound and peer not in self.faces and peer not in self.transport_servers:
            self.log("REPLY-ADDRESS-UNBOUND", peer, "->", to)
            return {"ok": False, "error": (f"{peer} has no listener bound for its reply address (listener fd budget "
                                           f"is full); reply by name: unimatrix-send --to {peer}")}
        box = _contract().local_box()
        frame = _sender_role().escape_frame(
            _contract().build_frame(self.endpoint_of(peer), peer, _contract().label(peer, text), from_box=box))
        frame = routable_from(frame, self.stamp_address(peer, far))  # local senders too; frame["from"] stays the face
        frame = _contract().stamp(frame, peer, p["vendor"], p["target"], os.getpid(), from_box=box)
        try:
            await self._deliver_to_session(peer, to, ep, frame, session_id)
        except Exception as e:
            self.log("POST-FAILED", peer, "->", to, type(e).__name__, e)
            return {"ok": False, "error": f"delivery to {to} failed: {e}"}
        for turn_set in self.addressed.get(peer, ()):
            turn_set.add(to)
        self.log("SENT", peer, "->", to, frame["msg_id"])
        await asyncio.to_thread(self._journal_sent, peer, to, frame["msg_id"])
        return {"ok": True, "msg_id": frame["msg_id"], "written": True,
                **({"resolved_to": resolved_to} if resolved_to else {}), **_receipt(reached, frame, far)}

    def _journal_sent(self, peer, to, msg_id) -> None:
        """Append the router's SENT as an `observed: handed` row of the deliveries journal; never raises.

        invariant: `--status` reads the router log only over its tail window, which a busy router rolls past within an
        hour, so a SENT the log alone holds reads `unknown` later; the journal row keeps it `handed`."""
        try:
            status = _core_module("message_status")
            _core_module("journal").append(status.deliveries_path(), {
                "side": "router-sent", "at": time.time(), "ok": True, "observed": "handed",
                "msg_id": msg_id, "from": peer, "target": to})
        except Exception as e:
            self.log("OUTCOME-JOURNAL-FAILED", peer, "sent", type(e).__name__, e)

    @staticmethod
    def _external_codex_local_verdict(entry) -> tuple:
        """Pure (no DB) gate: (True, verdict) when decided, else (False, local Codex thread UUID) awaiting its metadata row."""
        roster = _roster()
        if roster.session_identity(entry).get('vendor') != 'codex':
            return True, not roster.claude_worker(entry)
        remote_fields = ('unimatrixRemote', 'macSocketPath', 'unimatrixMirror')
        if any(entry.get(key) for key in remote_fields):
            remote, far_socket, box = (entry.get('unimatrixRemote'), entry.get('macSocketPath'), entry.get('box'))
            pid, far_pid = entry.get('pid'), entry.get('farPid')
            if not (isinstance(remote, str) and remote.strip() and isinstance(far_socket, str) and far_socket
                    and isinstance(box, str) and box.strip() and _contract().box_id(box) != _contract().local_box()
                    and type(pid) is int and pid > 0 and type(far_pid) is int and far_pid > 0):
                return True, False
            try:
                return True, (roster.pid_alive(pid) and entry.get('procStart') is not None
                              and entry['procStart'] == roster.proc_start(pid)
                              and entry.get('pidDomain') == roster.pid_domain())
            except (OSError, ValueError, TypeError):
                return True, False
        target, session_id = entry.get('target'), entry.get('session_id')
        if target is not None and session_id is not None and target != session_id:
            return True, False
        target = target if target is not None else session_id
        if not isinstance(target, str) or not re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', target):
            return True, False
        return False, target

    def external_codex_sendable(self, entry, metadata=None) -> bool:
        """Gate resolved roster identity, never infer native UUID from a face/name/PID.

        Remote mirrors carry a live local bridge generation plus explicit far
        socket/box fields. Their native source belongs to that box, not our DB.
        `metadata` is a caller-local codex_thread_metadata mapping for a batched snapshot; None looks the target up alone.
        """
        decided, value = Router._external_codex_local_verdict(entry)
        if decided:
            return value
        if metadata is None:
            metadata = codex_thread_metadata(self.codex_home, [value])
        return codex_is_sendable_root(metadata.get(value, {}))

    def codex_subagent_root(self, ident):
        """None when `ident` is not a known Codex sub-agent; else its sendable root thread id, or "" if unresolvable."""
        if not isinstance(ident, str) or not re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', ident):
            return None  # a session name is no thread id: skip the sqlite read and rollout scan
        from functools import lru_cache
        rollouts = []

        @lru_cache(maxsize=9)
        def lookup(thread):
            row = codex_thread_metadata(self.codex_home, [thread]).get(thread) or {}
            if not row or (codex_is_subagent(row) and not codex_parent_id(row)):
                extra = codex_rollout_identity(self.codex_home, thread, rollouts)
                if not row or codex_parent_id(extra):
                    row = {**row, **extra}
            return row
        if not codex_is_subagent(lookup(ident)):
            return None
        return codex_root_parent(ident, lookup) or ""

    def shell_sender(self, session_id) -> str:
        """Return the unique live local session name bound to a shell's native session ID."""
        return self.shell_sender_binding(session_id)[0]

    def shell_sender_binding(self, session_id) -> tuple[str, str]:
        """`(name, "")` for the one live local session owning a shell's native session ID, else `("", refusal)`.

        Several rows of one session bind when exactly one name resolves back to its own endpoint; the
        refusal names the candidate sessions and the corrective step."""
        matches, live_names = set(), set()
        for row in self._session_rows():
            if (not _liveness().entry_live(row) or row.get("unimatrixRemote") or row.get("macSocketPath")
                    or row.get("unimatrixRouterPid")):
                continue
            name, endpoint = row.get("name"), row.get("messagingSocketPath")
            if not (isinstance(name, str) and name and isinstance(endpoint, str) and endpoint):
                continue
            live_names.add(name)
            if row.get("sessionId") == session_id:
                matches.add((name, endpoint))
        fix = "restart the session so it registers one row under its own name, or send with native SendMessage"
        if not matches:
            seen = ", ".join(sorted(live_names)[:SENDER_REFUSAL_NAME_CAP]) or "none"
            return "", (f"no unique live sender binding: no live local session row carries native session id "
                        f"{session_id!r} (live local sessions: {seen}); {fix}")
        resolved, why = set(), {}
        for name, endpoint in sorted(matches):
            got = self.resolve_sender(name)
            if got == endpoint and (len(matches) == 1 or _transport().endpoint_exists(endpoint)):
                resolved.add(name)
            elif got == endpoint:
                why[(name, endpoint)] = "no live endpoint among its duplicate rows"
            else:
                why[(name, endpoint)] = (f"resolves to {got}" if got else self.last_refusal or "resolves to no live endpoint")
        if len(resolved) == 1:
            return next(iter(resolved)), ""
        named = ", ".join(f"{n}@{e} ({why.get((n, e), 'resolves to its own endpoint')})" for n, e in sorted(matches))
        if resolved:
            return "", (f"no unique live sender binding: {len(resolved)} sessions carry native session id "
                        f"{session_id!r}: {named}; close the duplicates or send with native SendMessage")
        return "", (f"no unique live sender binding: native session id {session_id!r} is carried by {named}, "
                    f"and no candidate name resolves to its own endpoint; {fix}")

    def attributed_worker_binding(self, req, as_target) -> tuple[str, str] | None:
        """`(worker-<run suffix>-<row>, reply_to)` when the request's run/row names a fresh, live attribution record.

        The record is accepted only while its worker pid is alive and its thread id, when filled, equals
        `as_target`. Until the runner fills the thread id (the pre-thread window) the record binds on the
        run/row ids and a live pid alone: that is an accepted same-user trust boundary, not a caller proof.
        `reply_to` is the parent's roster name, else the parent's native session id for the caller to resolve
        against the roster on the loop, else "" (no recorded EM)."""
        run, row = req.get("run"), req.get("row")
        if not (isinstance(run, str) and isinstance(row, str) and run and row):
            return None
        try:
            records = _core_module("worker_records")
            record = records.read_attribution_for(run, row)
        except (ImportError, ValueError, OSError):
            return None
        if not record or not _liveness().pid_alive(record.get("pid")):
            return None
        if record.get("thread_id") and record["thread_id"] != as_target:
            return None
        parent = record.get("parent_session_id")
        reply_to = (self.shell_sender_binding(parent)[0] or parent) if isinstance(parent, str) and parent else ""
        return f"worker-{_run_suffix(run)}-{row}", reply_to

    def _listed_twin(self, row, rows) -> dict | None:
        """The one listed mirror of the same far session when `row` is an unlisted mirror of it, else None.

        A far session reached through two ssh aliases of one box is mirrored twice and the listing shows
        one; an address that lands on the hidden mirror reaches the session the listing shows."""
        roster = _roster()
        sock, remote = row.get(roster.FAR_SOCKET_FIELD), row.get("unimatrixRemote")
        if not (sock and remote) or not row.get("messagingSocketPath"):
            return None
        if roster.listed_row(row, rows):
            return None
        twins = [r for r in rows
                 if r.get(roster.FAR_SOCKET_FIELD) == sock and r.get("unimatrixRemote")
                 and roster.box_key(r["unimatrixRemote"]) == roster.box_key(remote)
                 and r.get("messagingSocketPath") and r["messagingSocketPath"] != row["messagingSocketPath"]
                 and r.get("sessionId") == row.get("sessionId") and roster.listed_row(r, rows)
                 and isinstance(r.get("pid"), int) and roster.pid_alive(r["pid"])
                 and self.external_codex_sendable(r) and not _far_alias_is_stale(r)]
        return twins[0] if len(twins) == 1 else None

    def resolve_sender(self, name, fallback="", exclude=(), *, rows=None) -> str:
        """Current messaging endpoint of the live roster session called `name`, else `fallback`.

        Re-read on every reply, so a sender that restarted under a new pid/endpoint keeps its
        name as its address. The router's own faces never match a Claude sender. Rows whose
        endpoint is in `exclude` (one a delivery just found missing) are skipped.
        """
        exact, aliases, owners, far_eps = set(), set(), set(), set()
        rows_by_ep, ep_owners = {}, {}
        carriers = []
        owned_alias = False
        refused_identity = False
        self.last_refusal, self.last_resolved_far, self.last_resolved_row = "", False, None
        self.last_transport_identity = None
        rows = self._session_rows() if rows is None else self._minted_rows(rows)

        def named(e) -> bool:
            return (any(_contract().address_matches(name, a) for a in
                        [*_contract().mirror_addresses(e), *_contract().projected_addresses(e),
                         *_box_id_aliases(e), *_projection_alias(e)])
                    and name not in self.peers and name not in self.transport_sources)
        candidates = [e for e in rows if named(e)]
        # A mirror another box relays back never competes with a live route that is not relayed.
        if any(not _relayed_mirror(e) and isinstance(e.get("pid"), int) and _roster().pid_alive(e["pid"])
               for e in candidates):
            candidates = [e for e in candidates if not _relayed_mirror(e)]
        for e in candidates:
            ep, pid = e.get("messagingSocketPath"), e.get("pid")
            if not ep or ep in exclude or not isinstance(pid, int) or not _roster().pid_alive(pid):
                continue
            if not _off_windows() and _transport().is_pipe(ep) and not _transport().endpoint_exists(ep):
                continue  # a stale row's dead pipe must neither win nor make the live row ambiguous
            if not self.external_codex_sendable(e):
                refused_identity = True
                continue
            if _far_alias_is_stale(e) or _ref_contradicts_session(e, name):
                refused_identity = True
                continue
            owned_alias = owned_alias or name in (*_contract().projected_addresses(e), *_projection_alias(e))
            # A Claude Code row carries no vendor; a relay-pushed mirror of the same session must not
            # read as a second owner beside the bridge mirror that stamps vendor "claude".
            carriers.append((ep, e.get("vendor") or None, _session_ids(e),
                             (e.get('vendor') or 'claude', e.get('target') or e.get('sessionId') or ep)))
            (exact if _contract().address_matches(name, e.get("name")) else aliases).add(ep)
            rows_by_ep[ep] = e
            if e.get("unimatrixFarName") or e.get("unimatrixRemote") or e.get("macSocketPath"):
                far_eps.add(ep)
        for ep, owner in _collapse_owners(carriers):
            owners.add(owner)
            ep_owners.setdefault(ep, set()).add(owner)
        if refused_identity:
            self.last_refusal = "refused identity"
            return ''  # Never retarget a refused local identity to another matching row/fallback.
        if owned_alias and len(owners) > 1:
            self.last_refusal = "ambiguous: owned alias collides with another target"
            return ''  # A projected alias cannot override another target's exact name.
        if any(len(o) > 1 for o in ep_owners.values()):
            self.last_refusal = "ambiguous: one endpoint carries several sessions"
            return ""  # An endpoint is not an identity: rows with different sessions on it never resolve.
        matches = exact | aliases
        if len(matches) > 1 and len(owners) == 1:
            # One session behind several routes (the roster's bridge mirror and a relay-pushed mirror)
            # is one address, not ambiguity: prefer the bridge mirror, then the exact name.
            matches = {min(matches, key=lambda ep: (not rows_by_ep[ep].get("unimatrixSharedMirror"),
                                                    not rows_by_ep[ep].get("unimatrixFarName"), ep not in exact, ep))}
        if len(matches) > 1:
            live = {ep for ep in matches if _transport().endpoint_exists(ep)}
            if live and len(live) < len(matches):
                matches = live  # a pre-compact row's dead socket never makes the live row ambiguous
        if len(matches) > 1:
            named = ", ".join(sorted(f"{rows_by_ep[ep].get('name')}@{ep}" for ep in matches))
            self.last_refusal = f"ambiguous: {len(matches)} live sessions carry this name: {named}"
            return ""  # An exact name never beats a far alias: both are live carriers of the address.
        if len(matches) == 1:
            twin = self._listed_twin(rows_by_ep[next(iter(matches))], rows)
            if twin:
                matches, far_eps = {twin["messagingSocketPath"]}, {twin["messagingSocketPath"]}
                rows_by_ep[twin["messagingSocketPath"]] = twin
        self.last_resolved_far = bool(matches) and matches <= far_eps
        if matches:
            row = rows_by_ep[next(iter(matches))]
            self.last_resolved_row = (row.get("name"), _contract().agent_row(row, _contract().local_box())["box"])
            self.last_transport_identity = self._row_transport_identity(row, self.last_resolved_row[1])
            return next(iter(matches))
        return fallback

    def _inbound_role(self, frame, rows=None) -> dict | None:
        """`inbound_role` over the session rows; a fault shows an unverified verdict only for a sender whose name claims the role."""
        try:
            return inbound_role(frame, self._session_rows() if rows is None else rows)
        except Exception as exc:  # noqa: BLE001 - a role fault never blocks delivery
            self.log("SENDER-ROLE-FAILED", type(exc).__name__, exc)
            try:
                display = _contract().parse_inbound(frame)[1]
                if _sender_role()._claims_role(display):
                    return {"role": "group-em", "status": "unverified", "reason": "attestation_unknown", "box": ""}
            except Exception:  # noqa: BLE001
                pass
            return None

    def _inbound_origin(self, frame, rows=None):
        endpoint, display, body, address = _contract().parse_inbound(frame, with_reply_to=True)
        rows = self._session_rows() if rows is None else rows
        if endpoint:
            display = next((m["name"] for r in rows if r.get("messagingSocketPath") == endpoint
                            and (m := self._minted_rows([r])[0]).get("unimatrixTitle")), display)
        if address:
            claimed_box = _contract().box_id(_contract().inbound_box(frame))
            for row in rows:
                if row.get("messagingSocketPath") != endpoint:
                    continue
                source_box = row.get("unimatrixBox") or row.get("box") or row.get("unimatrixRemote")
                if not source_box and not row.get("unimatrixMirror"):
                    source_box = _contract().local_box()
                if source_box and _contract().box_id(source_box) != claimed_box:
                    address = ""
                    break
        if not address:
            address = self._transport_origin_address(frame, display) or address
        return endpoint, display, body, address

    @staticmethod
    def _transport_origin_address(frame, display) -> str:
        """The `session.box` a far transport face carried, from a frame whose provenance agrees with its header, else "".

        invariant: the address box must be the frame's own header box, so a face cannot name a session on another box."""
        stamp, contract = frame.get("provenance"), _contract()
        box, msg_id = contract.inbound_box(frame), frame.get("msg_id")
        if not (isinstance(stamp, dict) and stamp.get("vendor") == "transport" and stamp.get("peer") == display
                and box and stamp.get("box") == box and isinstance(msg_id, str) and msg_id
                and stamp.get("msg_id") == msg_id and isinstance(stamp.get("target"), str)):
            return ""
        session, dot, tail = stamp["target"].rpartition(".")
        if not (dot and session and contract.box_id(tail) == contract.box_id(box)
                and contract.safe_alias(session) and contract.safe_alias(tail)):
            return ""
        return stamp["target"]

    async def handle_pending_inbound(self, peer, frame) -> str:
        """A frame at a pending leg's face: spool it through the agy leg (deliver_only); no turn runs and no reply routes back.

        Returns "" when the frame was spooled or is a bare ack, else the refusal the sender must see."""
        pending = self.pending_legs.get(peer)
        if pending is None:
            self.log("PENDING-LEG-GONE", peer)
            return f"no leg queue for {peer}: the pending leg is gone; message not handed off"
        _, sender_name, body, reply_to = self._inbound_origin(frame)
        if is_ack(body) or body.lstrip().lower().startswith("[reply]"):
            self.log("DROPPED-ACK", sender_name, "->", peer)
            return ""
        try:
            reply = await self.adapters["agy"]({**pending, "deliver_only": True, "source_name": sender_name},
                                               wrap_inbound(sender_name, body, reply_to, self._inbound_role(frame),
                                                            vendor=pending.get("vendor")))
        except Exception as exc:
            self.log("TURN-FAILED", peer, type(exc).__name__, exc)
            self.log_exception("turn-failed", exc, peer)
            return f"delivery to {peer} failed: {exc}"
        if not_handed(reply):
            self.log("PENDING-NOT-HANDED", peer, "<-", sender_name)
            return str(reply).strip()
        self.log("PENDING-WRITTEN" if isinstance(reply, dict) and reply.get("written") is True else "PENDING-QUEUED",
                 peer, "<-", sender_name)
        return ""

    async def handle_inbound(self, peer, frame) -> None:
        rows = self._session_rows()
        sender_ep, sender_name, body, reply_to = self._inbound_origin(frame, rows)
        if is_ack(body) or body.lstrip().lower().startswith("[reply]"):
            self.log("DROPPED-ACK", sender_name, "->", peer)
            return
        return_name = reply_to or sender_name
        origin_id = self._transport_identity(return_name, rows=rows) if sender_ep and reply_to != "" else None
        role = self._inbound_role(frame, rows)
        del rows
        addressed = set()

        is_codex = self.peers[peer]["vendor"] == "codex"
        on_reply = self._log_final_answer_dropped(peer, sender_name)

        reply = await self.turn(peer, wrap_inbound(sender_name, body, reply_to, role,
                                                   vendor=self.peers[peer]["vendor"]), addressed,
                                source_name=(sender_name if self.peers[peer]["vendor"] != "grok"
                                             else (return_name if reply_to != "" else None)),
                                **({"on_reply": on_reply} if is_codex else {}))
        if isinstance(reply, dict) and reply.get("queued") is True:
            self.log("PENDING-QUEUED", peer, reply.get("msg_id"))
            return
        if isinstance(reply, dict) and reply.get("injected") is True:
            return
        if isinstance(reply, dict) and reply.get("user_message_chunk") is True:
            self.log("CHUNK", peer, reply.get("session_id"))
            return
        if isinstance(reply, dict) and reply.get("written") is True:
            self.log("HELD-WROTE", peer, reply.get("msg_id"))
            return
        if reply == HELD_REPLY:
            return  # the coalesced item's reply is harvested and logged by the outbox, not routed back
        if is_codex:
            self.log("FINAL-ANSWER-NOT-FORWARDED", peer, "->", sender_name)
            return
        await self._route_peer_reply(peer, reply, sender_ep, sender_name, return_name, reply_to, origin_id, addressed)

    def _log_final_answer_dropped(self, peer, sender) -> Callable[[object], Awaitable[None]]:
        """Return an `on_reply` callback that records a Codex final answer without forwarding it."""
        async def on_reply(_reply) -> None:
            self.log("FINAL-ANSWER-NOT-FORWARDED", peer, "->", sender)
        return on_reply

    async def _route_peer_reply(self, peer, reply, sender_ep, sender_name, return_name, reply_to, origin_id,
                                addressed) -> None:
        """Route `peer`'s turn reply back to the sender captured when the message arrived."""
        if not sender_ep or reply_to == "":
            if reply_to != "":
                self.log("REPLY-NOT-HANDED", peer, "->", sender_name, "no sender endpoint")
            return
        if addressed is not None and return_name in addressed:
            self.log("DEDUP-ADDRESSED", peer, "->", sender_name)
            return
        if not str(reply or "").strip():
            self.log("DROPPED-EMPTY-REPLY", peer, "->", sender_name)
            return
        if str(reply).strip() in NO_REPLY_MARKERS:  # the peer is still busy (an approval prompt, say), not answering
            self.log("NO-REPLY-YET", peer, "->", sender_name)
            return
        if sender_ep in self.peer_endpoints() or return_name in self.peers:
            self.log("NO-REPLY-TO-PEER", peer, "->", sender_name)
            return
        resolved = self.resolve_sender(return_name, "" if reply_to else sender_ep)
        if not resolved:
            self.log("NO-REPLY-UNRESOLVED", peer, "->", sender_name, self.last_refusal)
            return
        far = self.last_resolved_far
        keeps = not reply_to and resolved != sender_ep and not far
        if not (keeps and origin_id is None) and (
                self.last_transport_identity != origin_id or (origin_id is None and resolved != sender_ep)):
            self.log("NO-REPLY-ORIGIN-CHANGED", peer, "->", sender_name)
            return
        if keeps:
            self.log("REPLY-KEEPS-FRAME-ENDPOINT", peer, "->", sender_name)  # a local row sharing a far sender's name is not that sender
        else:
            sender_ep = resolved
        p = self.peers[peer]
        box = _contract().local_box()

        def reply_frame(far) -> dict:
            frame = _sender_role().escape_frame(_contract().build_frame(
                self.endpoint_of(peer), peer, f"[reply] {peer}: {str(reply).strip()}", from_box=box))
            if far:
                frame = routable_from(frame, far_session_name(peer))
            return _contract().stamp(frame, peer, p["vendor"], p["target"], os.getpid(), from_box=box)
        sender_ep, refusal = self.relay_route(sender_ep, return_name)
        if refusal:
            self.log("REPLY-REFUSED", peer, "->", sender_name, refusal)
            return
        frame = reply_frame(far)
        try:
            await self._deliver_as_peer(peer, sender_ep, frame)
        except FileNotFoundError as e:
            # The endpoint is gone (the session compacted or restarted onto a new one): ask the live
            # listing once for the name's current endpoint; no second retry.
            fresh = self.resolve_sender(return_name, "", exclude=(sender_ep,))
            if not fresh or origin_id is None or self.last_transport_identity != origin_id:
                self.log("REPLY-NOT-HANDED", peer, "->", sender_name, type(e).__name__, e)
                return
            fresh_far = self.last_resolved_far
            fresh, refusal = self.relay_route(fresh, return_name)
            if refusal:
                self.log("REPLY-REFUSED", peer, "->", sender_name, refusal)
                return
            frame = reply_frame(fresh_far)
            try:
                await self._deliver_as_peer(peer, fresh, frame)
            except Exception as e2:
                self.log("POST-FAILED", peer, "->", sender_name, type(e2).__name__, e2)
                return
            sender_ep = fresh
            self.log("REPLY-RE-RESOLVED", peer, "->", sender_name)
        except Exception as e:
            self.log("POST-FAILED", peer, "->", sender_name, type(e).__name__, e)
            return
        self._note_direct_reply(f"[reply] {peer}: {str(reply).strip()}", sender_ep, return_name)
        resp = {"ok": True, "msg_id": frame["msg_id"]}
        self.log("REPLIED", peer, "->", sender_name, resp)


def _off_windows():
    return os.name != "nt"


def deliver(endpoint, data, sessions_dir=None):
    """Write an authenticated frame to a registered session's Unix socket or Windows pipe."""
    data = _roster().authenticated_data(endpoint, data, sessions_dir)
    if _transport().is_pipe(endpoint):
        _check_delivery_reply(_transport().pipe_exchange(endpoint, data, 10, ACCEPT_READ_SECONDS))
        return
    s = socket.socket(socket.AF_UNIX)
    try:
        s.settimeout(10)
        s.connect(endpoint)
        s.sendall(data)
        try:
            s.shutdown(socket.SHUT_WR)
        except OSError as exc:
            if exc.errno != errno.ENOTCONN:
                raise
        s.settimeout(ACCEPT_READ_SECONDS)
        try:
            reply = s.recv(4096)
        except socket.timeout:
            reply = b""
        _check_delivery_reply(reply)
    finally:
        s.close()


def _check_delivery_reply(reply):
    """Silence is acceptance (the harness writes no reply line); any line other than {"ok": true} raises."""
    line = reply.split(b"\n", 1)[0].strip()
    if not line:
        return
    try:
        if json.loads(line).get("ok") is True:
            return
    except (ValueError, AttributeError):
        pass
    raise RuntimeError(f"refused: {line.decode('utf-8', 'replace')[:200]}")


def _unlink(path):
    if str(path).startswith("\\\\.\\pipe\\"):
        return
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


async def serve(router, box_lock=None) -> None:
    """invariant: `box_lock` closes before the router lease frees, so a restart that waits on the lease finds the singleton free."""
    handler = getattr(router, "loop_exception_handler", None)
    if handler is not None:
        asyncio.get_running_loop().set_exception_handler(handler)
    install_hooks = getattr(router, "install_excepthooks", None)
    if install_hooks is not None:
        install_hooks()
    await router.start()
    _transport().install_stop_handlers(router.stop_requested)
    try:
        await router.stop_requested.wait()
        await router.drain()
    finally:
        if box_lock is not None:
            box_lock.close()
        await router.stop()


def cmd_send(argv) -> int:
    p = argparse.ArgumentParser(prog="unimatrix-peer-router.py send")
    p.add_argument("--as", dest="as_name", default=os.environ.get("UNIMATRIX_PEER_NAME", "cli"))
    p.add_argument("--endpoint-dir", default=None)
    p.add_argument("peer")
    p.add_argument("text", nargs="+")
    a = p.parse_args(argv)
    ctl = endpoint_path(ROUTER_ENDPOINT_SEED, a.endpoint_dir)
    try:
        target = _sibling("unimatrix-send.py", "unimatrix_send_router").own_target() if a.as_name == "cli" else ""
    except ValueError as exc:
        print(f"undelivered: {a.peer}: {exc}", file=sys.stderr)
        return 1
    try:
        resp = request_line(ctl, {"op": "send", "as": a.as_name, "as_target": target,
                                  "to": a.peer, "text": " ".join(a.text)})
    except PermissionError as e:
        print(f"connect to router socket {ctl} denied by the caller's sandbox, not a router fault: {e}; "
              "allow the socket path or run the send unsandboxed", file=sys.stderr)
        return 1
    except OSError as e:
        print(f"router not reachable at {ctl}: {e}", file=sys.stderr)
        return 1
    if not resp.get("ok"):
        print(resp.get("error", "failed"), file=sys.stderr)
        if resp.get("peers"):
            print("peers: " + ", ".join(resp["peers"]), file=sys.stderr)
        if resp.get("same_stem"):
            print("live sessions sharing its stem (pick one with --to): " + ", ".join(resp["same_stem"]), file=sys.stderr)
        return 1
    observed = _core_module("observed_state")
    if resp.get("queued") is True:
        if resp.get("delivery_state") is not None:
            print(f"{observed.render('queued')} for {a.peer}: {resp.get('msg_id') or 'awaiting consumption'}")
        else:
            print(f"queued for {a.peer}: {resp.get('msg_id') or 'awaiting consumption'}")
        return 0
    if "reply" in resp:
        print(resp["reply"])
        return 0
    if resp.get("user_message_chunk") is True:
        print(f"user_message_chunk {resp.get('session_id')}")
        return 0
    if resp.get("written") is True:
        if resp.get("delivery_state") == "delivered-native":
            print(f"{observed.render('handed')} {a.peer}: {resp.get('msg_id') or 'no msg_id'}")
        else:
            print(f"sent to {a.peer}")
        return 0
    detail = ", ".join(f"{k}={resp[k]}" for k in ("sender",) if k in resp)
    print(f"delivery unconfirmed for {a.peer}: {resp.get('msg_id') or 'no msg_id'}"
          + (f" ({detail})" if detail else "") + "; the router returned no reply field")
    print("router-version mismatch: the running router answers with an older or different send reply shape; "
          "restart the router (stop the running unimatrix-peer-router.py and start it again)", file=sys.stderr)
    return 0


def cmd_discovery_stats(argv) -> int:
    p = argparse.ArgumentParser(prog="unimatrix-peer-router.py discovery-stats")
    p.add_argument("--endpoint-dir", default=None)
    a = p.parse_args(argv)
    ctl = endpoint_path(ROUTER_ENDPOINT_SEED, a.endpoint_dir)
    try:
        resp = request_line(ctl, {"op": "discovery-stats"})
    except OSError as e:
        print(f"router not reachable at {ctl}: {e}", file=sys.stderr)
        return 1
    print(json.dumps(resp))
    return 0 if resp.get("ok") else 1


def cmd_face(argv) -> int:
    p = argparse.ArgumentParser(prog="unimatrix-peer-router.py face")
    p.add_argument("--name", required=True)
    p.add_argument("--endpoint", required=True)
    p.add_argument("--forward", required=True)
    p.add_argument("--sessions-dir", required=True)
    p.add_argument("--cwd", default=None)
    p.add_argument("--transport", action="store_true")
    p.add_argument("--vendor", default=None)
    p.add_argument("--peer-json", default='{}')
    p.add_argument("--owner-pid", type=int, default=None)
    p.add_argument("--owner-start", default=None)
    p.add_argument("--leg-mode", default=None)
    a = p.parse_args(argv)
    asyncio.run(run_face(a.name, a.endpoint, a.forward, a.sessions_dir, a.cwd, a.transport, a.vendor,
                         json.loads(a.peer_json), a.owner_pid, a.owner_start, a.leg_mode))
    return 0


def cmd_restart(argv):
    p = argparse.ArgumentParser(prog="unimatrix-peer-router.py --restart")
    p.add_argument("--restart", action="store_true")
    p.add_argument("--from", dest="src", default=None, help="stamp scripts directory holding unimatrix-install.py")
    p.add_argument("--dest", default=None, help="installed unimatrix directory (default: <settings home>/unimatrix)")
    a = p.parse_args(argv)
    src = Path(a.src) if a.src else here()
    if not (src / "unimatrix-install.py").is_file():
        print(f"no unimatrix-install.py in {src}; pass --from <stamp scripts directory>", file=sys.stderr)
        return 2
    spec = importlib.util.spec_from_file_location("unimatrix_install_stamp", src / "unimatrix-install.py")
    installer = importlib.util.module_from_spec(spec)
    keep, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        spec.loader.exec_module(installer)
        dest = Path(a.dest) if a.dest else _roster().delivery_settings_home() / "unimatrix"
        copied = installer.install_scripts(src, dest)
        print(f"refreshed {len(copied)} scripts into {dest} from {src}")
        res = installer.restart_installed_router(dest, print) or {}
    except Exception as e:
        print(f"router restart failed: {e}", file=sys.stderr)
        return 1
    finally:
        sys.dont_write_bytecode = keep
    print(f"router restarted: {res.get('stopped')} old pid {res.get('old_pid')} new pid {res.get('new_pid')}")
    return 0


def cmd_serve(argv) -> int:
    p = argparse.ArgumentParser(prog="unimatrix-peer-router.py")
    p.add_argument("--peers", default=None, help="peers.json (default: <settings home>/unimatrix/peers.json)")
    p.add_argument("--sessions-dir", default=None)
    p.add_argument("--state-dir", default=None)
    p.add_argument("--endpoint-dir", default=None)
    a = p.parse_args(argv)
    if a.state_dir is None and _core_module("paths").native_router():
        print("the native engine routes for this box; not started", file=sys.stderr)
        return 0
    peers_file = a.peers or default_peers_file()
    try:
        unsupported = []
        peers = [p for p in _contract().load_peers(peers_file, unsupported=unsupported) if _is_em_row(p)]
        for reason in unsupported:
            print(reason, file=sys.stderr)
    except FileNotFoundError:
        peers = []  # discovery alone can supply peers
    except (OSError, ValueError, _contract().PeerConfigError) as e:
        print(f"cannot read peers from {peers_file}: {e}", file=sys.stderr)
        return 2
    box_lock = _core_module("singleton").hold("peer-router", _contract().local_box())
    asyncio.run(serve(Router(peers, a.sessions_dir, a.state_dir, a.endpoint_dir,
                             legs_dir=default_legs_dir(), codex_locks_dir=default_codex_locks_dir(),
                             presence_dir=default_presence_dir(), peers_file=peers_file,
                             grok_home=_sibling("unimatrix-peer-grok.py", "unimatrix_peer_grok").grok_home()),
                    box_lock))
    return 0


def main(argv=None) -> int:
    _raise_nofile_limit()
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv and argv[0] == "face":
        return cmd_face(argv[1:])
    if argv and argv[0] == "send":
        return cmd_send(argv[1:])
    if argv and argv[0] == "discovery-stats":
        return cmd_discovery_stats(argv[1:])
    if "--restart" in argv:
        return cmd_restart(argv)
    return cmd_serve(argv)


if __name__ == "__main__":
    from _unimatrix.off_switch import is_off as _unimatrix_off
    if _unimatrix_off() and not any(_a in ("-h", "--help") for _a in __import__("sys").argv[1:]):
        raise SystemExit(0)
    sys.exit(main())
