"""Grok host adapter for Unimatrix: registry discovery and an agent-mail inbox.

Peer text is not a user prompt. `deliver` writes it for a listener this session
started, and never resumes `grok -p` or types into the TUI.

Uses _unimatrix.proc.parent_pid (macOS libproc / Linux /proc / Windows Toolhelp) — zero `ps` spawns.
"""
from __future__ import annotations

import asyncio
import functools
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
from pathlib import Path

from _unimatrix import paths as _paths
from _unimatrix import proc as _proc
from _unimatrix.session_role import may_enroll



def grok_home() -> Path:
    """Grok state dir: $GROK_HOME, else ~/.grok."""
    return Path(os.environ.get("GROK_HOME") or Path.home() / ".grok")


def grok_binary(home=None) -> str:
    """The GROK_BIN environment variable, else grok on PATH, else <grok home>/bin/grok(.exe)."""
    configured = os.environ.get("GROK_BIN")
    if configured:
        return shutil.which(configured) or configured
    found = shutil.which("grok")
    if found:
        return found
    name = "grok.exe" if os.name == "nt" else "grok"
    return str(Path(home) if home else grok_home()) + os.sep + "bin" + os.sep + name


def _clean(value) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "-", str(value)).strip("-")


def _repo_base(cwd) -> str:
    """The cleaned name of the enclosing git root of `cwd`, else of `cwd` itself."""
    base = str(cwd).replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
    path = Path(cwd)
    if path.is_absolute():
        try:
            root = next((p for p in (path, *path.parents) if (p / ".git").exists()), None)
        except OSError:
            root = None
        if root is not None and root.name:
            base = root.name
    return _clean(base) or "session"


def _box_suffix(box_fn=None) -> str:
    box = _clean((box_fn or _paths.local_box)())
    return f".{box}" if box else ""


def bare_peer_name(session_id, cwd, ordinal=1) -> str:
    """grok-<repo>, or grok-<repo>-<ordinal> past the first: the pre-box-suffix name, kept as an alias."""
    base = f"grok-{_repo_base(cwd)}"
    return base if ordinal <= 1 else f"{base}-{ordinal}"


def peer_name(session_id, cwd, ordinal=1, box_fn=None) -> str:
    """grok-<repo>.<box>, or grok-<repo>-<ordinal>.<box> past the first; repo is the enclosing git root's name, else the cwd's."""
    return bare_peer_name(session_id, cwd, ordinal) + _box_suffix(box_fn)


def legacy_peer_name(session_id, cwd, box_fn=None) -> str:
    """grok-<repo>-<first 8 of session id>-on-<box>: the pre-short name, kept as an alias."""
    box = (box_fn or _paths.local_box)()
    return f"grok-{_repo_base(cwd)}-{session_id[:8]}-on-{_clean(box)}"


def coordinator_worker(env=None):
    env = os.environ if env is None else env
    return bool(env.get("COORDINATOR_PARENT_SESSION_ID", "").strip()
                or env.get("COORDINATOR_AGENT_WORKER", "").lower() in ("1", "true", "yes")
                or env.get("COORDINATOR_AGENT_ROLE", "").strip() not in ("", "em"))


@functools.lru_cache(maxsize=512)
def _worker_at_birth(pid, birth):
    try:
        import psutil
    except ImportError:
        return False
    try:
        return coordinator_worker(psutil.Process(pid).environ())
    except (OSError, psutil.Error):
        return False


def _worker_pid(pid):
    if pid == os.getpid():
        return coordinator_worker()
    try:
        return _worker_at_birth(pid, _proc.proc_start(pid))
    except OSError:
        return False


@functools.lru_cache(maxsize=32)
def _long_cwd_group(sessions, cwd, stamp):
    for marker in sessions.glob("*/.cwd"):
        try:
            if marker.read_text(encoding="utf-8").rstrip("\r\n") == cwd:
                return marker.parent
        except OSError:
            continue
    return None


@functools.lru_cache(maxsize=512)
def _subagent_summary(path, session_id, stamp, size):
    try:
        row = json.loads(path.read_bytes())
        return (row["info"]["id"] == session_id
                and row.get("session_kind") in ("subagent", "subagent_fork", "subagent_resume"))
    except (OSError, ValueError, KeyError, TypeError):
        return False


def native_subagent(home, cwd, session_id):
    if _resumable_path(home, session_id) is None or not cwd:
        return False
    path = session_updates_path(home, cwd, session_id).with_name("summary.json")
    try:
        if len(path.parent.parent.name) > 255:
            sessions = Path(home) / "sessions"
            group = _long_cwd_group(sessions, str(cwd), sessions.stat().st_mtime_ns)
            if group is None:
                return False
            path = group / session_id / "summary.json"
        stat = path.stat()
        return _subagent_summary(path, session_id, stat.st_mtime_ns, stat.st_size)
    except OSError:
        return False


def native_session_kind(home, cwd, session_id) -> str | None:
    """The `session_kind` grok's own summary.json records for the session, "" when it records none, None when there is
    no readable summary for this id yet."""
    if _resumable_path(home, session_id) is None or not cwd:
        return None
    path = session_updates_path(home, cwd, session_id).with_name("summary.json")
    try:
        if len(path.parent.parent.name) > 255:
            sessions = Path(home) / "sessions"
            group = _long_cwd_group(sessions, str(cwd), sessions.stat().st_mtime_ns)
            if group is None:
                return None
            path = group / session_id / "summary.json"
        row = json.loads(path.read_bytes())
        if row["info"]["id"] != session_id:
            return None
        kind = row.get("session_kind")
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
    return kind if isinstance(kind, str) else ""


def _root_em(home, cwd, session_id, pid) -> bool:
    """True when session_role proves the live grok session an EM: a readable summary with no subagent `session_kind` and no worker mark on its process."""
    kind = native_session_kind(home, cwd, session_id)
    return may_enroll("grok", {"session_id": session_id, "session_kind": kind or "", "summary_readable": kind is not None},
                      {}, agent_worker=bool(_worker_pid(pid)))


def _birth_key(pid) -> tuple[int, int]:
    """Sort key by process birth; a pid whose start cannot be read sorts after every readable one."""
    try:
        stamp = _proc.proc_start(pid)
        return (0, int(stamp))
    except (OSError, ValueError):
        return (1, 0)


def discover_peers(home=None, pid_alive=None, taken_names=(), taken_targets=(), box_fn=None, *,
                   held_names=None) -> list[dict]:
    """Peers for every live row of active_sessions.json: vendor grok, target the session id, cwd the row's.

    Names are grok-<repo>.<box> by process birth, then -2, -3; the bare name and the legacy long name ride in `aliases`."""
    try:
        rows = json.loads((Path(home) if home else grok_home()).joinpath("active_sessions.json")
                          .read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(rows, list):
        return []
    alive = pid_alive or _proc.pid_alive
    eligible, seen = [], set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        sid, cwd, pid = row.get("session_id"), row.get("cwd"), row.get("pid")
        if (not isinstance(sid, str) or not sid or not isinstance(cwd, str) or not cwd
                or type(pid) is not int or sid in taken_targets or sid in seen or not alive(pid)
                or native_subagent(home or grok_home(), cwd, sid) or not _root_em(home or grok_home(), cwd, sid, pid)):
            continue
        seen.add(sid)
        eligible.append((sid, cwd, pid))
    groups = {}
    for sid, cwd, pid in eligible:
        groups.setdefault(_repo_base(cwd), []).append((_birth_key(pid), sid, cwd))
    named = {}
    suffix = _box_suffix(box_fn)
    taken = set(taken_names)
    held_names = held_names or {}
    for repo, members in groups.items():
        members.sort(key=lambda m: (m[0], m[1]))
        base = f"grok-{repo}"
        for _, sid, _ in members:
            held = held_names.get(sid)
            if not isinstance(held, str):
                continue
            stem = held[:-len(suffix)] if suffix and held.endswith(suffix) else held
            if stem == base or re.fullmatch(re.escape(base) + r"-[0-9]+", stem):
                held = stem + suffix
                if held not in taken:
                    named[sid] = held
                    taken.add(held)
    for repo, members in groups.items():
        ordinal = 0
        for _, sid, cwd in members:
            if sid in named:
                continue
            while True:
                ordinal += 1
                name = peer_name(sid, cwd, ordinal, box_fn=box_fn)
                if name not in taken:
                    break
            named[sid] = name
            taken.add(name)
    return [{"name": named[sid], "vendor": "grok", "target": sid, "cwd": cwd, "pid": pid,
             "aliases": [named[sid][:-len(suffix)] if suffix else named[sid],
                         legacy_peer_name(sid, cwd, box_fn=box_fn)]}
            for sid, cwd, pid in eligible]


def own_session(home=None, pid_alive=None, parent_of=None, start=None, max_depth: int = 16, box_fn=None):
    """Which Grok session is this shell? Live registry peer whose pid is an ancestor of `start`, else None."""
    try:
        rows = json.loads((Path(home) if home else grok_home()).joinpath("active_sessions.json")
                          .read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(rows, list):
        return None
    by_pid = {}
    live = {p["target"]: p for p in discover_peers(home, pid_alive, box_fn=box_fn)}
    for row in rows:
        if isinstance(row, dict) and type(row.get("pid")) is int and row.get("session_id") in live:
            by_pid[row["pid"]] = live[row["session_id"]]
    if not by_pid:
        return None
    step = parent_of or _proc.parent_pid
    pid, seen = os.getpid() if start is None else start, set()
    for _ in range(max_depth):
        if pid in by_pid:
            return by_pid[pid]
        if pid is None or pid in seen:
            return None
        seen.add(pid)
        pid = step(pid)
    return None


def _rows_from(registry):
    """Registry rows. A dict is one row, a session-id map, or {"sessions": [...]}."""
    if isinstance(registry, list):
        return registry
    if not isinstance(registry, dict):
        return []
    if isinstance(registry.get("sessions"), list):
        return registry["sessions"]
    if isinstance(registry.get("session_id"), str):
        return [registry]
    rows = []
    for sid, row in registry.items():
        if isinstance(sid, str) and isinstance(row, dict):
            rows.append({"session_id": sid, **row})
    return rows


def _read_rows(home=None):
    try:
        rows = json.loads((Path(home) if home else grok_home()).joinpath("active_sessions.json")
                          .read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return rows if isinstance(rows, list) else []


def worker_target(home, cwd, session_id):
    for row in _read_rows(home):
        if isinstance(row, dict) and row.get("session_id") == session_id:
            if type(row.get("pid")) is int and _worker_pid(row["pid"]):
                return True
            if isinstance(row.get("cwd"), str) and row["cwd"]:
                cwd = row["cwd"]
    return native_subagent(home, cwd, session_id)


def _registry_map(registry, session_id=None, tty_of=None):
    """session id -> {pid, tty}. `tty_of(pid)` fills a missing tty for `session_id` only."""
    out = {}
    for row in _rows_from(registry):
        if not isinstance(row, dict):
            continue
        sid, pid = row.get("session_id"), row.get("pid")
        if not isinstance(sid, str) or not sid or type(pid) is not int:
            continue
        tty = row.get("tty") if isinstance(row.get("tty"), str) and row.get("tty") else None
        if tty is None and tty_of is not None and sid == session_id:
            found = tty_of(pid)
            tty = found if isinstance(found, str) and found else None
        out[sid] = {"pid": pid, "tty": tty}
    return out


def live_holder(session_id, registry, is_live_grok):
    """{"pid", "tty"} when `registry` has a live grok for `session_id`, else None.

    `is_live_grok(pid)` is the only liveness check. This function does no I/O.
    """
    if not isinstance(session_id, str) or not session_id or not isinstance(registry, dict):
        return None
    for row in _rows_from(registry):
        if not isinstance(row, dict) or row.get("session_id") != session_id:
            continue
        pid, tty = row.get("pid"), row.get("tty")
        if type(pid) is not int or not isinstance(tty, str) or not tty:
            return None
        if not is_live_grok(pid):
            return None
        return {"pid": pid, "tty": tty}
    return None


def _process_name(pid):
    if os.name == "nt":
        argv = ["tasklist", "/FI", f"PID eq {int(pid)}", "/FO", "CSV", "/NH"]
    else:
        argv = ["ps", "-o", "comm=", "-p", str(int(pid))]
    try:
        out = subprocess.run(argv, capture_output=True, text=True, timeout=5,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout.strip()
    except (OSError, ValueError, subprocess.SubprocessError):
        return ""
    if os.name == "nt":
        return out.split('"', 2)[1] if out.startswith('"') else ""
    return out.replace("\\", "/").rsplit("/", 1)[-1]


def _default_is_live_grok(pid):
    """True when `pid` is alive and its process name is grok."""
    if not _proc.pid_alive(pid):
        return False
    return _process_name(pid).lower() in {"grok", "grok.exe"}


def _default_tty_of(pid):
    """Controlling tty of `pid` (`/dev/...`), else None. Linux reads /proc; other POSIX uses `ps`."""
    if os.name == "nt":
        return None
    if sys.platform.startswith("linux"):
        try:
            target = os.readlink(f"/proc/{int(pid)}/fd/0")
        except (OSError, ValueError):
            return None
        return target if target.startswith("/dev/") else None
    try:
        out = subprocess.run(["ps", "-o", "tty=", "-p", str(int(pid))], capture_output=True, text=True,
                             timeout=5, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout.strip()
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    if not out or out in {"?", "??"}:
        return None
    return out if out.startswith("/") else "/dev/" + out


REFUSE_USER_SUBMIT = "not handed off: refusing to submit a peer message as the user"
NOT_LISTENING = "not handed off: grok session is not listening for agent mail"


@functools.lru_cache(maxsize=None)
def _trailer_pattern() -> "re.Pattern[str]":
    """The reply trailer wrap_inbound appends (POSIX and PowerShell forms share this text)."""
    return re.compile(r"\n\nFrom agent .+?, not the PM\. Never answer them in plain text to the human at "
                      r"your keyboard\. Reply to them with: ", re.DOTALL)


def shown_line(text: str) -> str:
    """The one `UNIMATRIX-AGENT-MAIL [sender] body` line a Grok session shows for `text`.

    invariant: only the LAST `\\n\\nFrom agent ` suffix that matches the wrap_inbound trailer is cut,
    so a body quoting "From agent" mid-text survives."""
    at = text.rfind("\n\nFrom agent ")
    if at >= 0 and _trailer_pattern().match(text, at):
        text = text[:at]
    return "UNIMATRIX-AGENT-MAIL " + text.replace("\r", " ").replace("\n", "\\n")

@functools.lru_cache(maxsize=None)
def _msg_id_pattern() -> "re.Pattern[str]":
    """Message-id pattern, compiled on first use so import stays inert."""
    return re.compile(r"[0-9a-f]{32}")


def _resumable_path(home, session_id):
    """Marker path for one session, or None when `session_id` is not a single path segment."""
    if not isinstance(session_id, str) or not session_id or session_id in {".", ".."}:
        return None
    if any(sep in session_id for sep in ("/", "\\", "\x00")):
        return None
    return Path(home) / "unimatrix-resumable" / f"{session_id}.json"


def mark_resumable(home, session_id, cwd):
    """Record that `session_id` was launched with `--dangerously-skip-permissions` and no TUI."""
    path = _resumable_path(home, session_id)
    if path is None:
        raise ValueError(f"session id is not a marker name: {session_id!r}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"session_id": session_id, "cwd": cwd,
                                 "launch": "grok --dangerously-skip-permissions"}), encoding="utf-8")


def launch_argv(binary, cwd, text):
    """Headless launch. No `-r`, no TUI: the json stdout names the session a later resume targets."""
    return [binary, "--dangerously-skip-permissions", "-p", text, "--cwd", cwd, "--output-format", "json"]


def session_id_from_launch(stdout):
    """Session id printed by a headless launch, else None."""
    try:
        obj = json.loads(stdout)
    except (TypeError, ValueError):
        return None
    if not isinstance(obj, dict):
        return None
    for key in ("sessionId", "session_id"):
        value = obj.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def record_launch(home, stdout, cwd):
    """Mark the session a launch stdout names. None when the stdout has no session id."""
    session_id = session_id_from_launch(stdout)
    if session_id is None or coordinator_worker() or native_subagent(home, cwd, session_id):
        return None
    mark_resumable(home, session_id, cwd)
    return session_id


def session_updates_path(home, cwd, session_id):
    """updates.jsonl for one grok session. The directory name is the cwd, quoted."""
    quoted = urllib.parse.quote(str(cwd), safe="")
    return Path(home) / "sessions" / quoted / session_id / "updates.jsonl"


def chunk_recorded(home, cwd, session_id, text):
    """True when that session's updates.jsonl has a user_message_chunk containing `text`."""
    if not isinstance(text, str) or not text:
        return False
    try:
        lines = session_updates_path(home, cwd, session_id).read_text(encoding="utf-8").splitlines()
    except OSError:
        return False
    for line in lines:
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        update = (obj.get("params") or {}).get("update") if isinstance(obj.get("params"), dict) else None
        if not isinstance(update, dict) or update.get("sessionUpdate") != "user_message_chunk":
            continue
        content = update.get("content")
        body = content.get("text") if isinstance(content, dict) else None
        if isinstance(body, str) and text in body:
            return True
    return False


def receipt(session_id):
    """The only success value: a user_message_chunk was read back for this session."""
    return {"user_message_chunk": True, "session_id": session_id, "msg_id": str(uuid.uuid4())}


def inbox_root(home, session_id):
    """Directory for one session's agent mail, or None when `session_id` is not a single path segment."""
    if not isinstance(session_id, str) or not session_id or session_id in {".", ".."}:
        return None
    if any(sep in session_id for sep in ("/", "\\", "\x00")):
        return None
    return Path(home) / "unimatrix-inbox" / session_id


def _listener_info(root):
    """`{"port", "token"}` from a live listener file, else None."""
    try:
        info = json.loads((root / "listener.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    port, token = info.get("port") if isinstance(info, dict) else None, info.get("token") if isinstance(info, dict) else None
    if type(port) is not int or port <= 0 or port > 65535 or not isinstance(token, str) or not token:
        return None
    return {"port": port, "token": token}


def _process_session_ids(home, session_id) -> list:
    """Every other session id the registry holds for `session_id`'s pid, oldest row first."""
    rows = [r for r in _read_rows(home) if isinstance(r, dict) and isinstance(r.get("session_id"), str)]
    pid = next((r["pid"] for r in rows if r["session_id"] == session_id and type(r.get("pid")) is int), None)
    return [r["session_id"] for r in rows if pid is not None and r.get("pid") == pid and r["session_id"] != session_id]


def _accepts(info) -> bool:
    try:
        socket.create_connection(("127.0.0.1", info["port"]), timeout=0.25).close()
    except OSError:
        return False
    return True


def listening_root(home, session_id):
    """The inbox directory whose live listener takes this session's mail, or None when none accepts.

    trap: a Grok process that opens a second session keeps its one listener under the first id, so a session
    with no listener of its own is served by the listener of another session of the same pid."""
    for sid in (session_id, *_process_session_ids(home, session_id)):
        root = inbox_root(home, sid)
        info = _listener_info(root) if root is not None else None
        if info is not None and _accepts(info):
            return root
    return None


WAKE_PROMPT = ("Unimatrix: messages are waiting for you. Read them, then answer each sender with "
               "the unimatrix-send command from your session context.")
WAKE_INFLIGHT_SECS = 300
WAKE_MAX_TURNS = "8"


def resume_argv(binary, cwd, session_id) -> list:
    """Headless resume of an existing session (`-r <id> -p`); the fixed wake prompt is the only prompt."""
    return [binary, "--dangerously-skip-permissions", "-r", session_id, "-p", WAKE_PROMPT, "--cwd", cwd,
            "--max-turns", WAKE_MAX_TURNS, "--output-format", "json"]


def _wake_launch(argv, log_path) -> int:
    """Start `argv` detached from this process, admitted through spawn_admission; returns the child pid."""
    from _unimatrix import spawn_admission
    admission = spawn_admission.admit_before_spawn("unimatrix-grok-wake", 1.5)
    if not admission.admitted:
        raise OSError(f"not admitted: {admission.reason}")
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "ab") as log:
        child = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=log, stderr=log, close_fds=True,
                                 start_new_session=sys.platform != "win32",
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    spawn_admission.register_spawn(admission, child)
    return child.pid


def _wake_cwd(home, session_id) -> "str | None":
    """The working directory a session resumes in: its registry row, else its resumable marker."""
    for row in _read_rows(home):
        if isinstance(row, dict) and row.get("session_id") == session_id and isinstance(row.get("cwd"), str) and row["cwd"]:
            return row["cwd"]
    path = _resumable_path(home, session_id)
    try:
        cwd = json.loads(path.read_text(encoding="utf-8")).get("cwd") if path is not None else None
    except (OSError, ValueError, AttributeError):
        return None
    return cwd if isinstance(cwd, str) and cwd else None


def _process_live(home, session_id, alive) -> bool:
    """True when the registry holds a live pid for this session or another session of the same process."""
    rows = [r for r in _read_rows(home) if isinstance(r, dict)]
    ids = {session_id, *_process_session_ids(home, session_id)}
    return any(r.get("session_id") in ids and alive(r.get("pid")) for r in rows)


def _evict_stale_wake_marker(marker, seen) -> bool:
    """Move a stale wake marker aside atomically; True when the moved file was not the one `seen`."""
    import time
    if seen is None:
        return False
    aside = marker.with_name(f"{marker.name}.{os.getpid()}.{time.monotonic_ns()}.stale")
    try:
        os.rename(marker, aside)
    except OSError:
        return False
    try:
        taken = aside.read_text(encoding="utf-8")
    except OSError:
        taken = seen
    if taken != seen:
        try:
            os.link(aside, marker)
        except OSError:
            pass
    try:
        aside.unlink()
    except OSError:
        pass
    return taken != seen


def wake(home, session_id, *, launcher=None, which=None, now=None, alive=None) -> dict:
    """Wake an idle Grok session whose mail is queued: a detached headless `grok -r <id> -p` turn.

    A session a listener or a live process still serves is never woken (`"live": True` in the
    refusal): its own prompt drains the inbox. A wake already running for the session (marker pid
    alive, started under WAKE_INFLIGHT_SECS ago) is not doubled.

    Returns {"woke": True, "pid": n} or {"woke": False, "reason": text[, "live": True]}; never raises.
    """
    import time
    alive = alive or _proc.pid_alive
    root = inbox_root(home, session_id)
    if root is None:
        return {"woke": False, "reason": f"not an inbox name: {session_id!r}"}
    try:
        if listening_root(home, session_id) is not None:
            return {"woke": False, "reason": "session live: its listener drains the inbox", "live": True}
        if _process_live(home, session_id, alive):
            return {"woke": False, "reason": "session process live: its next prompt drains the inbox", "live": True}
        cwd = _wake_cwd(home, session_id)
        if cwd is None:
            return {"woke": False, "reason": "no recorded working directory to resume in"}
        marker = root.with_name(f"{session_id}.wake.json")
        clock = (now or time.time)()
        stale = None
        try:
            stale = marker.read_text(encoding="utf-8")
            row = json.loads(stale)
            if (isinstance(row, dict) and clock - float(row.get("ts", 0)) < WAKE_INFLIGHT_SECS
                    and alive(row.get("pid"))):
                return {"woke": False, "reason": "wake already in flight", "pid": row["pid"]}
        except (OSError, ValueError, TypeError):
            pass
        exe = (which or shutil.which)(grok_binary(home))
        if not exe:
            return {"woke": False, "reason": "grok not found"}
        argv = resume_argv(exe, cwd, session_id)
        if _evict_stale_wake_marker(marker, stale):
            return {"woke": False, "reason": "wake already in flight"}
        root.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            return {"woke": False, "reason": "wake already in flight"}
        except OSError as exc:
            return {"woke": False, "reason": f"wake claim failed: {exc}"}
        with os.fdopen(fd, "w", encoding="utf-8") as claim:
            claim.write(json.dumps({"pid": os.getpid(), "ts": clock}))
        try:
            pid = (launcher or _wake_launch)(argv, root.with_name(f"{session_id}.wake.log"))
        except OSError as exc:
            try:
                marker.unlink()
            except OSError:
                pass
            return {"woke": False, "reason": f"launch failed: {exc}"}
        try:
            marker.write_text(json.dumps({"pid": pid, "ts": clock}), encoding="utf-8")
        except OSError:
            pass
        return {"woke": True, "pid": pid}
    except Exception as exc:  # noqa: BLE001 - the wake is best effort; the queued receipt stands
        return {"woke": False, "reason": f"wake failed: {exc}"}


def _queued_receipt(home, session_id, queued) -> dict:
    """`queued` with `idle` and `woke` set; a session something live serves is not marked idle."""
    result = wake(home, session_id)
    if not result.pop("live", False):
        queued["idle"] = True
    queued["woke"] = result
    return queued


def post_agent_mail(home, session_id, text, sender=None) -> "dict | str":
    """Hand `text` to the session's listener, or queue it durably when none accepts.

    The file is the message: `{msg_id, role, text, sender, queued_at}`. The socket line is only the
    listener token and the id, so a peer payload is never a user prompt and never a keystroke. The
    pending file is never deleted here or by the listener: only `confirm_started` removes it, once a
    turn carrying it has started.
    """
    root = inbox_root(home, session_id)
    if root is None:
        return "not handed off: session id is not an inbox name"
    if not isinstance(text, str) or not text:
        return "not handed off: empty peer message"
    info = _listener_info(root)
    if info is None:
        root = listening_root(home, session_id) or root
        info = _listener_info(root)
    msg_id = uuid.uuid4().hex
    pending = root / "pending"
    pending.mkdir(parents=True, exist_ok=True)
    path = pending / f"{msg_id}.json"
    record = {"msg_id": msg_id, "role": "agent", "text": text, "sender": sender, "queued_at": time.time()}
    path.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
    queued = {"queued": True, "msg_id": msg_id, "custody": str(path), "delivers_on": "next-prompt"}
    if info is None:
        return _queued_receipt(home, session_id, queued)
    try:
        with socket.create_connection(("127.0.0.1", info["port"]), timeout=2) as conn:
            conn.sendall(f"{info['token']} {msg_id}\n".encode())
            conn.shutdown(socket.SHUT_WR)
            ack = b""
            while b"\n" not in ack and len(ack) < 16:
                chunk = conn.recv(16)
                if not chunk:
                    break
                ack += chunk
    except OSError:
        return _queued_receipt(home, session_id, queued)
    if ack.startswith(b"ok"):
        return {"written": True, "msg_id": msg_id, "channel": "agent-inbox"}
    return _queued_receipt(home, session_id, queued)


class AgentInbox:
    """Local listener. `on_line` receives one display line per accepted message.

    invariant: accepting or replaying a message never removes its pending file; only
    `confirm_started` does, once a turn carrying it has started."""

    def __init__(self, home, session_id, on_line=None) -> None:
        self.root = inbox_root(home, session_id)
        if self.root is None:
            raise ValueError(f"session id is not an inbox name: {session_id!r}")
        self.on_line = on_line
        self.token = secrets.token_hex(16)
        self.lines = []
        self._stop = threading.Event()
        self._sock = None
        self._thread = None

    def start(self) -> "AgentInbox":
        pending = self.root / "pending"
        pending.mkdir(parents=True, exist_ok=True)
        self._replay_pending(pending)
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        sock.listen(16)
        sock.settimeout(0.2)
        self._sock = sock
        info = {"port": sock.getsockname()[1], "token": self.token}
        target = self.root / "listener.json"
        tmp = self.root / "listener.json.tmp"
        tmp.write_text(json.dumps(info), encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, target)
        os.chmod(target, 0o600)
        self._thread = threading.Thread(target=self._serve, name="unimatrix-grok-inbox", daemon=True)
        self._thread.start()
        return self

    def _replay_pending(self, pending) -> None:
        """Display each queued file through `on_line`; the files stay pending."""
        for path in sorted(pending.glob("*.json")):
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            text = record.get("text") if isinstance(record, dict) else None
            if not isinstance(text, str) or record.get("role") != "agent":
                continue
            shown = _display_line(record)
            self.lines.append(shown)
            if self.on_line is not None:
                self.on_line(shown)

    def _serve(self):
        while not self._stop.is_set():
            try:
                conn, _addr = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            self._accept(conn)

    def _accept(self, conn) -> None:
        with conn:
            conn.settimeout(2)
            try:
                data = b""
                while b"\n" not in data and len(data) < 256:
                    chunk = conn.recv(256)
                    if not chunk:
                        break
                    data += chunk
                token, _, msg_id = data.split(b"\n", 1)[0].decode().partition(" ")
                if not secrets.compare_digest(token, self.token) or _msg_id_pattern().fullmatch(msg_id) is None:
                    conn.sendall(b"no\n")
                    return
                path = self.root / "pending" / f"{msg_id}.json"
                record = json.loads(path.read_text(encoding="utf-8"))
                text = record.get("text") if isinstance(record, dict) else None
                if not isinstance(text, str) or record.get("role") != "agent":
                    conn.sendall(b"no\n")
                    return
                shown = _display_line(record)
                self.lines.append(shown)
                if self.on_line is not None:
                    self.on_line(shown)
                conn.sendall(b"ok\n")
            except (OSError, UnicodeError, ValueError):
                try:
                    conn.sendall(b"no\n")
                except OSError:
                    pass

    def stop(self) -> None:
        self._stop.set()
        sock, self._sock = self._sock, None
        if sock is not None:
            sock.close()
        if self._thread is not None:
            self._thread.join(timeout=2)
        try:
            (self.root / "listener.json").unlink()
        except OSError:
            pass


def _lock_shown(root):
    """Exclusive lock around the shown spool. One inode, so a rename cannot drop a line."""
    root.mkdir(parents=True, exist_ok=True)
    fh = open(root / "shown.lock", "a+b")
    if os.name == "nt":
        import msvcrt
        fh.seek(0)
        if fh.read(1) == b"":
            fh.write(b" ")
            fh.flush()
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
    else:
        import fcntl
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
    return fh


def _unlock_shown(fh):
    if os.name == "nt":
        import msvcrt
        fh.seek(0)
        try:
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
    fh.close()


SHOWN_BOUND_S = 600
OFFER_MAX_BYTES = 32_000
TOOL_OFFER_MAX_CHARS = 9_000
OWN_POST_TOOL_RUN = "global/unimatrix-agent-mail:post_tool_use"
SHOWN_KEEP = 500
UPDATES_TAIL_BYTES = 1 << 20


def _display_line(record) -> str:
    """The display line for a pending record; a migrated legacy record carries its own `line`."""
    line = record.get("line")
    return line if isinstance(line, str) and line else shown_line(record["text"])


def _group_roots(home, session_id) -> list:
    """Inbox roots of `session_id` and of every other session id of its process that has mail state."""
    roots = []
    for sid in (session_id, *_process_session_ids(home, session_id)):
        root = inbox_root(home, sid)
        if root is not None and ((root / "pending").is_dir() or (root / "shown.jsonl").is_file()):
            roots.append(root)
    return roots


def _read_json(path) -> "object | None":
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _pending_records(root) -> list:
    """`(path, record, sort_key)` for each readable agent record in `root/pending`, oldest first."""
    out = []
    for path in (root / "pending").glob("*.json"):
        record = _read_json(path)
        if not isinstance(record, dict) or record.get("role") != "agent" or not isinstance(record.get("text"), str):
            continue
        try:
            mtime = path.stat().st_mtime_ns / 1e9
        except OSError:
            continue
        queued = record.get("queued_at")
        stamp = queued if isinstance(queued, (int, float)) and not isinstance(queued, bool) else mtime
        seq = record.get("seq") if type(record.get("seq")) is int else 0
        out.append((path, record, (stamp, seq, path.name)))
    out.sort(key=lambda item: item[2])
    return out


def _shown_rows(root) -> list:
    """Parsed JSON rows of `root/shown.jsonl`; lines that are not a JSON object are skipped."""
    try:
        lines = (root / "shown.jsonl").read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    rows = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _migrate_legacy(root) -> None:
    """Turn each plain-text line of `shown.jsonl` into a pending record and keep only JSON rows. Caller holds the lock.

    A legacy line never had a proven turn, so it is mail again; it has no sender and no `queued_at`."""
    path = root / "shown.jsonl"
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    keep, legacy = [], []
    for line in lines:
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            row = None
        (keep if isinstance(row, dict) else legacy).append(line)
    if not legacy:
        return
    pending = root / "pending"
    pending.mkdir(parents=True, exist_ok=True)
    for seq, line in enumerate(legacy):
        msg_id = uuid.uuid4().hex
        record = {"msg_id": msg_id, "role": "agent", "text": line, "line": line, "sender": None, "seq": seq}
        (pending / f"{msg_id}.json").write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
    _write_atomic(path, "".join(line + "\n" for line in keep))


def _write_atomic(path, text) -> None:
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def offer_mail(home, session_id, prompt_id) -> "str | None":
    """Display lines of every pending message for the session and the other ids of its process, oldest first.

    Records the offer (`offered.json`: prompt id and message ids) in each root so a later Stop can prove the
    round ran. One offer stops at OFFER_MAX_BYTES but always carries one message; the rest goes at the next Stop.
    A pending file whose id already has a shown row is removed, not offered. None when nothing is pending or
    a spool lock failed."""
    found = []
    roots = _group_roots(home, session_id)
    for root in roots:
        try:
            fh = _lock_shown(root)
        except OSError:
            continue
        try:
            _migrate_legacy(root)
            done = {row.get("msg_id") for row in _shown_rows(root)}
            for path, record, key in _pending_records(root):
                if path.stem in done:
                    path.unlink(missing_ok=True)
                else:
                    found.append((key, path.stem, _display_line(record), root))
        except OSError:
            continue
        finally:
            _unlock_shown(fh)
    found.sort(key=lambda item: item[0])
    chosen, size = [], 0
    for item in found:
        cost = len(item[2].encode("utf-8")) + 1
        if chosen and size + cost > OFFER_MAX_BYTES:
            break
        chosen.append(item)
        size += cost
    for root in roots:
        ids = [item[1] for item in chosen if item[3] == root]
        try:
            fh = _lock_shown(root)
        except OSError:
            chosen = [item for item in chosen if item[3] != root]
            continue
        try:
            if ids:
                _write_atomic(root / "offered.json", json.dumps({"prompt_id": prompt_id, "msg_ids": ids}))
            else:
                (root / "offered.json").unlink(missing_ok=True)
        except OSError:
            chosen = [item for item in chosen if item[3] != root]
        finally:
            _unlock_shown(fh)
    return "\n".join(item[2] for item in chosen) or None


def _outstanding_ids(root) -> set:
    """Message ids in `root`'s `offered.json` or `tool-offers.json`: offered and not yet judged."""
    ids: set = set()
    offer = _read_json(root / "offered.json")
    if isinstance(offer, dict) and isinstance(offer.get("msg_ids"), list):
        ids.update(i for i in offer["msg_ids"] if isinstance(i, str))
    for entry in _tool_entries(root):
        ids.update(i for i in entry["msg_ids"] if isinstance(i, str))
    return ids


def _tool_entries(root) -> list:
    """Well-formed entries of `root/tool-offers.json`: {tool_use_id, session_id, msg_ids, at}."""
    data = _read_json(root / "tool-offers.json")
    out = []
    for entry in data if isinstance(data, list) else []:
        if isinstance(entry, dict) and isinstance(entry.get("tool_use_id"), str) \
                and isinstance(entry.get("session_id"), str) and isinstance(entry.get("msg_ids"), list) \
                and isinstance(entry.get("at"), (int, float)) and not isinstance(entry.get("at"), bool):
            out.append(entry)
    return out


def _write_tool_entries(root, entries) -> None:
    path = root / "tool-offers.json"
    if entries:
        _write_atomic(path, json.dumps(entries))
    else:
        path.unlink(missing_ok=True)


def offer_tool_mail(home, session_id, tool_use_id, at=None) -> "str | None":
    """Display lines of pending mail not yet offered, for the PostToolUse hook of one tool call.

    invariant: every group root's lock is held from selection to record, so parallel tool calls never offer
    one message twice. A message in `offered.json` or `tool-offers.json` is outstanding and skipped. The
    offer is recorded per root in `tool-offers.json` and stops at TOOL_OFFER_MAX_CHARS; a message that alone
    exceeds it waits for the Stop. `at` defaults to now. None when nothing is offerable."""
    at = time.time() if at is None else at
    held = []
    try:
        for root in _group_roots(home, session_id):
            try:
                held.append((root, _lock_shown(root)))
            except OSError:
                continue
        found = []
        for root, _fh in held:
            try:
                _migrate_legacy(root)
                done = {row.get("msg_id") for row in _shown_rows(root)}
                outstanding = _outstanding_ids(root)
                for path, record, key in _pending_records(root):
                    if path.stem in done:
                        path.unlink(missing_ok=True)
                    elif path.stem not in outstanding:
                        found.append((key, path.stem, _display_line(record), root))
            except OSError:
                continue
        found.sort(key=lambda item: item[0])
        chosen, size = [], 0
        for item in found:
            cost = len(item[2]) + 1
            if cost > TOOL_OFFER_MAX_CHARS:
                continue
            if size + cost > TOOL_OFFER_MAX_CHARS:
                break
            chosen.append(item)
            size += cost
        for root, _fh in held:
            ids = [item[1] for item in chosen if item[3] == root]
            if not ids:
                continue
            try:
                _write_tool_entries(root, [*_tool_entries(root), {"tool_use_id": tool_use_id,
                                                                  "session_id": session_id, "msg_ids": ids, "at": at}])
            except OSError:
                chosen = [item for item in chosen if item[3] != root]
    finally:
        for _root, fh in held:
            _unlock_shown(fh)
    return "\n".join(item[2] for item in chosen) or None


def _row_time(obj, params) -> "float | None":
    """Epoch seconds of an updates.jsonl row: its `timestamp_us`, else `params._meta.agentTimestampMs`."""
    stamp = obj.get("timestamp_us")
    if isinstance(stamp, (int, float)) and not isinstance(stamp, bool):
        return stamp / 1e6
    meta = params.get("_meta") if isinstance(params, dict) else None
    millis = meta.get("agentTimestampMs") if isinstance(meta, dict) else None
    if isinstance(millis, (int, float)) and not isinstance(millis, bool):
        return millis / 1e3
    return None


def _updates_tail(path) -> list:
    """`(update, seconds | None)` for each `update` object in the last UPDATES_TAIL_BYTES of an updates.jsonl.

    [] when unreadable; the time is None when the row carries none."""
    try:
        with open(path, "rb") as fh:
            size = fh.seek(0, os.SEEK_END)
            start = max(0, size - UPDATES_TAIL_BYTES)
            fh.seek(start)
            raw = fh.read()
    except OSError:
        return []
    lines = raw.decode("utf-8", errors="replace").splitlines()
    if start:
        lines = lines[1:]
    updates = []
    for line in lines:
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        params = obj.get("params") if isinstance(obj, dict) else None
        update = params.get("update") if isinstance(params, dict) else None
        if isinstance(update, dict):
            updates.append((update, _row_time(obj, params)))
    return updates


def _session_updates_file(home, session_id) -> "Path | None":
    cwd = _wake_cwd(home, session_id)
    if not cwd:
        return None
    path = session_updates_path(home, cwd, session_id)
    if len(path.parent.parent.name) > 255:
        sessions = Path(home) / "sessions"
        try:
            group = _long_cwd_group(sessions, str(cwd), sessions.stat().st_mtime_ns)
        except OSError:
            return None
        return None if group is None else group / session_id / "updates.jsonl"
    return path


def _round_ran(home, session_ids, prompt_id, lines) -> bool:
    """True when a session's updates.jsonl shows the offer's blocked stop followed by an `agent_*` update.

    The blocked stop is a `hook_execution` for event `stop` and `prompt_id` with a run whose status is
    `blocked` and whose `error` quotes the mail. Text is compared after parsing, not as the raw JSON line."""
    if not prompt_id or not lines:
        return False
    needle = lines[0][:200]
    for sid in session_ids:
        path = _session_updates_file(home, sid)
        if path is None:
            continue
        blocked = False
        for update, _stamp in _updates_tail(path):
            kind = update.get("sessionUpdate")
            if blocked and isinstance(kind, str) and kind.startswith("agent_"):
                return True
            if kind != "hook_execution" or update.get("event_name") != "stop" or update.get("prompt_id") != prompt_id:
                continue
            for run in update.get("runs") or []:
                status = run.get("status") if isinstance(run, dict) else None
                if isinstance(status, dict) and status.get("blocked") is True \
                        and needle in str(status.get("error") or ""):
                    blocked = True
    return False


def _trim_shown(path) -> None:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    if len(lines) > SHOWN_KEEP:
        _write_atomic(path, "".join(line + "\n" for line in lines[-SHOWN_KEEP:]))


def confirm_started(home, session_id, prompt_id, continuing) -> list:
    """Record as shown each offered message whose round is proven to have started; return their ids.

    Proof is `continuing` (the Stop hook was already active) under the offer's own prompt id, or the
    updates.jsonl evidence read by `_round_ran`. Per message the shown row is written first and the pending
    file removed second, so a crash between leaves one row and the next call removes the file. An unproven
    offer stays pending and is offered again."""
    session_ids = [session_id, *_process_session_ids(home, session_id)]
    confirmed = []
    for root in _group_roots(home, session_id):
        offer = _read_json(root / "offered.json")
        ids = offer.get("msg_ids") if isinstance(offer, dict) else None
        offered_prompt = offer.get("prompt_id") if isinstance(offer, dict) else None
        has_offer = isinstance(ids, list) and bool(ids)
        entries = _tool_entries(root)
        if not has_offer and not entries:
            continue
        try:
            fh = _lock_shown(root)
        except OSError:
            continue
        try:
            if has_offer:
                lines = []
                for msg_id in ids:
                    if isinstance(msg_id, str) and _msg_id_pattern().fullmatch(msg_id):
                        record = _read_json(root / "pending" / f"{msg_id}.json")
                        if isinstance(record, dict) and isinstance(record.get("text"), str):
                            lines.append(_display_line(record))
                proven = (bool(continuing) and bool(prompt_id) and offered_prompt == prompt_id) \
                    or _round_ran(home, session_ids, offered_prompt, lines)
                if proven:
                    _record_shown(root, session_id, ids, offered_prompt, confirmed)
                    (root / "offered.json").unlink(missing_ok=True)
            if entries:
                _settle_tool_offers(home, root, _tool_entries(root), True, confirmed)
        except OSError:
            continue
        finally:
            _unlock_shown(fh)
    return confirmed


def _record_shown(root, session_id, msg_ids, prompt_id, recorded, tool_use_id=None) -> None:
    """Shown row, seen receipt, then pending removal for each id; appends the ids newly recorded to `recorded`.

    Caller holds the lock; `recorded` fills as it goes, so an OSError part-way keeps what was written.

    Per message the row is written first and the file removed second, so a crash between leaves one row
    and the next call removes the file."""
    from _unimatrix import observed_state
    done = {row.get("msg_id") for row in _shown_rows(root)}
    shown = root / "shown.jsonl"
    for msg_id in msg_ids:
        if not (isinstance(msg_id, str) and _msg_id_pattern().fullmatch(msg_id)):
            continue
        path = root / "pending" / f"{msg_id}.json"
        record = _read_json(path)
        if msg_id not in done and isinstance(record, dict) and isinstance(record.get("text"), str):
            row = {"msg_id": msg_id, "line": _display_line(record), "prompt_id": prompt_id, "shown_at": time.time()}
            if tool_use_id:
                row["tool_use_id"] = tool_use_id
            with shown.open("a", encoding="utf-8") as out:
                out.write(json.dumps(row, ensure_ascii=False) + "\n")
            observed_state.write_seen(msg_id, "grok", session_id)
            recorded.append(msg_id)
            done.add(msg_id)
        if msg_id in done:
            path.unlink(missing_ok=True)
    _trim_shown(shown)


def _tool_offer_proven(updates, at) -> bool:
    """True when `(update, seconds)` rows show an own post-tool run after `at`, then an `agent_*` update.

    Every own run between them must have succeeded and no turn boundary (`turn_completed` or a
    `user_prompt_submit` hook run) may lie between `at` and that update. A missing time is unproven."""
    started, own_runs = False, 0
    for update, stamp in updates:
        if stamp is not None and stamp <= at:
            continue
        if stamp is None and not started:
            continue
        started = True
        kind, event = update.get("sessionUpdate"), update.get("event_name")
        if kind == "turn_completed" or (kind == "hook_execution" and event == "user_prompt_submit"):
            return False
        if kind == "hook_execution" and event == "post_tool_use":
            for run in update.get("runs") or []:
                if not isinstance(run, dict) or not str(run.get("name") or "").startswith(OWN_POST_TOOL_RUN):
                    continue
                status = run.get("status")
                if stamp is None or not isinstance(status, dict) or status.get("status") != "success":
                    return False
                own_runs += 1
        elif isinstance(kind, str) and kind.startswith("agent_"):
            return own_runs > 0 and stamp is not None
    return False


def _settle_tool_offers(home, root, entries, drop_unproven, confirmed) -> None:
    """Record each proven tool offer as shown and rewrite `tool-offers.json`; unproven entries are
    kept unless `drop_unproven`. Caller holds the lock. Proof reads only the entry's own session's updates."""
    cache: dict = {}
    keep = []
    for entry in entries:
        sid = entry["session_id"]
        if sid not in cache:
            path = _session_updates_file(home, sid)
            cache[sid] = _updates_tail(path) if path is not None else []
        if _tool_offer_proven(cache[sid], entry["at"]):
            _record_shown(root, sid, entry["msg_ids"], None, confirmed, entry["tool_use_id"])
        elif not drop_unproven:
            keep.append(entry)
    _write_tool_entries(root, keep)


def confirm_tool_offers(home, session_id) -> list:
    """Record as shown each tool offer proven by updates.jsonl; unproven offers stay outstanding. Returns their ids."""
    confirmed = []
    for root in _group_roots(home, session_id):
        if not _tool_entries(root):
            continue
        try:
            fh = _lock_shown(root)
        except OSError:
            continue
        try:
            _settle_tool_offers(home, root, _tool_entries(root), False, confirmed)
        except OSError:
            continue
        finally:
            _unlock_shown(fh)
    return confirmed


def overdue_mail(home, now, bound=SHOWN_BOUND_S) -> list:
    """Pending records queued at least `bound` seconds before `now`, never reported and not proven shown.

    A record without `queued_at` predates this ledger: it is offered at a Stop but never listed here."""
    out = []
    for root in sorted((Path(home) / "unimatrix-inbox").glob("*")):
        if not (root / "pending").is_dir():
            continue
        done = None
        for path in sorted((root / "pending").glob("*.json")):
            record = _read_json(path)
            if not isinstance(record, dict) or record.get("role") != "agent" or not isinstance(record.get("text"), str):
                continue
            queued = record.get("queued_at")
            if isinstance(queued, bool) or not isinstance(queued, (int, float)) or record.get("reported_at"):
                continue
            if now - queued < bound:
                continue
            if done is None:
                done = {row.get("msg_id") for row in _shown_rows(root)}
            if path.stem in done:
                continue
            out.append({"msg_id": path.stem, "session_id": root.name, "sender": record.get("sender"),
                        "queued_at": queued, "text": record["text"], "path": path})
    return out


def mark_reported(path, at) -> bool:
    """Rewrite the pending record at `path` with `reported_at`; False when the file is gone or unreadable.

    invariant: under the shown lock and never creating the file, so a message shown meanwhile is not revived."""
    path = Path(path)
    if not path.is_file():
        return False
    try:
        fh = _lock_shown(path.parent.parent)
    except OSError:
        return False
    try:
        record = _read_json(path)
        if not isinstance(record, dict):
            return False
        record["reported_at"] = at
        _write_atomic(path, json.dumps(record, ensure_ascii=False))
        return True
    except OSError:
        return False
    finally:
        _unlock_shown(fh)


def serve_inbox(session_id, home=None):
    """Print one line per agent message. Blocks until the process is killed."""
    home = home or grok_home()
    if coordinator_worker() or worker_target(home, os.getcwd(), session_id):
        return
    inbox = AgentInbox(home, session_id, on_line=lambda line: print(line, flush=True))
    inbox.start()
    try:
        inbox._thread.join()
    finally:
        inbox.stop()


async def deliver(session_id, cwd, text, timeout=None, binary=None, runner=subprocess.run,
                  home=None, registry=None, is_live_grok=None, submit=None, tty_of=None, sender=None) -> "dict | str":
    """Deliver peer text to the session's agent inbox.

    Return the inbox receipt when the listener accepts the mail. The model turn
    runs independently of delivery. An absent listener returns a queued receipt.
    Legacy turn arguments retain their original slots for callers; `sender` names
    the route the mail came from and is recorded on the pending file.
    """
    del timeout, binary, runner, registry, is_live_grok, submit, tty_of
    if worker_target(home or grok_home(), cwd, session_id):
        return "not handed off: Grok subagent must receive through its parent session"
    return await asyncio.to_thread(post_agent_mail, home if home is not None else grok_home(), session_id, text,
                                   sender=sender)


def _engine_claim() -> "object | None":
    """`auto_claim.claim_if_seat_name`, putting the engine on sys.path; None when it cannot load."""
    try:
        import lib  # noqa: F401 - puts coordinator/bin/lib on sys.path
        from cc_invoke import require_dispatch_engine_on_path

        require_dispatch_engine_on_path()
        from coordinator_core.group_em import auto_claim
        return auto_claim.claim_if_seat_name
    except Exception:  # noqa: BLE001 - an unloadable engine is "no claim", never a failed session
        return None


def session_start_claim(payload, home=None, claim=None, box_fn=None) -> dict:
    """Claim the Group EM seat for the session a Grok SessionStart `payload` names, by its roster peer name.

    The name tried is the live registry peer's bare alias (`grok-group-em`, then its full name); a
    session not yet in active_sessions.json falls back to the name its cwd derives. Returns
    `{claimed, reason}`; never raises."""
    sid = payload.get("session_id") if isinstance(payload, dict) else None
    cwd = payload.get("cwd") if isinstance(payload, dict) else None
    if not isinstance(sid, str) or not sid or not isinstance(cwd, str) or not cwd:
        return {"claimed": False, "reason": "no-session"}
    try:
        peer = next((p for p in discover_peers(home, box_fn=box_fn) if p["target"] == sid), None)
        names = [*peer["aliases"][:1], peer["name"]] if peer else [bare_peer_name(sid, cwd)]
    except Exception:  # noqa: BLE001
        names = [bare_peer_name(sid, cwd)]
    claim = claim or _engine_claim()
    if claim is None:
        return {"claimed": False, "reason": "engine-unavailable"}
    result = {"claimed": False, "reason": "not-seat-name"}
    for name in names:
        result = claim(name, sid, cwd)
        if result.get("claimed") or result.get("reason") != "not-seat-name":
            break
    return result


def session_start_main(stdin=None, home=None, claim=None) -> int:
    """Grok SessionStart hook body: read the hook payload from stdin and claim the seat; always 0."""
    try:
        text = (stdin if stdin is not None else sys.stdin).read()
        payload = json.loads(text) if text and text.strip() else {}
        session_start_claim(payload, home=home, claim=claim)
    except Exception:  # noqa: BLE001 - a session-start hook never fails the session
        pass
    return 0


class GrokAdapter:
    vendor = "grok"

    def own_session(self, env=None) -> str | None:
        peer = own_session()
        return peer["target"] if peer else None

    def discover_peers(self, home=None, pid_alive=None, taken_names=(), taken_targets=()):
        return discover_peers(home=home, pid_alive=pid_alive, taken_names=taken_names, taken_targets=taken_targets)

    async def deliver(self, peer: dict, text: str, timeout=None, binary=None, runner=subprocess.run,
                      home=None) -> "dict | str":
        """Deliver through the inbox with the legacy turn argument order."""
        cwd = peer.get("cwd")
        if not cwd:
            return "not handed off: grok peer has no cwd to route the inbox delivery by"
        return await deliver(peer["target"], cwd, text, timeout=timeout, binary=binary, runner=runner,
                             home=home if home is not None else peer.get("grok_home"),
                             sender=peer.get("source_name"))

    def owned_endpoints(self, state_root=None) -> set[str]:
        return set()
