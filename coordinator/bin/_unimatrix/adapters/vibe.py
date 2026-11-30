"""Vibe (Mistral) host adapter for Unimatrix: a per-session message spool.

Vibe sessions cannot be injected into (no external API), so delivery appends one JSON
line to the session's spool and the pre_agent drain hook returns it as
additional_context at the session's next turn. There is no socket and no daemon:
Vibe kills background children of hooks, so the spool file IS the leg.
"""
from __future__ import annotations

try:
    import fcntl
except ImportError:  # Windows: the spool is locked through msvcrt on a sidecar file
    fcntl = None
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
RECEIPT = "[unimatrix-peer-vibe] written to the spool of session {sid}: delivered at its next turn."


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


def peer_row(provider, prefix, sid) -> dict:
    """The roster row: the registry name, with the raw `<prefix>-<uuid>` kept as a send alias when the two differ."""
    raw = f"{prefix}-{sid}"
    name = registered_name(provider, sid) or raw
    row = {"name": name, "vendor": provider, "target": sid}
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
    return (f"{head}. Other agents reach you with --to {name}. To message an agent: "
            f"{send} --to <name> '<message>'. To list peers: {send} --list.")


def live_sender(env=None, *, parent_of=None):
    """Find the unique live Vibe root whose process owns the calling shell."""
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
            return sessions[0] if len(sessions) == 1 else None
        if pid is None:
            break
        pid = step(pid)
    return None


async def deliver_root(peer, text):
    """Queue only to a live Vibe root, returning a spool receipt to the router."""
    import asyncio
    sid = peer["target"]
    if not canonical_session_uuid(sid) or not _active_pid(_active_dir() / f"{sid}.lock.json", sid):
        return f"delivery failed: Vibe root {sid!r} is not live"
    receipt = await asyncio.to_thread(spool_append, sid, text, from_=peer.get("source_name"))
    if receipt["written"]:
        return {"queued": True, "msg_id": receipt["msg_id"]}
    return f"delivery failed: {receipt['reason']}"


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
    line = (json.dumps({"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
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
    return {"written": True, "msg_id": str(uuid.uuid4())}


def drain(session_id, settings_home=None) -> list[dict]:
    """Return every pending line, oldest first, and truncate the spool. Malformed lines are dropped."""
    path = spool_path(session_id, settings_home)
    if not path.is_file():
        return []
    with _spool_lock(path):
        lines = _read_lines(path)
        _rewrite(path, [])
    out = []
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict) and isinstance(rec.get("text"), str) and rec["text"]:
            out.append(rec)
    return out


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
            return f"delivery failed: {result.get('reason')}"
        return RECEIPT.format(sid=sid)

    def owned_endpoints(self, state_root=None) -> set[str]:
        return set()
