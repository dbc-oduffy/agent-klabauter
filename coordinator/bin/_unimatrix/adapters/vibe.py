"""Vibe (Mistral) host adapter for Unimatrix: a per-session message spool.

Vibe sessions cannot be injected into (no external API), so a send appends one JSON
line to the session's spool and the pre_agent drain hook returns it as
additional_context at the session's next turn. There is no socket and no daemon:
Vibe kills background children of hooks, so the spool file IS the leg.
"""
from __future__ import annotations

try:
    import fcntl
except ImportError:  # Windows: the spool is locked through msvcrt on a sidecar file
    fcntl = None
import asyncio
import contextlib
import json
import os
import shlex
import sys
import time
import uuid
from pathlib import Path

from _unimatrix import paths as _paths
from _unimatrix import proc as _proc
from _unimatrix.protocol import canonical_session_uuid

SPOOL_MAX_BYTES = 1 << 20
NT_LOCK_TIMEOUT_SECS = 15
RECEIPT = "[unimatrix-peer-vibe] written to the spool of session {sid}: queued, not seen."
PUSH_RECEIPT = "[unimatrix-peer-vibe] handed to live session {sid} via the app-server peer channel: not seen until its drain."

#: Vibe app-server peer registration dir, relative to VIBE_HOME (vibe's own
#: `_turns_in_flight_peers.APP_SERVERS`): <id>.json holds {process_id, port, token}.
APP_SERVERS_DIR = Path("active") / "app-servers"
INJECT_METHOD = "session/context/inject"
_PUSH_TIMEOUT_SECS = 5.0


def _vibe_home(env=None) -> Path:
    environ = os.environ if env is None else env
    home = environ.get("VIBE_HOME")
    return Path(home) if home else Path.home() / ".vibe"


def _live_app_servers(env=None) -> list[dict]:
    """Live app-server registrations {id, process_id, port, token}; dead pids skipped."""
    directory = _vibe_home(env) / APP_SERVERS_DIR
    out = []
    try:
        entries = sorted(directory.glob("*.json"))
    except OSError:
        return out
    for entry in entries:
        try:
            row = json.loads(entry.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        pid = row.get("process_id")
        port = row.get("port")
        token = row.get("token")
        if (isinstance(pid, int) and 0 < pid < 1 << 31 and _proc.pid_alive(pid)
                and isinstance(port, int) and 0 < port < 1 << 16
                and isinstance(token, str) and token):
            out.append({"id": entry.name.removesuffix(".json"), "process_id": pid,
                        "port": port, "token": token})
    return out


def _ask_app_server(server: dict, session_id: str, request: str, params: dict,
                    timeout: float = _PUSH_TIMEOUT_SECS) -> "dict | None":
    """One held request line to a peer app-server; its reply dict, or None on any failure."""
    import socket
    line = (json.dumps({"token": server["token"], "method": "held", "sessionId": session_id,
                        "request": request, "params": params}, ensure_ascii=False) + "\n").encode()
    try:
        with socket.create_connection(("127.0.0.1", server["port"]), timeout=timeout) as sock:
            sock.settimeout(timeout)
            sock.sendall(line)
            chunks = []
            while b"\n" not in b"".join(chunks):
                chunk = sock.recv(65536)
                if not chunk:
                    break
                chunks.append(chunk)
        raw = b"".join(chunks).split(b"\n", 1)[0]
        reply = json.loads(raw)
        return reply if isinstance(reply, dict) else None
    except (OSError, ValueError):
        return None


def push_inject(session_id: str, text: str, env=None) -> "dict | None":
    """Push a message into a LIVE Vibe session over the app-server peer channel — no user turn needed.

    Sends `session/context/inject` (as_message) through the `held` forward to every live
    app-server; the process holding the session answers. Returns {"pushed": True} on success,
    None when no live app-server accepted it (caller falls back to the spool).
    """
    if not isinstance(text, str) or not text.strip():
        return None
    params = {"sessionId": session_id,
              "input": [{"type": "text", "text": text}],
              "asMessage": True}
    for server in _live_app_servers(env):
        reply = _ask_app_server(server, session_id, INJECT_METHOD, params)
        if reply is not None and reply.get("held") is True and reply.get("error") is None:
            return {"pushed": True, "via": server["id"]}
    return None


def own_session(env=None) -> str | None:
    """Read a Vibe session ID exported into the calling shell."""
    environ = os.environ if env is None else env
    return environ.get("VIBE_SESSION_ID") or None


def _active_dir(env=None):
    environ = os.environ if env is None else env
    home = environ.get("VIBE_HOME")
    return (Path(home) if home else Path.home() / ".vibe") / "logs" / "session" / "active"


def _active_pid(path, sid):
    try:
        row = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if isinstance(row, dict) and row.get("session_id") == sid:
        pid = row.get("process_id")
        if (type(pid) is int and 0 < pid < 1 << 31 and _proc.pid_alive(pid)
                and _proc.agy_presence_held(sid, presence_dir=path.parent)):
            return pid
    return None


def _live_roots(env=None):
    for path in sorted(_active_dir(env).glob("*.lock.json")):
        sid = path.name.removesuffix(".lock.json")
        if canonical_session_uuid(sid) and (pid := _active_pid(path, sid)):
            yield sid, pid


def registered_name(provider, sid) -> "str | None":
    """The engine-allocated name in host-sessions/<provider>/<sid>.json, or None without a live valid row."""
    path = _paths.settings_home() / "host-sessions" / provider / f"{sid}.json"
    try:
        row = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if (isinstance(row, dict) and row.get("provider") == provider and row.get("session_id") == sid
            and "ended_at" not in row and _paths.safe_alias(row.get("name"))):
        return row["name"]
    return None


def registered_cwd(provider, sid) -> str:
    """The working directory host-sessions/<provider>/<sid>.json records for the session, else ''; the sender's repo derives from it."""
    path = _paths.settings_home() / "host-sessions" / provider / f"{sid}.json"
    try:
        row = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    cwd = row.get("cwd") if isinstance(row, dict) else None
    return cwd if isinstance(cwd, str) else ""


def peer_row(provider, prefix, sid) -> dict:
    """The roster row: the registry name, with the raw `<prefix>-<uuid>` kept as a send alias when the two differ."""
    raw = f"{prefix}-{sid}"
    name = registered_name(provider, sid) or raw
    row = {"name": name, "vendor": provider, "target": sid}
    if cwd := registered_cwd(provider, sid):
        row["cwd"] = cwd
    if name != raw:
        row["aliases"] = [raw]
    return row


def send_command() -> str:
    """The exact `unimatrix-send` invocation (interpreter plus installed script) a session runs, quoted for its shell."""
    script = Path(__file__).resolve().parents[2] / "unimatrix-send.py"
    if sys.platform == "win32":
        return "& '{}' '{}'".format(str(sys.executable).replace("'", "''"), str(script).replace("'", "''"))
    return f"{shlex.quote(sys.executable)} {shlex.quote(str(script))}"


def identity_context(name, degraded=None) -> str:
    """The text that tells a session its own Unimatrix address and how to send, for hook additional context."""
    send = send_command()
    head = f"Your Unimatrix session name is {name}"
    if degraded:
        head += f" (raw routable address; registration degraded: {degraded})"
    return f"{head}. Send: {send} --to <name> '<message>' (--list lists peers)."


def live_sender(env=None, *, parent_of=None) -> str | None:
    """Find the unique live Vibe root whose process owns the calling shell.

    When several live sessions share that owning process, the shell's own VIBE_SESSION_ID picks among them
    only if it names one of them; otherwise the root is ambiguous and the result is None."""
    roots = {}
    for sid, owner in _live_roots(env):
        roots.setdefault(owner, []).append(sid)
    if not roots:
        return None
    step = parent_of or _proc.parent_pid
    pid = os.getpid()
    for _ in range(16):
        if pid in roots:
            sessions = roots[pid]
            if len(sessions) == 1:
                return sessions[0]
            named = own_session(env)
            return named if named in sessions else None
        if pid is None:
            break
        pid = step(pid)
    return None


def root_live(sid) -> bool:
    """True when `sid` is a canonical session uuid with a live, presence-held Vibe active lock."""
    return bool(canonical_session_uuid(sid) and _active_pid(_active_dir() / f"{sid}.lock.json", sid))


async def deliver_root(peer, text) -> str | dict:
    """Push into a live Vibe root over the app-server peer channel; fall back to the spool.

    Push first: `session/context/inject` hands the text to the session with no user turn needed.
    The spool stays as the fallback for a session whose app-server did not accept the held
    request; the drain hook still empties it.
    """
    import asyncio
    sid = peer["target"]
    if not root_live(sid):
        return f"not handed off: Vibe root {sid!r} is not live"
    pushed = await asyncio.to_thread(push_inject, sid, text)
    if pushed:
        return {"pushed": True, "session": sid, "via": pushed["via"]}
    receipt = await asyncio.to_thread(spool_append, sid, text, from_=peer.get("source_name"))
    if receipt["written"]:
        return {"queued": True, "msg_id": receipt["msg_id"]}
    return f"not handed off: {receipt['reason']}"


WAKE_PROMPT = ("Unimatrix: messages are waiting for you. Read them, then answer each sender with "
               "the unimatrix-send command from your session context.")
WAKE_INFLIGHT_SECS = 300
WAKE_MAX_TURNS = "8"
WAKE_TIME_LIMIT_SECS = "300"


def _launch(argv, log_path) -> int:
    """Start `argv` detached from this process; returns the child pid."""
    import subprocess
    from _unimatrix import spawn_admission
    admission = spawn_admission.admit_before_spawn("unimatrix-vibe-wake", 1.5)
    if not admission.admitted:
        raise OSError(f"not admitted: {admission.reason}")
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "ab") as log:
        child = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=log, stderr=log, close_fds=True,
                                 start_new_session=sys.platform != "win32",
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    spawn_admission.register_spawn(admission, child)
    return child.pid


def wake(session_id, *, settings_home=None, launcher=None, which=None, now=None) -> dict:
    """Wake a Vibe session with no live root whose spool holds messages: a detached headless
    `vibe --resume <id> -p` turn, whose pre_agent drain hook hands the spool to the model.

    A live root is never woken: its own pre_agent hook drains the spool, so nothing is spawned.

    Returns {"woke": True, "pid": n} or {"woke": False, "reason": text}; never raises. A wake still
    running for the session (marker pid alive, started under WAKE_INFLIGHT_SECS ago) is not doubled.
    """
    import shutil
    try:
        sid = _safe_session_id(session_id)
        spool = spool_path(sid, settings_home)
    except ValueError as exc:
        return {"woke": False, "reason": str(exc)}
    if not canonical_session_uuid(sid):
        return {"woke": False, "reason": f"not a native session id: {sid!r}"}
    if root_live(sid):
        return {"woke": False, "reason": "session live: its pre_agent hook drains the spool"}
    try:
        if spool.stat().st_size <= 0:
            return {"woke": False, "reason": "nothing pending"}
    except OSError:
        return {"woke": False, "reason": "nothing pending"}
    marker = spool.with_name(f"{sid}.wake.json")
    clock = (now or time.time)()
    stale = None
    try:
        stale = marker.read_text(encoding="utf-8")
        row = json.loads(stale)
        if (isinstance(row, dict) and clock - float(row.get("ts", 0)) < WAKE_INFLIGHT_SECS
                and _proc.pid_alive(row.get("pid"))):
            return {"woke": False, "reason": "wake already in flight", "pid": row["pid"]}
    except (OSError, ValueError, TypeError):
        pass
    exe = (which or shutil.which)("vibe")
    if not exe:
        return {"woke": False, "reason": "vibe not found on PATH"}
    argv = [exe, "--resume", sid, "--max-turns", WAKE_MAX_TURNS, "--time-limit", WAKE_TIME_LIMIT_SECS,
            "-p", WAKE_PROMPT]
    if _evict_stale_marker(marker, stale):
        return {"woke": False, "reason": "wake already in flight"}
    try:
        fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return {"woke": False, "reason": "wake already in flight"}
    except OSError as exc:
        return {"woke": False, "reason": f"wake claim failed: {exc}"}
    with os.fdopen(fd, "w", encoding="utf-8") as claim:
        claim.write(json.dumps({"pid": os.getpid(), "ts": clock}))
    try:
        pid = (launcher or _launch)(argv, spool.with_name(f"{sid}.wake.log"))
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


def _evict_stale_marker(marker, seen) -> bool:
    """Move the stale wake marker aside atomically; True when the moved file was not the one `seen`.

    A rival waker that already replaced the marker has its fresh claim linked back and the caller yields."""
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


def _safe_session_id(session_id) -> str:
    """The session id as a single path segment; anything else is rejected."""
    if not isinstance(session_id, str) or not session_id or session_id in {".", ".."} \
            or any(sep in session_id for sep in ("/", "\\", "\x00")):
        raise ValueError(f"session id is not a spool name: {session_id!r}")
    return session_id


def _leg_dir(settings_home=None) -> Path:
    return _paths.state_dir(settings_home) / "vibe-legs"


def spool_path(session_id, settings_home=None) -> Path:
    """The session's pending-message spool under the settings home."""
    return _leg_dir(settings_home) / f"{_safe_session_id(session_id)}.queue.jsonl"


@contextlib.contextmanager
def _spool_lock(path):
    """Hold an exclusive lock on `<path>.lock`, a sidecar that is never replaced.

    The spool itself cannot carry the lock: drain truncates it in place and Windows
    refuses a resize while any handle is open. Raises TimeoutError when another holder
    keeps the lock past NT_LOCK_TIMEOUT_SECS.
    """
    import errno
    with open(f"{path}.lock", "a+b") as lock:
        if fcntl is None:
            import msvcrt
            deadline = time.monotonic() + NT_LOCK_TIMEOUT_SECS
            while True:
                lock.seek(0)
                try:
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                        raise
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"spool lock timed out: {path}") from exc
                    time.sleep(0.02)
        else:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if fcntl is None:
                import msvcrt
                lock.seek(0)
                try:
                    msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass


def _read_lines(path) -> list[bytes]:
    try:
        with open(path, "rb") as f:
            return f.read().splitlines(keepends=True)
    except FileNotFoundError:
        return []


def _rewrite(path, lines) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0), 0o600)
    with os.fdopen(fd, "wb") as out:
        out.write(b"".join(lines))


def spool_append(session_id, text, from_=None, settings_home=None) -> dict:
    """Append one message line under the lock, dropping the oldest lines past SPOOL_MAX_BYTES."""
    if not isinstance(text, str) or not text.strip():
        return {"written": False, "reason": "empty"}
    path = spool_path(session_id, settings_home)
    msg_id = str(uuid.uuid4())
    line = (json.dumps({"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "id": msg_id,
                        "from": from_ or "unknown", "text": text}, ensure_ascii=False) + "\n").encode()
    path.parent.mkdir(parents=True, exist_ok=True)
    with _spool_lock(path):
        lines = _read_lines(path)
        lines.append(line)
        size = sum(len(l) for l in lines)
        while len(lines) > 1 and size > SPOOL_MAX_BYTES:
            size -= len(lines[0])
            lines.pop(0)
        _rewrite(path, lines)
    return {"written": True, "msg_id": msg_id}


def pending(session_id, settings_home=None) -> dict:
    """Read-only unread summary: {"unread": n, "oldest_ts": str|None}. Best-effort, never raises."""
    try:
        path = spool_path(session_id, settings_home)
        lines = _read_lines(path)
    except (OSError, ValueError):
        return {"unread": 0, "oldest_ts": None}
    oldest = None
    count = 0
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict) and isinstance(rec.get("text"), str) and rec["text"]:
            count += 1
            ts = rec.get("ts")
            if isinstance(ts, str) and (oldest is None or ts < oldest):
                oldest = ts
    return {"unread": count, "oldest_ts": oldest}


def drain(session_id, settings_home=None) -> list[dict]:
    """Return every pending line, oldest first, truncate the spool and journal what was read.

    Malformed lines are dropped. The journal (read evidence) is written before the caller
    consumes the records, so a crash between drain and delivery still leaves a read trail.
    """
    path = spool_path(session_id, settings_home)
    if not path.is_file():
        return []
    out = []
    with _spool_lock(path):
        lines = _read_lines(path)
        for line in lines:
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if isinstance(rec, dict) and isinstance(rec.get("text"), str) and rec["text"]:
                out.append(rec)
        _journal_append(session_id, out, settings_home)
        _rewrite(path, [])
    return out


def journal_path(session_id, settings_home=None) -> Path:
    """The session's append-only drained-message journal, beside its spool."""
    return _leg_dir(settings_home) / f"{_safe_session_id(session_id)}.drained.jsonl"


def _journal_append(session_id, recs, settings_home=None) -> None:
    """Append one row per drained message in a single O_APPEND write; never trims or rewrites.

    Best-effort: a journal failure never blocks the drain."""
    if not recs:
        return
    drained_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    blob = "".join(json.dumps({"ts": r.get("ts"), "id": r.get("id"), "drained_at": drained_at,
                               "from": r.get("from") or "unknown", "text": r["text"]},
                              ensure_ascii=False) + "\n" for r in recs).encode("utf-8")
    try:
        fd = os.open(journal_path(session_id, settings_home),
                     os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0), 0o600)
        try:
            os.write(fd, blob)
        finally:
            os.close(fd)
    except OSError as exc:
        log_hook_error("drain-journal", exc, settings_home)


def journal_rows(session_id, settings_home=None) -> list[dict]:
    """Every drained-message row, oldest first; [] for a missing journal, malformed lines skipped."""
    try:
        raw = journal_path(session_id, settings_home).read_bytes()
    except OSError:
        return []
    rows = []
    for line in raw.splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict) and isinstance(rec.get("text"), str) and rec["text"]:
            rows.append(rec)
    return rows


RECEIPT_DB = "drained-receipts.sqlite"
_TAIL_BYTES = 64
_SYNC_LOCK_TIMEOUT_MS = 50


def _receipt_conn(settings_home=None) -> "sqlite3.Connection":
    """The receipt store under the settings home: per-session watermark rows plus an id-keyed receipt table."""
    import sqlite3
    path = _leg_dir(settings_home) / RECEIPT_DB
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=NT_LOCK_TIMEOUT_SECS, isolation_level=None)
    conn.executescript(
        "CREATE TABLE IF NOT EXISTS watermark (sid TEXT PRIMARY KEY, dev INTEGER, ino INTEGER, off INTEGER, "
        "tail BLOB, gen INTEGER);"
        "CREATE TABLE IF NOT EXISTS receipts (id TEXT, sid TEXT, drained_at TEXT, PRIMARY KEY (id, sid)) WITHOUT ROWID;")
    return conn


def _tail_matches(handle, off, tail) -> bool:
    """True when the bytes just before `off` still equal the checkpoint's tail, so the prefix was not rewritten."""
    size = min(off, _TAIL_BYTES)
    if len(tail) != size:
        return False
    if not size:
        return True
    handle.seek(off - size)
    return handle.read(size) == tail


def _journal_receipts(complete: bytes) -> list:
    """(id, drained_at) for each valid drained row in complete lines, oldest first; torn or foreign lines skipped."""
    found = []
    for line in complete.split(b"\n"):
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict) and isinstance(rec.get("text"), str) and rec["text"] \
                and isinstance(rec.get("id"), str) and rec["id"]:
            stamp = rec.get("drained_at")
            found.append((rec["id"], stamp if isinstance(stamp, str) else None))
    return found


def _store_file_id(value: int) -> int | str:
    # SQLite INTEGER affinity keeps hexadecimal strings as TEXT.
    return value if -(1 << 63) <= value < (1 << 63) else hex(value)


def _load_file_id(value: int | str) -> int:
    return int(value, 16) if isinstance(value, str) else value


def _set_watermark(conn, sid, st, off, tail, gen) -> None:
    """Write the session's checkpoint row; the caller holds the open write transaction."""
    conn.execute("INSERT OR REPLACE INTO watermark (sid, dev, ino, off, tail, gen) VALUES (?, ?, ?, ?, ?, ?)",
                 (sid, _store_file_id(st.st_dev), _store_file_id(st.st_ino), off, tail, gen))


def _watermark_holds(sid, row, settings_home=None) -> bool:
    """True when the journal still holds the prefix `row` checkpointed; reads only the checkpoint tail."""
    if not row:
        return False
    try:
        with open(journal_path(sid, settings_home), "rb") as handle:
            st = os.fstat(handle.fileno())
            return ((row[0], row[1]) == (st.st_dev, st.st_ino) and row[2] <= st.st_size
                    and _tail_matches(handle, row[2], row[3]))
    except FileNotFoundError:
        return False


def _journal_sync(conn, sid, marks, settings_home=None) -> "tuple | None":
    """Index the session journal's complete lines appended since its watermark; rebuild when the file was replaced.

    invariant: receipts and the watermark commit in one transaction, and a reader publishes only a checkpoint
    newer than the stored one, so an interrupted or slower reader never moves the watermark backward. Bytes after
    the last newline are left for the next read. Returns None, or `(replaced, receipts)` when the store refused
    the write: the receipts just parsed, with the watermark left alone; `replaced` marks the stored rows stale.
    """
    path = journal_path(sid, settings_home)
    for _ in range(4):
        try:
            handle = open(path, "rb")
        except FileNotFoundError:
            return
        with handle:
            st = os.fstat(handle.fileno())
            row = marks.get(sid)
            resumed = bool(row and (row[0], row[1]) == (st.st_dev, st.st_ino) and row[2] <= st.st_size
                           and _tail_matches(handle, row[2], row[3]))
            start = row[2] if resumed else 0
            seen_gen = row[4] if row else None
            if (resumed and start == st.st_size) or (not row and not st.st_size):
                return
            handle.seek(start)
            data = handle.read(st.st_size - start)
            complete = data[:data.rfind(b"\n") + 1]
            new_off = start + len(complete)
            if new_off <= start and resumed:
                return
            if len(complete) >= _TAIL_BYTES:
                tail = complete[-_TAIL_BYTES:]
            else:
                size = min(new_off, _TAIL_BYTES)
                handle.seek(new_off - size)
                tail = handle.read(size)
        receipts = _journal_receipts(complete)
        try:
            conn.execute(f"PRAGMA busy_timeout = {_SYNC_LOCK_TIMEOUT_MS}")
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute("SELECT gen, off FROM watermark WHERE sid = ?", (sid,)).fetchone()
            if (cur[0] if cur else None) != seen_gen:
                conn.execute("ROLLBACK")
                marks.update(_read_marks(conn))
                continue
            if resumed and cur[1] >= new_off:
                conn.execute("ROLLBACK")
                marks.update(_read_marks(conn))
                return
            gen = seen_gen if resumed else (seen_gen or 0) + 1
            if not resumed:
                conn.execute("DELETE FROM receipts WHERE sid = ?", (sid,))
            conn.executemany("INSERT OR IGNORE INTO receipts (id, sid, drained_at) VALUES (?, ?, ?)",
                             [(rid, sid, stamp) for rid, stamp in receipts])
            _set_watermark(conn, sid, st, new_off, tail, gen)
            conn.execute("COMMIT")
        except BaseException as exc:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            import sqlite3
            if isinstance(exc, sqlite3.OperationalError):
                return not resumed, receipts
            raise
        marks[sid] = (st.st_dev, st.st_ino, new_off, tail, gen)
        return


def _read_marks(conn) -> dict:
    """{sid: (dev, ino, off, tail, gen)} for every stored checkpoint."""
    return {sid: (_load_file_id(dev), _load_file_id(ino), off, bytes(tail or b""), gen)
            for sid, dev, ino, off, tail, gen in conn.execute("SELECT sid, dev, ino, off, tail, gen FROM watermark")}


def _journal_status(msg_id, journals, settings_home=None) -> "dict | None":
    """The drained row for `msg_id` through the incremental receipt store; None when the store is unusable."""
    import sqlite3
    for attempt in (0, 1):
        try:
            conn = _receipt_conn(settings_home)
            try:
                marks = _read_marks(conn)
                sids = [path.name.removesuffix(".drained.jsonl") for path in journals]
                live = set(sids)
                by_id = "SELECT sid, drained_at FROM receipts WHERE id = ? ORDER BY sid"
                for sid, stamp in conn.execute(by_id, (msg_id,)).fetchall():
                    if sid in live and _watermark_holds(sid, marks.get(sid), settings_home):
                        return {"state": "drained", "session": sid, "drained_at": stamp}
                unstored = {}
                for sid in sids:
                    refused = _journal_sync(conn, sid, marks, settings_home)
                    if refused:
                        unstored[sid] = refused
                found = {sid: stamp for sid, stamp in conn.execute(by_id, (msg_id,))
                         if sid in live and not unstored.get(sid, (False,))[0]}
                for sid, (_, receipts) in unstored.items():
                    for rid, stamp in receipts:
                        if rid == msg_id:
                            found.setdefault(sid, stamp)
                            break
                if not found:
                    return {}
                sid = min(found)
                return {"state": "drained", "session": sid, "drained_at": found[sid]}
            finally:
                conn.close()
        except sqlite3.DatabaseError as exc:
            if attempt or isinstance(exc, sqlite3.OperationalError):
                return None
            (_leg_dir(settings_home) / RECEIPT_DB).unlink(missing_ok=True)
        except OSError:
            return None
    return None


def spool_depth(session_id, settings_home=None) -> int | None:
    """Count of queued lines without the lock (off by at most one on a torn read); 0 for a missing spool, None when unreadable."""
    try:
        path = spool_path(session_id, settings_home)
        with open(path, "rb") as f:
            data = f.read()
    except FileNotFoundError:
        return 0
    except (OSError, ValueError):
        return None
    return data.count(b"\n")


def message_status(msg_id, settings_home=None) -> dict:
    """Observed state of one spooled message id, from file reads only (no spawn).

    Returns {"state": "queued", "session": sid} while a spool line carries the id,
    {"state": "drained", "session": sid, "drained_at": ts} once a journal row does, and
    {"state": "not found"} otherwise. A journal row wins over a queued line."""
    if not isinstance(msg_id, str) or not msg_id.strip():
        return {"state": "not found"}
    leg = _leg_dir(settings_home)
    queued = None
    try:
        spools = sorted(leg.glob("*.queue.jsonl"))
        journals = sorted(leg.glob("*.drained.jsonl"))
    except OSError:
        return {"state": "not found"}
    indexed = _journal_status(msg_id, journals, settings_home)
    if indexed is None:
        for path in journals:
            sid = path.name.removesuffix(".drained.jsonl")
            for row in journal_rows(sid, settings_home):
                if row.get("id") == msg_id:
                    return {"state": "drained", "session": sid, "drained_at": row.get("drained_at")}
    elif indexed:
        return indexed
    for path in spools:
        sid = path.name.removesuffix(".queue.jsonl")
        for line in _read_lines(path):
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if isinstance(rec, dict) and rec.get("id") == msg_id:
                queued = {"state": "queued", "session": sid}
    return queued or {"state": "not found"}


HOOK_ERROR_MAX_BYTES = 1 << 20


def log_hook_error(hook, exc, settings_home=None) -> None:
    """Append a row to unimatrix/vibe-hook-errors.jsonl (rotating past HOOK_ERROR_MAX_BYTES) and write one stderr line; never raises."""
    line = f"[unimatrix] {hook}: {type(exc).__name__}: {exc}".replace("\n", " ")
    try:
        row = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "hook": str(hook),
               "type": type(exc).__name__, "message": str(exc)}
        path = _paths.state_dir(settings_home) / "vibe-hook-errors.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            if path.stat().st_size > HOOK_ERROR_MAX_BYTES:
                os.replace(path, path.with_name(path.name + ".1"))
        except OSError:
            pass
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0), 0o600)
        try:
            os.write(fd, (json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8"))
        finally:
            os.close(fd)
    except Exception:
        pass
    try:
        print(line, file=sys.stderr)
    except Exception:
        pass


class VibeAdapter:
    vendor = "mistral"

    def own_session(self, env=None) -> str | None:
        return own_session(env)

    def discover_peers(self, **kwargs) -> list[dict]:
        """Build peer rows from the native Vibe active locks."""
        return [peer_row("mistral", "vibe", sid) for sid, _ in _live_roots(kwargs.get("env"))]

    async def deliver(self, peer: dict, text: str, **kwargs) -> str:
        sid = peer["target"]
        result = spool_append(sid, text, from_=kwargs.get("from_"))
        if not result.get("written"):
            return f"not handed off: {result.get('reason')}"
        return RECEIPT.format(sid=sid)

    def owned_endpoints(self, state_root=None) -> set[str]:
        return set()
