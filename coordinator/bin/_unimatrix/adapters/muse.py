"""Muse root enrollment and next-turn delivery via its native prompt hook."""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import types
import uuid
from datetime import datetime, timezone
from pathlib import Path

from _unimatrix import observed_state, paths, proc
from _unimatrix.session_role import may_enroll
from _unimatrix.adapters.vibe import SPOOL_MAX_BYTES, _spool_lock, identity_context, peer_row, registered_name
from _unimatrix.protocol import canonical_session_uuid

_LAST_NAME = {}
_COORDINATOR = []


def _muse_resolution() -> object:
    """`resolve_muse_binary(os.environ, sys.platform)` from muse-coordinator.py, loaded once; .binary is None when unresolved and .tried names the rungs visited."""
    if not _COORDINATOR:
        path = Path(__file__).resolve().parents[2] / "muse-coordinator.py"
        if not path.is_file():
            return types.SimpleNamespace(binary=None, tried=[f"muse-coordinator.py missing at {path}"])
        spec = importlib.util.spec_from_file_location("unimatrix_muse_coordinator", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _COORDINATOR.append(module)
    return _COORDINATOR[0].resolve_muse_binary(os.environ, sys.platform)


def _legs():
    return paths.state_dir() / "muse-legs"


def _drain_pending(sid) -> bool:
    """False only when an enrolled leg has no queued bytes, so a drain-only event can skip ownership proof.

    invariant: a True answer is re-proven under `_lock(sid)`; a message queued after a False answer drains on the next hook.
    """
    directory = _legs()
    queue = directory / f"{sid}.queue"
    try:
        if queue.is_file() and queue.stat().st_size > 0:
            return True
    except OSError:
        pass
    return not (directory / f"{sid}.json").is_file()


def _windows_folder(folder_id):
    import ctypes

    buf = ctypes.create_unicode_buffer(260)
    if ctypes.windll.shell32.SHGetFolderPathW(None, folder_id, None, 0, buf):
        raise OSError("Windows user folder unavailable")
    return Path(buf.value)


def _data_home():
    configured = os.environ.get("XDG_DATA_HOME")
    if configured:
        return Path(configured)
    home = _windows_folder(40) if sys.platform == "win32" else Path.home()
    return home / ".local" / "share"


def _native_record(sid):
    return _data_home() / "muse" / "runtime" / "muse" / "sessions" / f"{sid}.json"


def _read(path):
    try:
        row = json.loads(path.read_text(encoding="utf-8"))
        return row if isinstance(row, dict) else {}
    except (OSError, ValueError):
        return {}


_ELIGIBILITY = {"tui": "message_capable", "exec": "launch_excluded"}


def _registered_pid(record, sid) -> "int | None":
    row = _read(record)
    if (type(row.get("schema_version")) is not int or row["schema_version"] != 1
            or row.get("session_id") != sid or row.get("target_eligibility") not in _ELIGIBILITY.values()
            or row.get("side_of") or row.get("sideOf")):
        return None
    match = re.fullmatch(r"pid=([1-9][0-9]{0,9})", str(row.get("process_generation_hint")))
    return int(match[1]) if match and int(match[1]) < 2**31 else None


def _windows_session_dir(sid):
    ident = uuid.UUID(sid)
    if ident.version != 7:
        return None
    day = datetime.fromtimestamp((ident.int >> 80) / 1000, timezone.utc)
    return _data_home() / "muse" / "sessions" / day.strftime("%Y/%m/%d") / sid


def _windows_tui_owner(sid) -> "int | None":
    try:
        directory = _windows_session_dir(sid)
        if directory is None:
            return None
        holders = proc._win_lock_holder_pids(directory / ".session.lock")
        if not holders or len(holders) != 1:
            return None
        pid = holders[0]
        argv = proc._process_argv(pid)
        launcher = _muse_resolution().binary or _windows_folder(28) / "Programs" / "muse" / "muse.cmd"
        if not argv or not Path(launcher).is_file():
            return None
        image = Path(argv[0]).resolve()
        if (image.parent != Path(launcher).resolve().parent or
                not re.fullmatch(r"muse-bin-[\w.-]+\.exe", image.name, re.I)):
            return None
        if proc._win_lock_holder_pids(directory / "session.jsonl") != holders:
            return None
        birth = int(proc.proc_start(pid))
        for log in directory.glob("cli-*.log"):
            created = log.stat().st_ctime_ns // 100 + 116444736000000000
            if created < birth:
                continue
            with log.open("rb") as stream:
                if b'event="session.bind" host="cli" mode="tui"' in stream.read(16384):
                    return pid
    except (OSError, ValueError, OverflowError):
        return None
    return None


def _owner(sid) -> "dict | None":
    row = _read(_legs() / f"{sid}.json")
    if row.get("session_id") != sid or type(row.get("pid")) is not int:
        return None
    if sys.platform == "win32" and row.get("owner_source") == "muse-tui-lock":
        if _windows_tui_owner(sid) != row["pid"]:
            return None
    else:
        record = row.get("native_record")
        if not isinstance(record, str) or Path(record).name != f"{sid}.json":
            return None
        if _registered_pid(Path(record), sid) != row["pid"]:
            return None
    if _gone(row):
        return None
    try:
        if row.get("proc_start") and proc.proc_start(row["pid"]) == row["proc_start"]:
            return row
    except OSError:
        pass
    return None


def _ancestor(pid, parent_of=None):
    parent = parent_of or proc.parent_pid
    process = os.getpid()
    for _ in range(24):
        if process == pid:
            return True
        if process is None or process <= 1:
            return False
        process = parent(process)
    return False


def _session_hint(env):
    sid = env.get("MUSE_SESSION_ID")
    if canonical_session_uuid(sid) and env.get("MUSE_THREAD_ID", sid) == sid:
        return sid
    return None


def live_sender(env=None, *, parent_of=None):
    sid = _session_hint(os.environ if env is None else env)
    owner = _owner(sid) if sid else None
    return sid if owner and _ancestor(owner["pid"], parent_of) else None


def _lock(sid):
    return _spool_lock(_legs() / ("lock-" + sid[-1]))


def _preserve(queue, suffix):
    evidence = queue.parent / "custody"
    evidence.mkdir(mode=0o700, exist_ok=True)
    destination = evidence / f"{queue.stem}.{uuid.uuid4()}.{suffix}"
    queue.rename(destination)
    return destination


CUSTODY_MAX_FILES = 256
_REAPABLE_CUSTODY_SUFFIXES = (".delivered", ".retired")


def _custody_dir() -> Path:
    """Return the custody directory, reaping the oldest terminal custody records past `CUSTODY_MAX_FILES`."""
    evidence = _legs() / "custody"
    evidence.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        entries = [
            p for p in evidence.iterdir()
            if p.name.endswith(_REAPABLE_CUSTODY_SUFFIXES)
        ]
        if len(entries) > CUSTODY_MAX_FILES:
            entries.sort(key=lambda p: p.stat().st_mtime)
            for stale in entries[: len(entries) - CUSTODY_MAX_FILES]:
                stale.unlink(missing_ok=True)
    except OSError:
        pass
    return evidence


def _write_custody(msg_id, state, row) -> Path:
    """invariant: the caller holds `_lock(sid)` for the session that owns `msg_id`."""
    destination = _custody_dir() / f"{msg_id}.{state}"
    _replace_bytes(destination, json.dumps(row, ensure_ascii=False).encode())
    return destination


def _move_custody(msg_id, old, new, row) -> None:
    """Advance a custody record; a failed fallback write is dropped, so the record may stay in `old`."""
    try:
        os.replace(_custody_dir() / f"{msg_id}.{old}", _custody_dir() / f"{msg_id}.{new}")
    except FileNotFoundError:
        try:
            _write_custody(msg_id, new, row)
        except OSError:
            pass


def _msg_id(message) -> "str | None":
    mid = message.get("id") if isinstance(message, dict) else None
    return mid if isinstance(mid, str) and re.fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", mid) else None


def _retire_queue(queue) -> None:
    rows = []
    for line in queue.read_bytes().splitlines():
        try:
            rows.append(json.loads(line))
        except ValueError:
            pass
    _preserve(queue, "retired")
    for row in rows:
        if _msg_id(row):
            _move_custody(_msg_id(row), "queued", "retired", row)


def _retire(path) -> None:
    queue = path.with_suffix(".queue")
    if queue.is_file():
        _retire_queue(queue)
    path.unlink(missing_ok=True)


def _gone(row):
    pid = row.get("pid")
    if type(pid) is not int or pid <= 0:
        return False
    return proc.holder_proven_dead({"pid": pid, "procStart": row.get("proc_start")})


def display_names(sids) -> dict:
    """`{sid: Muse's own name or None}` for `sids` from the session index (read-only, one connection and query).

    A lock or busy error after a good read returns the last good name for each sid, so the roster does not flap.
    """
    import sqlite3

    sids = [s for s in dict.fromkeys(sids) if isinstance(s, str)]
    db = _data_home() / "muse" / "session-index.db"
    found = {}

    def last_good():
        return {s: _LAST_NAME.get(s) for s in sids}

    if not sids:
        return {}
    if not db.is_file():
        for s in sids:
            _LAST_NAME.pop(s, None)
        return {s: None for s in sids}
    try:
        conn = sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True, timeout=0.1)
    except sqlite3.Error:
        return last_good()
    try:
        marks = ",".join("?" * len(sids))
        found = dict(conn.execute("SELECT session_id, COALESCE(NULLIF(session_name, ''), logged_session_name) "
                                  f"FROM sessions WHERE session_id IN ({marks})", sids).fetchall())
    except sqlite3.OperationalError as exc:
        if "no such" in str(exc):
            for s in sids:
                _LAST_NAME.pop(s, None)
            return {s: None for s in sids}
        return last_good()
    except sqlite3.Error:
        return last_good()
    finally:
        conn.close()
    out = {}
    for s in sids:
        name = found.get(s)
        if not paths.safe_alias(name) or "." in name:
            name = None
        if name:
            _LAST_NAME[s] = name
        else:
            _LAST_NAME.pop(s, None)
        out[s] = name
    return out


def display_name(sid) -> "str | None":
    """Muse's own name for the session from its session index, or None."""
    return display_names([sid]).get(sid)


def _live_sids() -> list:
    return [p.stem for p in sorted(_legs().glob("*.json")) if canonical_session_uuid(p.stem) and _owner(p.stem)]


def roster_row(sid, shown=None) -> dict:
    """The roster row for `sid`: the registry name when the root has one, else Muse's own name when it is unique
    among live roots and collides with no other root's registry name, raw address or UUID. Muse's own name and
    the raw address stay send aliases.

    `shown` maps each live sid to its display_name; omitted, it is read for every live root.
    """
    base = peer_row("muse", "muse", sid)
    if shown is None:
        shown = display_names(_live_sids())
    name = shown[sid] if sid in shown else display_name(sid)
    for other, other_name in shown.items():
        if name and other != sid and (name == other_name or name in (
                other, f"muse-{other}", registered_name("muse", other))):
            name = None
    workspace = _read(_native_record(sid)).get("workspace_label")
    if isinstance(workspace, str) and workspace:
        base["workspace"] = workspace
    if not name or name == base["name"]:
        return base
    if base["name"] != f"muse-{sid}":
        return {**base, "aliases": list(dict.fromkeys((*base.get("aliases", ()), name)))}
    aliases = [a for a in dict.fromkeys((base["name"], f"muse-{sid}")) if a != name]
    return {**base, "name": name, "vendor": "muse", "target": sid, "aliases": aliases}


def sid_for_name(name) -> "str | None":
    """The enrolled root (live or not) whose roster name or alias is `name`, else None."""
    shown = display_names(_live_sids())
    for path in sorted(_legs().glob("*.json")):
        if canonical_session_uuid(path.stem):
            row = roster_row(path.stem, shown)
            if name == row["name"] or name in row.get("aliases", ()):
                return path.stem
    return None


def _is_exec_root(sid) -> bool:
    """True when the native record marks this root launch_excluded (an `exec` worker, not a peer)."""
    return _read(_native_record(sid)).get("target_eligibility") == _ELIGIBILITY["exec"]


def discover_peers() -> list:
    live = []
    for path in sorted(_legs().glob("*.json")):
        sid = path.stem
        if not canonical_session_uuid(sid):
            continue
        if _is_exec_root(sid):
            # An engine-fired exec worker is not a peer session: retire its leg so the roster
            # counts only interactive roots, on this box and in the mirror it feeds.
            with _lock(sid):
                if _is_exec_root(sid):
                    _retire(path)
            continue
        if _owner(sid):
            live.append(sid)
        elif _gone(_read(path)):
            with _lock(sid):
                if _gone(_read(path)):
                    _retire(path)
    shown = display_names(live)
    return [roster_row(sid, shown) for sid in live]


def _verified_root(sid, pid) -> bool:
    binary = _muse_resolution().binary
    if not binary:
        return False
    try:
        result = subprocess.run([binary, "sessions", "--json"], stdin=subprocess.DEVNULL, capture_output=True,
                                timeout=2, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if result.returncode:
            return False
        rows = json.loads(result.stdout)
        matches = [r for r in rows["sessions"] if isinstance(r, dict) and r.get("sessionId") == sid]
        opened = matches[0].get("openedBy") if len(matches) == 1 else None
        # invariant: each surface pairs with its own native-record eligibility; a mismatched pair never enrolls.
        return (opened in _ELIGIBILITY and not matches[0].get("sideOf")
                and _read(_native_record(sid)).get("target_eligibility") == _ELIGIBILITY[opened]
                and _registered_pid(_native_record(sid), sid) == pid)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return False


def _replace_bytes(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        name = Path(tmp.name)
        try:
            tmp.write(data)
            tmp.flush()
            os.fsync(tmp.fileno())
            tmp.close()
            os.replace(name, path)
        finally:
            name.unlink(missing_ok=True)


_NOT_ENROLLED = "not handed off: Muse root is not enrolled"
_NOT_LIVE = "not handed off: Muse root is not live and enrolled"


def _enqueue(peer, text) -> "str | dict":
    sid = peer.get("target")
    if not canonical_session_uuid(sid) or not isinstance(text, str) or not text.strip():
        return "not handed off: Muse requires an exact session UUID and nonempty message"
    if not _legs().is_dir() or not (_legs() / f"{sid}.json").is_file():
        return _NOT_ENROLLED
    queue = _legs() / f"{sid}.queue"
    with _lock(sid):
        owner = _owner(sid)
        if not owner:
            return _NOT_LIVE
        mid = str(uuid.uuid4())
        line = (json.dumps({"id": mid, "from": peer.get("source_name") or "unknown", "text": text,
                            "pid": owner["pid"], "proc_start": owner["proc_start"]}, ensure_ascii=False)
                + "\n").encode()
        try:
            with queue.open("rb") as existing:
                if os.fstat(existing.fileno()).st_size + len(line) > SPOOL_MAX_BYTES:
                    return "not handed off: Muse next-turn queue is full"
                previous = existing.read(SPOOL_MAX_BYTES + 1)
        except FileNotFoundError:
            previous = b""
        if len(previous) + len(line) > SPOOL_MAX_BYTES:
            return "not handed off: Muse next-turn queue is full"
        _replace_bytes(queue, previous + line)
        try:
            custody = _write_custody(mid, "queued", json.loads(line))
        except OSError:
            return {"queued": True, "msg_id": mid, "delivers_on": "next-prompt"}
    return {"queued": True, "msg_id": mid, "custody": str(custody), "delivers_on": "next-prompt"}


NATIVE_SEND_TIMEOUT_S = 10


def _native_send(peer, text) -> "dict | str":
    """Push through `muse session-message send`: a receipt dict on status=accepted, else the refusal reason."""
    sid = peer.get("target")
    resolution = _muse_resolution()
    binary = resolution.binary
    if not binary:
        return "muse CLI not found; resolve_muse_binary tried: " + "; ".join(resolution.tried)
    body = f"[unimatrix from {peer.get('source_name') or 'unknown'}] {text}".encode()
    try:
        result = subprocess.run([binary, "session-message", "send", "--target", sid, "--json"], input=body,
                                capture_output=True, timeout=NATIVE_SEND_TIMEOUT_S,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        reply = json.loads(result.stdout)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return f"native send unavailable: {type(exc).__name__}"
    if not isinstance(reply, dict):
        return "native send returned no receipt"
    if result.returncode or reply.get("status") != "accepted":
        return f"native send refused: status={reply.get('status')!r} exit={result.returncode}"
    return {"written": True, "delivery_state": "delivered-native",
            "target_verification": reply.get("target_verification")}


def _deliver(peer, text) -> "str | dict":
    sid = peer.get("target")
    if not canonical_session_uuid(sid) or not isinstance(text, str) or not text.strip():
        return _enqueue(peer, text)
    native = _native_send(peer, text)
    if isinstance(native, dict):
        return native
    queued = _enqueue(peer, text)
    if isinstance(queued, dict):
        return {**queued, "delivery_state": "queued-until-next-turn", "native_refused": native}
    if queued in (_NOT_ENROLLED, _NOT_LIVE):
        return f"not handed off: not-receiving: {queued.partition(': ')[2]} and {native}"
    return queued


async def deliver(peer, text) -> "str | dict":
    """Receipt dict with `delivery_state` `delivered-native` or `queued-until-next-turn` (queue custody path),
    or `not handed off: not-receiving: ...` when hooks are not live and the native send was refused."""
    try:
        return await asyncio.to_thread(_deliver, peer, text)
    except (OSError, ValueError) as exc:
        return f"not handed off: Muse queue receipt unavailable: {exc}"


def _write_leg(sid, pid, birth, record, windows_tui=False) -> bool:
    """Write the enrollment row for a verified root; the caller holds `_lock(sid)` and has found no live owner."""
    if not windows_tui and _read(record).get("target_eligibility") == _ELIGIBILITY["exec"]:
        return False
    if (not windows_tui and not _verified_root(sid, pid)) or proc.proc_start(pid) != birth:
        return False
    path = _legs() / f"{sid}.json"
    queue = path.with_suffix(".queue")
    if queue.exists():
        _retire_queue(queue)
    row = {"session_id": sid, "pid": pid, "proc_start": birth, "native_record": str(record)}
    if windows_tui:
        row.pop("native_record")
        row["owner_source"] = "muse-tui-lock"
    _replace_bytes(path, json.dumps(row).encode())
    return True


def _sid_for_pid(pid) -> "str | None":
    """The one native session whose record names `pid` and was written after that process began, else None."""
    import psutil

    try:
        floor = psutil.Process(pid).create_time() - 1
        records = (_data_home() / "muse" / "runtime" / "muse" / "sessions").glob("*.json")
        found = [p.stem for p in records
                 if canonical_session_uuid(p.stem) and p.stat().st_mtime >= floor
                 and _registered_pid(p, p.stem) == pid]
    except (OSError, ValueError, psutil.Error):
        return None
    return found[0] if len(found) == 1 else None


def enroll_launched(pid, parent_of=None) -> "str | None":
    """Enroll the root a launcher spawned as `pid` without waiting for a hook; returns its session id, else None.

    invariant: `pid` must be a direct child of this process and pass the native-record and `_verified_root` checks.
    """
    if type(pid) is not int or pid <= 0 or (parent_of or proc.parent_pid)(pid) != os.getpid():
        return None
    sid = _sid_for_pid(pid)
    if not sid or not may_enroll("muse", {"session_id": sid}):
        return None
    try:
        birth = proc.proc_start(pid)
    except OSError:
        return None
    if not birth:
        return None
    _legs().mkdir(parents=True, exist_ok=True, mode=0o700)
    with _lock(sid):
        owner = _owner(sid)
        if owner:
            return sid if owner["pid"] == pid and owner["proc_start"] == birth else None
        return sid if _write_leg(sid, pid, birth, _native_record(sid)) else None


def handle_hook(payload, emit, identity=None) -> None:
    """Enroll, retire or drain the root named by a Muse hook payload; `emit` receives the hook output."""
    if not isinstance(payload, dict):
        return
    sid = payload.get("session_id")
    event = payload.get("hook_event_name")
    hint = _session_hint(os.environ)
    if (not canonical_session_uuid(sid) or (sid != hint and
            (sys.platform != "win32" or "MUSE_SESSION_ID" in os.environ or "MUSE_THREAD_ID" in os.environ))
            or event not in ("SessionStart", "SessionEnd", "UserPromptSubmit", "PostToolUse", "PreLLMCall")):
        return
    if event in ("PostToolUse", "PreLLMCall") and not _drain_pending(sid):
        return
    if not may_enroll("muse", payload):
        return
    record = _native_record(sid)
    pid = _registered_pid(record, sid)
    windows_tui = pid is None and sys.platform == "win32"
    if windows_tui:
        pid = _windows_tui_owner(sid)
    if not pid and identity and event == "SessionStart":
        text = identity(payload)
        if text:
            emit({"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}})
        return
    if not pid or not _ancestor(pid):
        return
    birth = proc.proc_start(pid)
    if not birth:
        return
    directory = _legs()
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = directory / f"{sid}.json"
    queue = directory / f"{sid}.queue"
    with _lock(sid):
        owner = _owner(sid)
        if owner and (owner["pid"] != pid or owner["proc_start"] != birth):
            return
        if event == "SessionEnd":
            if owner:
                _retire(path)
            return
        if not owner and not _write_leg(sid, pid, birth, record, windows_tui):
            return
        parts = []
        row = _read(path)
        if identity and event in ("SessionStart", "UserPromptSubmit") and not row.get("announced"):
            _replace_bytes(path, json.dumps({**row, "announced": True}).encode())
            text = identity(payload)
            if text:
                parts.append(text)
        claim = None
        matching = []
        # invariant: UserPromptSubmit fires once per user turn; a message queued mid-turn arrives on PostToolUse.
        # A goal-snooze expiry starts a turn with no UserPromptSubmit; its first hook is PreLLMCall, whose additionalContext reaches the model (docs/research/muse-comms/2026-12-01-goal-snooze-wake-probe/synthesis.md).
        if event in ("UserPromptSubmit", "PostToolUse", "PreLLMCall") and queue.is_file():
            messages, unparseable = [], []
            for line in queue.read_bytes().splitlines():
                try:
                    message = json.loads(line)
                except ValueError:
                    message = None
                if isinstance(message, dict):
                    messages.append(message)
                elif line.strip():
                    unparseable.append(line)
            if messages or unparseable:
                claim = _preserve(queue, "claimed")
                if unparseable:
                    _replace_bytes(claim.parent / f"{sid}.{uuid.uuid4()}.unparseable", b"\n".join(unparseable) + b"\n")
                for m in messages:
                    if (isinstance(m, dict) and m.get("pid") == pid and m.get("proc_start") == birth
                            and isinstance(m.get("text"), str)):
                        matching.append(m)
                    elif _msg_id(m):
                        _move_custody(_msg_id(m), "queued", "stranded", m)
                parts.extend(f"[unimatrix from {m['from']}] {m['text']}" for m in matching)
        if parts:
            emit({"hookSpecificOutput": {"hookEventName": event, "additionalContext": "\n\n".join(parts)}})
        for m in matching:
            if _msg_id(m):
                _move_custody(_msg_id(m), "queued", "delivered", m)
                observed_state.write_seen(_msg_id(m), "muse", sid)
        if claim:
            claim.unlink()


def register_identity(payload, engine_root, engine_error=None) -> "str | None":
    """Register the root (provider muse) and return its address-and-send-command text; None for a worker or subagent."""
    sid = payload.get("session_id")
    if not may_enroll("muse", payload):
        return None
    raw = f"muse-{sid}"
    error = engine_error
    if not error:
        try:
            root = Path(engine_root)
            if not root.is_absolute() or not (root / "coordinator_core" / "_engine_stamp").read_bytes():
                raise ValueError(f"engine root {engine_root} is not a stamped engine checkout")
            if str(root) not in sys.path:
                sys.path.insert(0, str(root))
            from coordinator_core.session import external_registry
            cwd = payload.get("cwd")
            record = external_registry.register_current(
                {**payload, "cwd": cwd if isinstance(cwd, str) and Path(cwd).is_absolute() else os.getcwd(),
                 "provider": "muse", "hook_event_name": "SessionStart"})
            if record.get("address_version") != 1:
                return None
            if paths.safe_alias(record.get("name")):
                name = roster_row(sid)["name"]
                return identity_context(record["name"] if name == raw else name)
            error = f"engine row carries no routable name: {record.get('name')!r}"
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
    return identity_context(raw, degraded=error)
