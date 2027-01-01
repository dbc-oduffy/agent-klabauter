#!/usr/bin/env python3
"""Codex adapter for the unimatrix peer router: one user turn into a live Codex thread.

Speaks the Codex app-server control protocol (JSON-RPC text frames over a WebSocket on a unix
socket) with a minimal stdlib RFC 6455 client, so the vendored script carries no third-party
dependency. Socket path: $CODEX_APP_SERVER_SOCK, else ~/.codex/app-server-control/app-server-control.sock.
"""
from __future__ import annotations

import asyncio
import base64
import contextvars
import importlib.util
import json
import os
import platform
import re
import struct
import subprocess
import shutil
import socket
import sys
import tempfile
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from collections.abc import Iterator
    from types import ModuleType

ENDPOINT_PROBE_SECONDS = 15
NO_REPLY = "[unimatrix-peer-codex] no reply before timeout"
TURN_BOUNDARY_EVENTS = ("task_complete", "turn_complete", "turn_aborted")
RECORDED_BINARY = "codex-binary.path"
FACE_PRIME = "Reply with the single word READY. Do not use tools."
CONTROL_SOCKET = Path("app-server-control") / "app-server-control.sock"
NATIVE_SLOT_PROMPT_LIMIT = 1000  # codex_tui send_message_to_thread accepts at most 1000 UTF-8 bytes of prompt


def socket_path():
    """Control socket path: env override first, else the Codex default."""
    return os.environ.get("CODEX_APP_SERVER_SOCK") or str(codex_home() / CONTROL_SOCKET)


class RpcError(RuntimeError):
    def __init__(self, method, error):
        super().__init__(f"{method}: {error}")
        self.code = error.get("code") if isinstance(error, dict) else None
        self.message = error.get("message") if isinstance(error, dict) else None


class WsClient:
    """Text-frame WebSocket client over an asyncio stream pair (client frames are masked)."""

    def __init__(self, reader, writer) -> None:
        self.reader = reader
        self.writer = writer
        self.proc = None
        self.rid = 0

    async def call(self, method, params, timeout=None) -> dict:
        """One JSON-RPC request; returns its result, raises RuntimeError on an error reply.

        `timeout=None` waits without a wall bound: a closed socket or dead child raises ConnectionError.
        """
        self.rid += 1
        await self.send(json.dumps({"id": self.rid, "method": method, "params": params}))
        while True:
            msg = json.loads(await self.recv() if timeout is None else await asyncio.wait_for(self.recv(), timeout))
            if msg.get("id") == self.rid:
                if "error" in msg:
                    raise RpcError(method, msg["error"])
                return msg["result"]

    @classmethod
    async def connect(cls, sock, host="localhost", path="/") -> "WsClient":
        """Connect to a unix socket path, or to a loopback `ws://127.0.0.1:<port>` daemon endpoint.

        A ws:// endpoint upgrades at "/" whatever `path` says: the loopback daemon serves no "/rpc".
        """
        if isinstance(sock, str) and sock.startswith("ws://"):
            port = urlsplit(sock).port
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            host, path = f"127.0.0.1:{port}", "/"
        elif sys.platform == "win32":
            reader, writer = await _windows_unix_stream(sock)
        else:
            reader, writer = await asyncio.open_unix_connection(sock)
        try:
            return await cls._upgrade(reader, writer, host, path)
        except BaseException:
            writer.close()
            raise

    @classmethod
    async def _upgrade(cls, reader, writer, host, path) -> "WsClient":
        key = base64.b64encode(os.urandom(16)).decode()
        writer.write((f"GET {path} HTTP/1.1\r\nHost: {host}\r\nUpgrade: websocket\r\n"
                      f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
                      "Sec-WebSocket-Version: 13\r\n\r\n").encode())
        await writer.drain()
        head = await reader.readuntil(b"\r\n\r\n")
        status = head.split(b"\r\n", 1)[0]
        if b" 101 " not in status:
            writer.close()
            raise RuntimeError(f"websocket upgrade refused: {status.decode(errors='replace')}")
        return cls(reader, writer)

    async def _send(self, opcode, payload):
        mask = os.urandom(4)
        n = len(payload)
        if n < 126:
            head = struct.pack("!BB", 0x80 | opcode, 0x80 | n)
        elif n < 65536:
            head = struct.pack("!BBH", 0x80 | opcode, 0x80 | 126, n)
        else:
            head = struct.pack("!BBQ", 0x80 | opcode, 0x80 | 127, n)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self.writer.write(head + mask + masked)
        await self.writer.drain()

    async def send(self, text):
        await self._send(0x1, text.encode())

    async def _frame(self):
        b0, b1 = await self.reader.readexactly(2)
        n = b1 & 0x7F
        if n == 126:
            (n,) = struct.unpack("!H", await self.reader.readexactly(2))
        elif n == 127:
            (n,) = struct.unpack("!Q", await self.reader.readexactly(8))
        mask = await self.reader.readexactly(4) if b1 & 0x80 else None
        data = await self.reader.readexactly(n)
        if mask:
            data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        return b0 & 0x80, b0 & 0x0F, data

    async def recv(self):
        """Next complete text message; answers pings, raises ConnectionError on close."""
        buf = b""
        while True:
            try:
                fin, op, data = await self._frame()
            except asyncio.IncompleteReadError as e:
                raise ConnectionError("websocket closed") from e
            if op == 0x8:
                raise ConnectionError("websocket closed by peer")
            if op == 0x9:
                await self._send(0xA, data)
                continue
            if op == 0xA:
                continue
            buf += data
            if fin:
                return buf.decode()

    async def close(self) -> None:
        try:
            await self._send(0x8, b"")
        except (ConnectionError, OSError):
            pass
        self.writer.close()
        if self.proc is not None:
            if self.proc.returncode is None:
                self.proc.kill()
            await self.proc.wait()


class StdioClient(WsClient):
    """JSON-RPC over a windowless `codex app-server --stdio` child (newline-delimited, no daemon, no socket).

    The child owns the thread's face for as long as it lives; close() kills it.
    """

    @classmethod
    async def spawn(cls, cwd=None) -> "StdioClient":
        proc = await asyncio.create_subprocess_exec(
            codex_binary(), "app-server", "--stdio", env=exec_env(), cwd=cwd,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        client = cls(proc.stdout, proc.stdin)
        client.proc = proc
        return client

    async def send(self, text) -> None:
        self.writer.write(text.encode() + b"\n")
        await self.writer.drain()

    async def recv(self) -> str:
        """Read the next response until either stdout closes or the app-server exits."""
        read = asyncio.create_task(self._read_message())
        from _unimatrix.turn_liveness import await_until_dead

        exited = asyncio.create_task(await_until_dead(lambda: None, lambda: self.proc.returncode is None))
        try:
            await asyncio.wait((read, exited), return_when=asyncio.FIRST_COMPLETED)
            if read.done():
                return read.result()
            raise ConnectionError("app-server stdio child exited")
        finally:
            read.cancel()
            exited.cancel()
            await asyncio.gather(read, exited, return_exceptions=True)

    async def _read_message(self) -> str:
        while True:
            line = await self.reader.readline()
            if not line:
                raise ConnectionError("app-server stdio closed")
            if line.strip():
                return line.decode()

    async def close(self) -> None:
        try:
            self.writer.close()
        except OSError:
            pass
        if self.proc.returncode is None:
            self.proc.kill()
        await self.proc.wait()
        transport = getattr(self.reader, "_transport", None)  # Closes the stdout pipe the proactor loop would warn about at exit.
        if transport is not None:
            transport.close()


def codex_home():
    """Codex state dir: $CODEX_HOME, else ~/.codex."""
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")


def recorded_binary_file(registry_dir=None):
    """Where the SessionStart hook records the absolute codex path: <settings home>/host-sessions/codex/codex-binary.path."""
    if registry_dir is None:
        spec = importlib.util.spec_from_file_location("unimatrix_roster_for_codex", Path(__file__).resolve().parent / "unimatrix-roster.py")
        roster = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(roster)
        registry_dir = roster.delivery_settings_home() / "host-sessions" / "codex"
    return Path(registry_dir) / RECORDED_BINARY


def recorded_binary(registry_dir=None):
    """The absolute codex path the SessionStart hook recorded, or None when absent, unreadable or no longer a file."""
    try:
        text = recorded_binary_file(registry_dir).read_text(encoding="utf-8").strip()
    except Exception:
        return None
    return text if text and os.path.isabs(text) and os.path.isfile(text) else None


def record_binary(registry_dir=None):
    """Write shutil.which("codex") (absolute only) to the record when it differs; return the path or None."""
    found = shutil.which("codex")
    if not found or not os.path.isabs(found):
        return None
    target = recorded_binary_file(registry_dir)
    try:
        if target.read_text(encoding="utf-8").strip() == found:
            return found
    except OSError:
        pass
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f"{target.name}.{os.getpid()}.tmp")
    tmp.write_text(found + "\n", encoding="utf-8")
    os.replace(tmp, target)
    return found


def codex_binary():
    """Resolve codex: CODEX_BIN, then PATH, then the hook-recorded absolute path, then bare "codex".

    npm wrappers are swapped for their package's native executable."""
    configured = os.environ.get("CODEX_BIN")
    found = shutil.which(configured or "codex") or configured or recorded_binary() or "codex"
    resolved = Path(found).resolve()
    windows_wrapper = sys.platform == "win32" and Path(found).suffix.lower() in (".cmd", ".ps1", ".bat")
    if windows_wrapper:
        root = Path(found).parent / "node_modules" / "@openai" / "codex"
    elif resolved.name == "codex.js" and resolved.parent.name == "bin" and resolved.parent.parent.name == "codex":
        root = resolved.parent.parent
    else:
        return found
    arch = {"arm64": "aarch64", "aarch64": "aarch64", "amd64": "x86_64", "x86_64": "x86_64"}.get(platform.machine().lower())
    suffix = {"darwin": "apple-darwin", "linux": "unknown-linux-musl", "win32": "pc-windows-msvc"}.get(sys.platform)
    if arch and suffix:
        triple = f"{arch}-{suffix}"
        package_arch = "arm64" if arch == "aarch64" else "x64"
        executable = "codex.exe" if sys.platform == "win32" else "codex"
        candidates = [root / "vendor" / triple / "bin" / executable]
        candidates += [root / "node_modules" / "@openai" / f"codex-{sys.platform}-{package_arch}" / "vendor" / triple / "bin" / executable]
        candidates += [root.parent / f"codex-{sys.platform}-{package_arch}" / "vendor" / triple / "bin" / executable]
        candidates = [p for p in candidates if p.is_file()]
        if len(candidates) != 1:
            raise RuntimeError(f"missing or ambiguous native Codex in {root}; repair the npm installation or set CODEX_BIN to the native executable")
        if sys.platform != "win32" and not os.access(candidates[0], os.X_OK):
            raise RuntimeError(f"native Codex is not executable: {candidates[0]}; repair the npm installation or set CODEX_BIN to the native executable")
        return str(candidates[0])
    raise RuntimeError("unsupported Codex package platform; set CODEX_BIN to the native executable")


def rollout_path(thread_id, home=None):
    """Newest rollout jsonl of the thread under (home or codex_home())/sessions, or None before it exists."""
    found = sorted((Path(home) if home else codex_home()).joinpath("sessions").glob(f"**/rollout-*{thread_id}.jsonl"))
    return found[-1] if found else None


def rollout_index(home=None):
    """thread id -> newest rollout jsonl, from one walk of (home or codex_home())/sessions.

    A rollout is named rollout-<timestamp>-<36-char thread id>.jsonl.
    """
    out = {}
    for path in sorted((Path(home) if home else codex_home()).joinpath("sessions").glob("**/rollout-*.jsonl")):
        out[path.stem[-36:]] = path
    return out


def thread_addressable(thread_id, home=None, index=None):
    """True when the thread has a rollout whose first session_meta does not mark it a sub-agent.

    Reads only the first rollout line. `index` is a rollout_index() result, so a caller
    checking many threads walks the sessions tree once.
    """
    path = index.get(thread_id) if index is not None else rollout_path(thread_id, home)
    if path is None:
        return False
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            row = json.loads(fh.readline())
    except (OSError, ValueError):
        return False
    payload = row.get("payload") if isinstance(row, dict) and row.get("type") == "session_meta" else None
    source = payload.get("source") if isinstance(payload, dict) else None
    return not (source == "subagent" or (isinstance(source, dict) and "subagent" in source))


def rollout_rows(path):
    """Parsed rows of the rollout; a torn trailing line (writer mid-append) is skipped."""
    if path is None:
        return []
    out = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def assistant_text(row):
    """Final assistant message text of a rollout row, else None."""
    p = row.get("payload") or {}
    if row.get("type") != "response_item" or p.get("type") != "message" or p.get("role") != "assistant":
        return None
    if p.get("phase") not in (None, "final_answer"):
        return None
    text = "".join(c.get("text", "") for c in p.get("content", []) if c.get("type") == "output_text")
    return text or None


def user_text(row):
    """The single text input as written by Codex queue, else None."""
    p = row.get("payload") or {}
    if row.get("type") != "response_item" or p.get("type") != "message" or p.get("role") != "user":
        return None
    parts = p.get("content")
    if isinstance(parts, list) and len(parts) == 1 and isinstance(parts[0], dict) and parts[0].get("type") == "input_text":
        return parts[0].get("text")
    return None


class RolloutTail:
    """Read bounded newly appended bytes only; changed generations fail closed."""

    CHUNK_BYTES = 64 * 1024
    MAX_LINE_BYTES = 1024 * 1024
    MAX_POLL_BYTES = 1024 * 1024

    def __init__(self, thread_id):
        self.thread_id = thread_id
        self.path = rollout_path(thread_id)
        self.offset = 0
        self.identity = None
        self.partial = b""
        if self.path is None:
            raise ValueError("no pre-enqueue rollout baseline")
        with self.path.open("rb") as stream:
            info = os.fstat(stream.fileno())
            self.identity = (info.st_dev, info.st_ino)
            self.offset = stream.seek(0, os.SEEK_END)

    def rows(self):
        path = self.path  # Discover once; never rescan all session filenames per poll.
        with path.open("rb") as stream:
            info = os.fstat(stream.fileno())
            identity = (info.st_dev, info.st_ino)
            if identity != self.identity or info.st_size < self.offset:
                raise ValueError("rollout replaced or truncated")
            stream.seek(self.offset)
            remaining = min(info.st_size - self.offset, self.MAX_POLL_BYTES)
            while remaining:
                data = stream.read(min(self.CHUNK_BYTES, remaining))
                if not data:
                    raise ValueError("rollout changed during tail read")
                remaining -= len(data)
                self.offset += len(data)
                pieces = (self.partial + data).split(b"\n")
                self.partial = pieces.pop()
                if len(self.partial) > self.MAX_LINE_BYTES:
                    raise ValueError("rollout line exceeds tail bound")
                for line in pieces:
                    if len(line) > self.MAX_LINE_BYTES:
                        raise ValueError("rollout line exceeds tail bound")
                    try:
                        row = json.loads(line.decode("utf-8"))
                    except (UnicodeDecodeError, ValueError):
                        continue  # Same malformed-complete-line tolerance as rollout_rows.
                    if isinstance(row, dict):
                        yield row
            after = os.fstat(stream.fileno())
            current = path.stat()
            if ((after.st_dev, after.st_ino) != self.identity or after.st_size < self.offset
                    or (current.st_dev, current.st_ino) != self.identity or current.st_size < self.offset):
                raise ValueError("rollout changed during tail read")


class QueueFailed(RuntimeError):
    """Queue admission failed before an app-server accepted the message."""


QUEUE_FULL_TTL_S = 300.0
_QUEUE_CAP = re.compile(r"queue cannot contain more than (\d+)")
_QUEUE_FULL: dict[str, dict] = {}  # per-process; thread_id -> {state, depth, at (monotonic)}
QUEUE_FULL_REPLY = "[unimatrix-peer-codex] not handed off: queue-full ({cap})"
QUEUE_FULL_REPLY_RE = re.compile(r"not handed off: queue-full \((\d+)\)")


class QueueFull(QueueFailed):
    """thread/queue/add refused because the thread's app-server queue is at its cap (-32600).

    `cap` is the app-server's submission limit, a lower bound on the pending depth."""

    def __init__(self, thread_id, cap) -> None:
        super().__init__(f"Codex thread queue is full (cap {cap}); not handed off")
        self.thread_id = thread_id
        self.cap = cap


class QueueNotSubmitted(QueueFailed):
    """The daemon route failed before the message was submitted, so nothing can be queued."""


def queue_full_state(thread_id) -> dict | None:
    """The live queue-full record for `thread_id`, or None once cleared or past QUEUE_FULL_TTL_S."""
    record = _QUEUE_FULL.get(thread_id)
    if record is not None and time.monotonic() - record["at"] >= QUEUE_FULL_TTL_S:
        _QUEUE_FULL.pop(thread_id, None)
        return None
    return record


def queue_full_clear(thread_id) -> None:
    """Forget a thread's queue-full record (an accepted send or a reconcile)."""
    _QUEUE_FULL.pop(thread_id, None)


def exec_env() -> dict:
    """Child env for a headless exec; on Windows the WindowsApps alias stubs are stripped from PATH
    with codex-exec-windows.py's own clean_path."""
    env = dict(os.environ)
    if os.name == "nt":
        spec = importlib.util.spec_from_file_location(
            "codex_exec_windows_for_peer", Path(__file__).resolve().parent / "codex-exec-windows.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        env["PATH"] = mod.clean_path(env.get("PATH", ""))
    return env


async def exec_turn(thread_id, text, timeout=None) -> str:
    """Headless one-shot turn: exactly one `codex exec` spawn, final agent message returned.

    Resumes the thread when its rollout exists, else runs a fresh one-shot. The prompt goes on
    stdin and the reply is read from --output-last-message. The wait ends when the child exits;
    an explicit `timeout` returns NO_REPLY when it passes; a non-zero exit raises RuntimeError.
    """
    resume = not thread_id.startswith("-") and rollout_path(thread_id) is not None
    import lib  # noqa: F401 -- bootstraps coordinator/bin/lib onto sys.path
    from cc_invoke import ensure_engine_on_path

    ensure_engine_on_path(__file__)
    from coordinator_core.temp_layout import managed_tempdir

    with tempfile.TemporaryDirectory(prefix="unimatrix-codex-exec-", dir=managed_tempdir()) as scratch:
        out = Path(scratch) / "last-message.txt"
        argv = [codex_binary(), "exec"] + (["resume"] if resume else []) + [
            "--skip-git-repo-check", "-o", str(out)] + ([thread_id] if resume else []) + ["-"]

        def run_child() -> bool:
            from _unimatrix import spawn_admission
            admission = spawn_admission.admit_before_spawn("unimatrix-peer-codex-exec", 1.0)
            if not admission.admitted:
                raise RuntimeError(f"codex exec not admitted: {admission.reason}")
            # A descendant can inherit stderr. Redirect it to a file so only the Codex child controls when we return.
            with (Path(scratch) / "stderr.txt").open("w+", encoding="utf-8", errors="replace") as stderr, subprocess.Popen(
                argv, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=stderr,
                text=True, encoding="utf-8", env=exec_env(),
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            ) as child:
                spawn_admission.register_spawn(admission, child)
                try:
                    if timeout is None:
                        child.communicate(text)
                    else:
                        child.communicate(text, timeout=timeout)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.communicate()
                    return False
                if child.returncode:
                    stderr.seek(0)
                    raise RuntimeError(f"codex exec failed ({child.returncode}): {stderr.read().strip()}")
                return True

        if not await asyncio.to_thread(run_child):
            return NO_REPLY
        try:
            return out.read_text(encoding="utf-8").strip() or NO_REPLY
        except OSError:
            return NO_REPLY


def is_turn_boundary(row) -> bool:
    """True for a rollout event row that ends a Codex turn (completed or aborted)."""
    p = row.get("payload") or {}
    return row.get("type") == "event_msg" and p.get("type") in TURN_BOUNDARY_EVENTS


async def _initialize_native(ws) -> None:
    await asyncio.wait_for(ws.call("initialize", {
        "clientInfo": {"name": "unimatrix_peer", "version": "1"},
        "capabilities": {"experimentalApi": True, "requiredHumanApproval": True},
    }), 2)
    await asyncio.wait_for(ws.send(json.dumps({"method": "initialized"})), 2)


async def _submit_native(ws, thread_id, text) -> str:
    message_id = str(uuid.uuid4())
    try:
        result = await asyncio.wait_for(ws.call("thread/queue/add", {
            "threadId": thread_id,
            "input": [{"type": "text", "text": text, "text_elements": []}],
            "clientUserMessageId": message_id, "responsesapiClientMetadata": None,
        }), 5)
    except RpcError as exc:
        cap = _QUEUE_CAP.search(exc.message) if exc.code == -32600 and isinstance(exc.message, str) else None
        if cap is None:
            raise
        _QUEUE_FULL[thread_id] = {"state": "queue-full", "depth": int(cap.group(1)), "at": time.monotonic()}
        raise QueueFull(thread_id, int(cap.group(1))) from exc
    except (OSError, ValueError, EOFError, KeyError) as exc:
        raise RuntimeError("Codex queue acknowledgement unavailable; delivery is uncertain") from exc
    receipt = result.get("queuedSubmission") if isinstance(result, dict) else None
    if not isinstance(receipt, dict) or not receipt.get("id") or receipt.get("clientUserMessageId") != message_id:
        raise RuntimeError("Codex queue acknowledgement did not identify this submission; delivery is uncertain")
    queue_full_clear(thread_id)
    return message_id


async def enqueue_native(endpoint, thread_id, text) -> str | None:
    """Return the confirmed client message ID, or None for legacy CLI submission (an unreachable control socket included)."""
    if sys.platform == "win32" and endpoint == socket_path():
        endpoint = str(codex_home() / CONTROL_SOCKET)
    try:
        if str(uuid.UUID(thread_id)) != thread_id:
            return None
    except (AttributeError, ValueError):
        return None
    ws = None
    try:
        try:
            ws = await asyncio.wait_for(WsClient.connect(endpoint, path="/rpc"), 2)
            await _initialize_native(ws)
        except (OSError, EOFError, ValueError, RuntimeError, KeyError):
            return None
        try:
            return await _submit_native(ws, thread_id, text)
        except RpcError as exc:
            if exc.code in (-32601, -32602):
                return None
            raise
    finally:
        if ws is not None:
            ws.writer.close()


def delivered_client_ids(rows, thread_id) -> set[str]:
    """clientUserMessageIds the thread already consumed, from its rollout's UserMessage `item_completed` rows."""
    out = set()
    for row in rows:
        payload = row.get("payload") if isinstance(row, dict) else None
        if not isinstance(payload, dict) or row.get("type") != "event_msg" or payload.get("type") != "item_completed":
            continue
        item = payload.get("item")
        if (isinstance(item, dict) and item.get("type") == "UserMessage" and payload.get("thread_id") == thread_id
                and isinstance(item.get("client_id"), str)):
            out.add(item["client_id"])
    return out


async def _queued_submissions(ws, thread_id) -> list[dict]:
    queued, cursor = [], None
    while True:
        params = {"threadId": thread_id, **({"cursor": cursor} if cursor else {})}
        result = await asyncio.wait_for(ws.call("thread/queue/list", params), 5)
        queued += [row for row in (result.get("data") or []) if isinstance(row, dict)]
        cursor = result.get("nextCursor")
        if not cursor:
            return queued


async def reconcile_queue(ws, thread_id, rows) -> dict:
    """Delete, one at a time, only the queued submissions whose clientUserMessageId the rollout `rows` show delivered.

    Undelivered submissions are never touched and no clear is issued. A failed delete leaves its
    submission in place and is counted under `failed`. Clears the thread's queue-full record when the
    remaining depth falls below the recorded cap."""
    delivered = delivered_client_ids(rows, thread_id)
    queued = await _queued_submissions(ws, thread_id)
    removed, failed = [], []
    for sub in queued:
        if sub.get("clientUserMessageId") not in delivered or not sub.get("id"):
            continue
        try:
            result = await asyncio.wait_for(ws.call("thread/queue/delete", {
                "threadId": thread_id, "queuedSubmissionId": sub["id"]}), 5)
        except (RpcError, OSError, ValueError, EOFError, asyncio.TimeoutError):
            failed.append(sub["id"])
            continue
        (removed if isinstance(result, dict) and result.get("deleted") else failed).append(sub["id"])
    remaining = len(queued) - len(removed)
    record = _QUEUE_FULL.get(thread_id)
    if removed and record is not None and remaining < record["depth"]:
        queue_full_clear(thread_id)
    return {"thread_id": thread_id, "queued": len(queued), "removed": removed, "failed": failed, "remaining": remaining}


async def reconcile_native(endpoint, thread_id) -> dict:
    """Connect to the app-server control socket and reconcile `thread_id`'s queue against its rollout."""
    if sys.platform == "win32" and endpoint == socket_path():
        endpoint = str(codex_home() / CONTROL_SOCKET)
    rows = await asyncio.to_thread(lambda: rollout_rows(rollout_path(thread_id)))
    ws = await asyncio.wait_for(WsClient.connect(endpoint, path="/rpc"), 2)
    try:
        await _initialize_native(ws)
        return await reconcile_queue(ws, thread_id, rows)
    finally:
        ws.writer.close()


ROLLOUT_CHUNK_BYTES = 64 * 1024
ROLLOUT_TAIL_BYTES = 256 * 1024
WITHDRAW_SKEW_S = 2.0
WITHDRAW_ERRORS = (OSError, EOFError, ValueError, RuntimeError, KeyError, TypeError, asyncio.TimeoutError)


def _rollout_row_time(row) -> float | None:
    stamp = row.get("timestamp") if isinstance(row, dict) else None
    if not isinstance(stamp, str):
        return None
    try:
        return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def rollout_rows_since(path, since) -> "Iterator[dict]":
    """Parsed rollout rows from the end of `path` backwards, read in chunks.

    invariant: the read stops after the first row stamped more than WITHDRAW_SKEW_S before `since` (epoch seconds) and covers
    the whole file when `since` is None; a fixed-size tail could miss an old echo and read it as absent, which duplicates the text."""
    if path is None:
        return
    with open(path, "rb") as stream:
        pos = stream.seek(0, os.SEEK_END)
        carry = b""
        while pos > 0:
            start = max(0, pos - ROLLOUT_CHUNK_BYTES)
            stream.seek(start)
            lines = (stream.read(pos - start) + carry).split(b"\n")
            pos = start
            carry, lines = (lines[0], lines[1:]) if pos > 0 else (b"", lines)
            for line in reversed(lines):
                try:
                    row = json.loads(line.decode("utf-8"))
                except (UnicodeDecodeError, ValueError):
                    continue
                if not isinstance(row, dict):
                    continue
                yield row
                stamped = _rollout_row_time(row)
                if since is not None and stamped is not None and stamped < since - WITHDRAW_SKEW_S:
                    return


def rollout_delivered_since(path, thread_id, since) -> set[str]:
    """clientUserMessageIds the rollout at `path` shows consumed, from rows no older than `since` (see rollout_rows_since)."""
    out: set[str] = set()
    for row in rollout_rows_since(path, since):
        out |= delivered_client_ids([row], thread_id)
    return out


def rollout_user_texts_since(thread_id, since) -> list[str]:
    """The text of every user row of the thread's rollout stamped no earlier than `since`; a coalesced queue item is one row holding several messages."""
    texts = []
    for row in rollout_rows_since(rollout_path(thread_id), since):
        payload = row.get("payload") or {}
        if row.get("type") == "response_item" and payload.get("role") == "user":
            texts += [c.get("text") for c in payload.get("content") or [] if isinstance(c, dict) and isinstance(c.get("text"), str)]
    return texts


async def withdraw_native(endpoint, thread_id, client_message_ids, since=None, timeout=1.0) -> dict:
    """Take the queued native copy of each client message id off `thread_id`'s queue; `{id: result}`.

    `delivered`: the rollout shows the id. `withdrawn`: thread/queue/delete reported deleted. `absent`: the id is in neither the
    queue nor the rollout, the rollout read after the queue listing. `unknown`: any error or timeout, or a delete that did not
    report deleted; the native copy may still run. One connection and one listing serve every id, and the whole call is bound by
    `timeout` seconds. `since` (epoch seconds of the oldest message) bounds the rollout read.
    The server is the one queue_turn enqueued on (the control socket), not the TUI's own server."""
    ids = list(dict.fromkeys(i for i in client_message_ids if isinstance(i, str) and i))
    out = {i: "unknown" for i in ids}
    if not ids:
        return out
    if sys.platform == "win32" and endpoint == socket_path():
        endpoint = str(codex_home() / CONTROL_SOCKET)
    ws = None
    try:
        async with asyncio.timeout(timeout):
            ws = await WsClient.connect(endpoint, path="/rpc")
            await _initialize_native(ws)
            queued = {sub.get("clientUserMessageId"): sub for sub in await _queued_submissions(ws, thread_id) if sub.get("id")}
            delivered = await asyncio.to_thread(lambda: rollout_delivered_since(rollout_path(thread_id), thread_id, since))
            for client_id in ids:
                sub = queued.get(client_id)
                if client_id in delivered:
                    out[client_id] = "delivered"
                elif sub is None:
                    out[client_id] = "absent"
                else:
                    try:
                        result = await ws.call("thread/queue/delete", {"threadId": thread_id, "queuedSubmissionId": sub["id"]})
                    except WITHDRAW_ERRORS:
                        continue
                    if isinstance(result, dict) and result.get("deleted"):
                        out[client_id] = "withdrawn"
    except WITHDRAW_ERRORS:
        pass
    finally:
        if ws is not None:
            ws.writer.close()
    return out


async def _running_turn_id(ws, thread_id) -> str | None:
    result = await asyncio.wait_for(ws.call("thread/turns/list", {
        "threadId": thread_id, "limit": 1, "sortDirection": "desc", "itemsView": "notLoaded",
    }), 3)
    turns = result.get("data") if isinstance(result, dict) else None
    latest = turns[0] if isinstance(turns, list) and turns and isinstance(turns[0], dict) else {}
    return latest.get("id") if latest.get("status") == "inProgress" and latest.get("id") else None


async def steer_native(endpoint, thread_id, text, outcome=None) -> str | None:
    """Append `text` to the thread's running turn via turn/steer; return the steered turn id.

    None means steer is unavailable or refused (no socket, no running turn, turn changed under us,
    method not found); the caller falls back to holding the message. Never raises on a refusal.
    A dict `outcome` gets `reason` (no-endpoint, connect-failed, no-running-turn or steer-refused) on None, and `sent` true
    once turn/steer left, since a lost reply after that may still have delivered.
    """
    def skip(reason) -> None:
        if outcome is not None:
            outcome["reason"] = reason
        return None

    if not endpoint:
        return skip("no-endpoint")
    if sys.platform == "win32" and endpoint == socket_path():
        endpoint = str(codex_home() / CONTROL_SOCKET)
    try:
        if str(uuid.UUID(thread_id)) != thread_id:
            return skip("no-endpoint")
    except (AttributeError, ValueError):
        return skip("no-endpoint")
    ws = None
    try:
        try:
            ws = await asyncio.wait_for(WsClient.connect(endpoint, path="/rpc"), 2)
            await _initialize_native(ws)
            turn_id = await _running_turn_id(ws, thread_id)
        except WITHDRAW_ERRORS:
            return skip("connect-failed")
        if not turn_id:
            return skip("no-running-turn")
        if outcome is not None:
            outcome["sent"] = True
        try:
            result = await asyncio.wait_for(ws.call("turn/steer", {
                "threadId": thread_id, "expectedTurnId": turn_id,
                "input": [{"type": "text", "text": text, "text_elements": []}],
                "clientUserMessageId": str(uuid.uuid4()),
            }), 5)
        except WITHDRAW_ERRORS:
            return skip("steer-refused")
        steered = result.get("turnId") if isinstance(result, dict) else None
        return steered if isinstance(steered, str) and steered else skip("steer-refused")
    finally:
        if ws is not None:
            ws.writer.close()


async def steer_thread(endpoints, thread_id, text, outcome=None) -> str | None:
    """`steer_native` against each of `endpoints` in order; the first steered turn id, else None.

    invariant: the next endpoint is tried only while no turn/steer has been sent (`outcome["sent"]`), so a lost steer reply never
    steers twice. `outcome["reason"]` is the first endpoint's skip reason, `no-endpoint` when none was given."""
    outcome = outcome if outcome is not None else {}
    outcome.pop("reason", None)
    first = None
    for endpoint in endpoints:
        turn_id = await steer_native(endpoint, thread_id, text, outcome)
        if turn_id:
            return turn_id
        first = first or outcome.get("reason")
        if outcome.get("sent"):
            break
    outcome["reason"] = first or "no-endpoint"
    return None


async def turn_running(endpoint, thread_id, private=None, timeout=1.0) -> bool | None:
    """True when `thread_id` has a running turn, False when it has none, None when that cannot be told.

    Asks `private` (the TUI's own server) first, then the control socket `endpoint`; the first server that answers decides. When
    neither knows the thread, a bounded rollout tail answers: task_started with no later turn boundary is True, a boundary last False."""
    try:
        async with asyncio.timeout(timeout):
            for server in (private, endpoint):
                if not server:
                    continue
                if sys.platform == "win32" and server == socket_path():
                    server = str(codex_home() / CONTROL_SOCKET)
                ws = None
                try:
                    ws = await WsClient.connect(server, path="/rpc")
                    await _initialize_native(ws)
                    return bool(await _running_turn_id(ws, thread_id))
                except WITHDRAW_ERRORS:
                    continue
                finally:
                    if ws is not None:
                        ws.writer.close()
    except WITHDRAW_ERRORS:
        return None
    return await asyncio.to_thread(_rollout_turn_running, thread_id)


def _rollout_turn_running(thread_id) -> bool | None:
    path = rollout_path(thread_id)
    if path is None:
        return None
    try:
        with open(path, "rb") as stream:
            size = stream.seek(0, os.SEEK_END)
            stream.seek(max(0, size - ROLLOUT_TAIL_BYTES))
            lines = stream.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return None
    running = None
    for line in (lines[1:] if size > ROLLOUT_TAIL_BYTES else lines):
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        if row.get("type") == "event_msg" and (row.get("payload") or {}).get("type") == "task_started":
            running = True
        elif is_turn_boundary(row):
            running = False
    return running


def _fleet_sender_label(text) -> str | None:
    """The `[<sender>]` label a fleet envelope the router handed over carries, else None.

    The router matches the same label shape inline at its codex outbox leg; keep both patterns
    in sync (this module deliberately does not import the router).
    """
    match = re.match(r"(?:\[Unimatrix sender role: [^\]\n]*\]\n)?\[([^\]\n]+)\] ", str(text))
    return match.group(1) if match else None


def _roster_module():
    """The roster sibling, loaded once per process (settings-home resolution only, no router import)."""
    global _ROSTER
    if _ROSTER is None:
        _ROSTER = _sibling("unimatrix-roster")
    return _ROSTER


_ROSTER = None


def _native_sender_thread(text, peers_file=None) -> str | None:
    """Thread id of the codex peer this box's registry names for a fleet envelope's sender label.

    Only a sender that is itself a codex thread on this box can own the TUI registration the
    native slot delegates through; every other sender keeps the queued-text route.
    """
    label = _fleet_sender_label(text)
    if not label:
        return None
    try:
        if peers_file is None:
            peers_file = _roster_module().delivery_settings_home() / "unimatrix" / "peers.json"
        rows = json.loads(Path(peers_file).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    for row in rows if isinstance(rows, list) else ():
        if isinstance(row, dict) and row.get("name") == label and row.get("vendor") == "codex":
            target = row.get("target")
            try:
                return target if str(uuid.UUID(str(target))) == str(target) else None
            except (ValueError, TypeError):
                return None
    return None


async def _sender_tui_registration(ws, thread_id) -> dict | None:
    """The thread's connected loopback codex_tui registration on this app-server, else None.

    The native slot delegates through the sender's own TUI registration, so a thread without
    one has no native slot (measured on 0.172.0: mcpServerStatus/list returns no row and
    mcpServer/tool/call answers `unknown MCP server 'codex_tui'`).
    """
    from urllib.parse import urlsplit

    try:
        reply = await asyncio.wait_for(
            ws.call("mcpServerStatus/list", {"threadId": thread_id, "serverName": "codex_tui"}), 2)
        (row,) = reply["data"] if isinstance(reply, dict) else ()
        origin = urlsplit(row["httpOrigin"]) if isinstance(row.get("httpOrigin"), str) else None
    except (OSError, EOFError, ValueError, RuntimeError, KeyError, TypeError):
        return None
    if (origin is not None and origin.scheme == "http" and origin.port is not None
            and origin.netloc == f"127.0.0.1:{origin.port}"
            and row.get("name") == "codex_tui" and row.get("runtimeStatus") == "connected"):
        return row
    return None


async def _send_message_to_thread(ws, sender_thread, thread_id, text, environment_id=None) -> dict:
    """Delegate `text` into `thread_id` through the sender TUI's send_message_to_thread tool."""
    params = {"threadId": sender_thread, "server": "codex_tui", "tool": "send_message_to_thread",
              "arguments": {"threadId": thread_id, "prompt": text}}
    if environment_id is not None:
        params["environmentId"] = environment_id
    result = await asyncio.wait_for(ws.call("mcpServer/tool/call", params), 5)
    if not isinstance(result, dict) or result.get("isError"):
        raise RuntimeError("send_message_to_thread receipt reported an error")
    return result


async def attempt_native_slot(sock, thread_id, text) -> str | None:
    """Deliver through the sender TUI's native send_message_to_thread slot; None when unavailable.

    Applicable only when the envelope names a sender that is itself a codex thread on this
    app-server with a connected TUI registration, the receiving thread is not TUI-held and the
    prompt fits the tool's 1000-byte bound. A proven miss returns None for the fallback route.
    Once the tool request can have been dispatched, an ambiguous receipt stops delivery.
    """
    if sys.platform == "win32" or len(str(text).encode("utf-8")) > NATIVE_SLOT_PROMPT_LIMIT:
        return None
    sender = _native_sender_thread(text)
    if not sender or sender == thread_id:
        return None
    ws = None
    try:
        try:
            ws = await asyncio.wait_for(WsClient.connect(sock, path="/rpc"), 2)
            await _initialize_native(ws)
            registration = await _sender_tui_registration(ws, sender)
            if registration is None:
                return None
        except (OSError, EOFError, ValueError, RuntimeError, KeyError, TypeError):
            return None
        try:
            result = await _send_message_to_thread(ws, sender, thread_id, text, registration.get("environmentId"))
            unrecognized = thread_id not in json.dumps(result)
        except RpcError as exc:
            if exc.code in (-32601, -32602) or (
                exc.code == -32603 and exc.message == "unknown MCP server 'codex_tui'"
            ):
                return None
            raise RuntimeError("Native Codex acknowledgement unavailable; delivery is uncertain") from exc
        except (OSError, EOFError, ValueError, RuntimeError, KeyError, TypeError) as exc:
            raise RuntimeError("Native Codex acknowledgement unavailable; delivery is uncertain") from exc
        # An accepted send whose receipt no longer names the thread is reported, never
        # re-sent: falling back to the socket route here would hand the envelope over twice.
        kind = "receipt, shape unrecognized, not re-delivered" if unrecognized else "receipt"
        return (f"native send_message_to_thread {kind}: sender thread {sender}, thread {thread_id}, "
                + json.dumps(result)[:200])
    finally:
        if ws is not None:
            ws.writer.close()


async def _windows_unix_stream(path):
    import ctypes
    import select

    encoded = os.fsencode(path)
    if not encoded or len(encoded) >= 108 or b"\0" in encoded:
        raise ValueError("invalid Windows AF_UNIX path")
    address = struct.pack("=H", 1) + encoded + b"\0"
    sock = socket.socket(1, socket.SOCK_STREAM, 0)
    try:
        winsock = ctypes.windll.ws2_32
        sock.setblocking(False)
        if winsock.connect(ctypes.c_size_t(sock.fileno()), address, len(address)):
            error = winsock.WSAGetLastError()
            if error != 10035:
                raise ctypes.WinError(error)
            _, writable, failed = await asyncio.to_thread(select.select, [], [sock], [sock], 0.2)
            if not writable and not failed:
                raise TimeoutError("Codex daemon connect timed out")
            error = sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
            if error:
                raise ctypes.WinError(error)
        return await asyncio.open_connection(sock=sock)
    except BaseException:
        sock.close()
        raise


def _unix_peer_pid(ws) -> int:
    if sys.platform == "win32":
        import ctypes

        handle = ctypes.c_size_t(ws.writer.get_extra_info("socket").fileno())
        pid, size = ctypes.c_ulong(), ctypes.c_ulong()
        winsock = ctypes.windll.ws2_32
        if winsock.WSAIoctl(handle, 0x58000100, None, 0, ctypes.byref(pid), 4,
                           ctypes.byref(size), None, None):
            raise ctypes.WinError(winsock.WSAGetLastError())
        return pid.value
    return ws.writer.get_extra_info("socket").getsockopt(0, 2)  # Darwin SOL_LOCAL, LOCAL_PEERPID


class _verified_daemon:
    """Async context manager yielding a WsClient connected to `endpoint` and verified as owned by `daemon`."""

    def __init__(self, endpoint, daemon) -> None:
        self.endpoint, self.daemon, self.ws = endpoint, daemon, None

    async def __aenter__(self) -> "WsClient":
        try:
            async with asyncio.timeout(0.45):
                self.ws = await WsClient.connect(self.endpoint, path="/rpc")
                if _unix_peer_pid(self.ws) != self.daemon:
                    raise QueueFailed("Codex control socket is owned by a different process")
                await _initialize_native(self.ws)
        except BaseException:
            self._close()
            raise
        return self.ws

    async def __aexit__(self, *exc_info) -> bool:
        self._close()
        return False

    def _close(self) -> None:
        if self.ws is not None:
            self.ws.writer.close()


async def _daemon_active_view(ws, thread_id, name, owns_listener) -> bool:
    from urllib.parse import urlsplit

    try:
        reply = await ws.call("mcpServerStatus/list", {"threadId": thread_id, "serverName": "codex_tui"})
        (server,) = reply["data"]
        http_origin = server["httpOrigin"]
        if not isinstance(http_origin, str):
            return False
        origin = urlsplit(http_origin)
        port = origin.port
        return (server["name"] == "codex_tui" and server["runtimeStatus"] == "connected" and port is not None
                and origin.scheme == "http" and origin.netloc == f"127.0.0.1:{port}"
                and await asyncio.to_thread(owns_listener, name, port))
    except (OSError, EOFError, ValueError, RuntimeError, KeyError, TypeError):
        return False


async def daemon_enqueue(endpoint, thread_id, name, daemon, owns_listener, text) -> dict:
    """Prove the thread's native view and queue on the same verified daemon connection.

    A failure before submission starts raises QueueNotSubmitted; a later one propagates unchanged."""
    submitting = False
    try:
        async with _verified_daemon(endpoint, daemon) as ws:
            async with asyncio.timeout(0.45):
                if not await _daemon_active_view(ws, thread_id, name, owns_listener):
                    raise QueueNotSubmitted("Codex peer has no matching active native view")
            submitting = True
            message_id = await _submit_native(ws, thread_id, text)
    except Exception as exc:
        if submitting:
            raise
        raise QueueNotSubmitted(str(exc) or type(exc).__name__) from exc
    return {"queued": True, "msg_id": message_id}


async def daemon_ready_names(endpoint, daemon, candidates, owns_listener) -> set[str]:
    """Check only displayed bound threads, sharing one connection and one supplied view snapshot."""
    ready = set()
    try:
        async with asyncio.timeout(0.45), _verified_daemon(endpoint, daemon) as ws:
            for name, thread_id in candidates.items():
                if await _daemon_active_view(ws, thread_id, name, owns_listener):
                    ready.add(name)
    except (OSError, EOFError, ValueError, RuntimeError, KeyError, TypeError):
        pass
    return ready


_DEAD_SOCKET_SPELLINGS = ("refused", "os error 10061", "os error 2", "connection refused", "no such file")


def _dead_control_socket(reason) -> bool:
    """True when a `codex queue` failure means no app-server holds the control socket (nothing was enqueued).

    The bare spellings (refused, missing socket) count only beside a connect failure, so a missing
    thread or rollout file never reads as a dead daemon.
    """
    low = (reason or "").lower()
    if reason == "no app-server" or low.startswith("error: failed to connect to remote app server"):
        return True
    return "connect" in low and any(spelling in low for spelling in _DEAD_SOCKET_SPELLINGS)


async def _endpoint_gone(endpoint) -> bool | None:
    """Report listener absence, presence or an inconclusive control-socket probe."""
    if not Path(endpoint).is_absolute():
        return None
    connect = _windows_unix_stream if sys.platform == "win32" else asyncio.open_unix_connection
    try:
        _, writer = await asyncio.wait_for(connect(endpoint), 2)
    except (FileNotFoundError, ConnectionRefusedError):
        return True
    except OSError as exc:
        if getattr(exc, "winerror", None) in (10061, 2, 3):
            return True
        return None
    except ValueError:
        return None
    writer.close()
    await writer.wait_closed()
    return False


# Callable the caller sets to learn the app-server `clientUserMessageId` of the native enqueue `queue_turn` makes.
CLIENT_ID_SINK = contextvars.ContextVar("unimatrix_peer_codex_client_id_sink", default=None)
# Callable the caller sets; `queue_turn` calls it at each peer turn boundary seen before its own item echoes.
TURN_BOUNDARY_SINK = contextvars.ContextVar("unimatrix_peer_codex_turn_boundary_sink", default=None)


async def queue_turn(thread_id, text, timeout=None, interval=1.0, on_queued=None, on_echoed=None,
                     sock=None) -> str:
    """Queue `text` onto a thread whose TUI holds it (`codex queue`), then read the reply from the rollout.

    Seeks the rollout EOF first, waits for the queued message to appear as a user row,
    and returns the first final assistant message after that row (so a turn already in flight
    when the message was queued is not mistaken for the reply). A witnessed listener loss
    ends the wait after one last rollout read. `on_queued` fires after enqueue, before waiting
    for the reply. `on_echoed` fires when the queued text's user row appears.
    """
    try:
        tail = RolloutTail(thread_id)
    except (OSError, ValueError):
        tail = None  # Observation failure must never suppress the requested enqueue.
    endpoint = sock or socket_path()
    try:
        client_message_id = await enqueue_native(endpoint, thread_id, text)
    except QueueFull as full:
        return QUEUE_FULL_REPLY.format(cap=full.cap)
    sink = CLIENT_ID_SINK.get()
    if client_message_id and sink is not None:
        try:
            sink(client_message_id)
        except Exception:  # a witness failure never suppresses the delivery
            pass
    if client_message_id is None:
        remote = "unix://"
        if sys.platform != "win32" and Path(endpoint).is_absolute() and Path(endpoint) != codex_home() / CONTROL_SOCKET:
            remote += str(endpoint)
        else:
            endpoint = codex_home() / CONTROL_SOCKET
        codex = codex_binary()
        argv = [codex, "--remote", remote, "queue", "--thread", thread_id, "--message", text]
        flags = {"capture_output": True, "text": True, "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
        proc = await asyncio.to_thread(subprocess.run, argv, **flags)
        reason = (proc.stderr or "").strip()
        if proc.returncode != 0 and remote == "unix://" and _dead_control_socket(reason):
            first_reason = reason
            started = await asyncio.to_thread(subprocess.run, [codex, "app-server", "daemon", "start"], **flags)
            proc = await asyncio.to_thread(subprocess.run, argv, **flags)
            reason = (proc.stderr or "").strip()
            if proc.returncode != 0 and _dead_control_socket(reason):
                raise QueueFailed(f"no live Codex app-server for this box; daemon start {started.returncode}: "
                                  f"{first_reason}")
        if proc.returncode != 0:
            cap = _QUEUE_CAP.search(reason)
            if cap is not None:
                _QUEUE_FULL[thread_id] = {"state": "queue-full", "depth": int(cap.group(1)), "at": time.monotonic()}
                return QUEUE_FULL_REPLY.format(cap=int(cap.group(1)))
            message = f"codex queue failed ({proc.returncode}): {reason}"
            if (reason == "no app-server" or reason.lower().startswith("error: failed to connect to remote app server")
                    or reason.lower().startswith("error: unrecognized subcommand")):
                raise QueueFailed(message)
            raise RuntimeError(message + "; delivery is uncertain")
    if on_queued is not None:
        on_queued()
    if tail is None:
        return NO_REPLY  # Enqueued once, but no trustworthy pre-enqueue baseline.
    loop = asyncio.get_running_loop()
    deadline = None if timeout is None else loop.time() + timeout
    saw_listener = bool(client_message_id)
    listener_gone = False
    next_probe = loop.time()
    echoed = False
    active_turn = None
    while True:
        try:
            for row in list(tail.rows()):
                payload = row.get("payload") or {}
                if not isinstance(payload, dict):
                    return NO_REPLY
                if payload.get("thread_id") and payload["thread_id"] != thread_id:
                    continue
                event = payload.get("type") if row.get("type") == "event_msg" else None
                meta = payload.get("internal_chat_message_metadata_passthrough") or {}
                if not isinstance(meta, dict):
                    return NO_REPLY
                turn = payload.get("turn_id") or meta.get("turn_id")
                if event == "task_started" or row.get("type") == "turn_context":
                    if echoed and (not active_turn or turn != active_turn):
                        return NO_REPLY
                    active_turn = turn
                    continue
                if is_turn_boundary(row):
                    if active_turn and turn and turn != active_turn:
                        continue
                    if echoed:
                        return NO_REPLY
                    active_turn = None
                    boundary = TURN_BOUNDARY_SINK.get()
                    if boundary is not None:
                        try:
                            boundary()
                        except Exception as e:  # a held-drain failure never ends the wait
                            print(f"unimatrix-peer-codex: turn-boundary sink failed: {type(e).__name__}: {e}",
                                  file=sys.stderr)
                    continue
                is_user = (row.get("type") == "response_item" and payload.get("type") == "message"
                           and payload.get("role") == "user")
                item = payload.get("item", {}) if event == "item_completed" else {}
                consumed = isinstance(item, dict) and item.get("type") == "UserMessage"
                if not echoed:
                    if client_message_id:
                        echoed = bool(consumed and turn and payload.get("thread_id") == thread_id
                                      and item.get("client_id") == client_message_id)
                    else:
                        echoed = is_user and user_text(row) == text
                    if echoed:
                        active_turn = turn or active_turn
                        if on_echoed is not None:
                            on_echoed()
                    continue
                if is_user or (consumed and client_message_id and item.get("client_id") != client_message_id):
                    return NO_REPLY
                if event == "user_message" and payload.get("message") != text:
                    return NO_REPLY
                if active_turn and turn and active_turn != turn:
                    continue
                reply = assistant_text(row)
                if reply and (not client_message_id or turn == active_turn):
                    return reply
        except (OSError, ValueError):
            return NO_REPLY
        if listener_gone or (deadline is not None and loop.time() >= deadline):
            return NO_REPLY
        if loop.time() >= next_probe:
            gone = await _endpoint_gone(endpoint)
            listener_gone = saw_listener and gone is True
            saw_listener = saw_listener or gone is False
            next_probe = loop.time() + ENDPOINT_PROBE_SECONDS
            if listener_gone:
                continue  # The reply may have been written while the probe was in flight.
        await asyncio.sleep(interval)


def appended_rows(path, offset):
    """Complete JSONL rows after a byte offset; retain a torn tail for the next read.

    Polling reads only newly appended bytes, never a growing thread's entire history.
    """
    if path is None:
        return [], offset
    try:
        with path.open("rb") as file:
            if file.seek(0, 2) < offset:
                offset = 0
            file.seek(offset)
            data = file.read()
    except OSError:
        return [], offset
    complete, separator, _ = data.rpartition(b"\n")
    if not separator:
        return [], offset
    rows = []
    for line in complete.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows, offset + len(complete) + 1


async def turn_reply(ws, thread_id, text, timeout) -> str:
    """turn/start on an initialized client, then the agent's final text from its stream."""
    started = await ws.call("turn/start", {"threadId": thread_id, "input": [{"type": "text", "text": text}]}, timeout)
    turn_id = (started.get("turn") or {}).get("id")
    if not turn_id:
        return NO_REPLY
    return await _turn_final_text(ws, thread_id, turn_id, timeout)


async def _turn_final_text(ws, thread_id, turn_id, timeout) -> str:
    """The agent's final text for `turn_id` from the client's notification stream, or NO_REPLY when the turn does not complete."""
    final, deltas = "", {}
    while True:
        msg = json.loads(await ws.recv() if timeout is None else await asyncio.wait_for(ws.recv(), timeout))
        method, params = msg.get("method"), msg.get("params") or {}
        if params.get("threadId") != thread_id:
            continue
        if method == "turn/completed":
            turn = params.get("turn") or {}
            if turn.get("id") == turn_id:
                return (final or NO_REPLY) if turn.get("status") == "completed" else NO_REPLY
        elif params.get("turnId") == turn_id:
            if method == "item/agentMessage/delta" and params.get("itemId"):
                deltas.setdefault(params["itemId"], []).append(params.get("delta", ""))
            elif method == "item/completed":
                item = params.get("item") or {}
                if item.get("type") == "agentMessage" and item.get("phase") in (None, "final_answer"):
                    final = item.get("text") or "".join(deltas.get(item.get("id"), [])) or final


async def stdio_turn(thread_id, text, timeout=None) -> str:
    """Windowless headless turn on its own `codex app-server --stdio` child; the child dies with the turn, so it never registers a face.

    Resumes the thread when its rollout exists, else starts a fresh thread. Returns the agent's text.
    """
    ws = await StdioClient.spawn()
    try:
        await ws.call("initialize", {"clientInfo": {"name": "claude_bridge", "version": "0.1.0"}}, timeout)
        await ws.send(json.dumps({"method": "initialized"}))
        if not thread_id.startswith("-") and rollout_path(thread_id) is not None:
            await ws.call("thread/resume", {"threadId": thread_id, "excludeTurns": True}, timeout)
        else:
            thread_id = (await ws.call("thread/start", {}, timeout))["thread"]["id"]
        return await turn_reply(ws, thread_id, text, timeout)
    finally:
        await ws.close()


async def queue_or_exec(thread_id, text, timeout, on_queued=None, on_echoed=None, sock=None) -> str:
    """Queue onto a live app-server; when `codex queue` is refused (nothing enqueued), run a headless turn.

    On win32 the headless turn is stdio_turn; elsewhere a `codex exec` one-shot.
    """
    try:
        return await queue_turn(thread_id, text, timeout, on_queued=on_queued, on_echoed=on_echoed, sock=sock)
    except QueueFailed:
        if sys.platform == "win32":
            return await stdio_turn(thread_id, text, timeout)
        return await exec_turn(thread_id, text, timeout)


def _session_server_module() -> "ModuleType | None":
    try:
        from coordinator_core.codex_status import session_server
    except ImportError:
        from _unimatrix.hook_roots import HookRootsError, hook_engine_root, place_engine_root_on_path

        try:
            place_engine_root_on_path(hook_engine_root(__file__))
        except HookRootsError:
            return None
        from coordinator_core.codex_status import session_server
    return session_server


def _private_session_socket(thread_id) -> str | None:
    module = _session_server_module()
    record = module.read_record(thread_id) if module else None
    return record["sock"] if record else None


def _tui_session_endpoint(thread_id, cwd) -> str | None:
    """Endpoint of the server holding a TUI thread: the private session socket on posix, the directory's loopback ws daemon on win32.

    None when no live-looking endpoint is recorded; the caller then keeps the queue route.
    """
    if sys.platform != "win32":
        return _private_session_socket(thread_id)
    module = _session_server_module() if cwd else None
    port = module.read_directory_port(str(cwd)) if module else None
    return f"ws://127.0.0.1:{port}" if port else None


def _endpoint_path(endpoint) -> str:
    return "/" if isinstance(endpoint, str) and endpoint.startswith("ws://") else "/rpc"


async def _steer_active_turn(sock, thread_id, text) -> str | None:
    ws = None
    try:
        try:
            async with asyncio.timeout(0.4):
                ws = await WsClient.connect(sock, path=_endpoint_path(sock))
                await _initialize_native(ws)
                listed = await ws.call("thread/turns/list", {
                    "threadId": thread_id, "limit": 1, "sortDirection": "desc", "itemsView": "summary",
                })
        except (OSError, EOFError, ValueError, RuntimeError, TimeoutError):
            return None
        turn_id = next(
            (turn.get("id") for turn in listed.get("data", []) if turn.get("status") == "inProgress"),
            None,
        )
        if not turn_id:
            return None
        try:
            receipt = await asyncio.wait_for(ws.call("turn/steer", {
                "threadId": thread_id, "expectedTurnId": turn_id,
                "input": [{"type": "text", "text": text}],
            }), 0.4)
        except (OSError, EOFError, ValueError, RuntimeError) as exc:
            if isinstance(exc, RpcError) and exc.code in (-32601, -32602):
                return None
            raise RuntimeError("Codex steering acknowledgement unavailable; delivery is uncertain") from exc
        if not isinstance(receipt, dict) or receipt.get("turnId") != turn_id:
            raise RuntimeError("Codex steering receipt did not identify the active turn; delivery is uncertain")
        return f"[unimatrix-peer-codex] accepted by active turn {turn_id}; application reply pending"
    finally:
        if ws is not None:
            ws.writer.close()


# Callable the caller sets; `codex_turn` calls it with {"idle": True, "woke": {...}} before the message is queued
# or the turn starts, for a thread with no running turn, so the sender line says whether the recipient was woken.
IDLE_WAKE_SINK = contextvars.ContextVar("unimatrix_peer_codex_idle_wake_sink", default=None)


def _report_idle_wake(woke, reason=None) -> None:
    """Hand the router `{"idle": True, "woke": {"woke": bool[, "vendor", "reason"]}}` for this delivery."""
    sink = IDLE_WAKE_SINK.get()
    if sink is None:
        return
    detail = {"woke": True, "vendor": "codex"} if woke else {"woke": False, "reason": reason}
    try:
        sink({"idle": True, "woke": detail})
    except Exception:  # a witness failure never suppresses the delivery
        pass


class TurnNotStarted(RuntimeError):
    """A thread proven idle on its private session server refused or lost `turn/start`; nothing was queued."""


async def start_idle_turn(sock, thread_id, text, timeout=None, on_queued=None, on_echoed=None,
                          outcome=None) -> str | None:
    """Start a turn on a thread whose private session server shows no running turn, and return the agent's text.

    None means the turn was not ours to start (no connection, or a turn is already running), so the caller keeps its
    steer or queue route; a dict `outcome` gets `running` or `unreachable` set true to say which.
    Raises TurnNotStarted when the thread is idle but `turn/start` fails.
    `on_queued` and `on_echoed` both fire as soon as `turn/start` returns: its acceptance is the echo here, so no
    item-start evidence is awaited before the held queue flushes.
    """
    ws = None
    try:
        try:
            ws = await asyncio.wait_for(WsClient.connect(sock, path=_endpoint_path(sock)), 2)
            await _initialize_native(ws)
            if await _running_turn_id(ws, thread_id):
                if outcome is not None:
                    outcome["running"] = True
                return None
        except (OSError, EOFError, ValueError, RuntimeError, KeyError, TypeError, asyncio.TimeoutError):
            if outcome is not None:
                outcome["unreachable"] = True
            return None
        try:
            started = await asyncio.wait_for(ws.call("turn/start", {
                "threadId": thread_id, "input": [{"type": "text", "text": text, "text_elements": []}],
            }), timeout or 10)
            turn_id = (started.get("turn") or {}).get("id") if isinstance(started, dict) else None
        except asyncio.TimeoutError as exc:
            raise TurnNotStarted(f"idle Codex thread {thread_id} did not start the turn: turn/start timed out; "
                                 "the turn may have started, so check the thread before resending") from exc
        except (OSError, EOFError, ValueError, RuntimeError, KeyError, TypeError) as exc:
            raise TurnNotStarted(f"idle Codex thread {thread_id} did not start the turn: {exc}") from exc
        if not turn_id:
            raise TurnNotStarted(f"idle Codex thread {thread_id} returned no turn id from turn/start")
        if on_queued is not None:
            on_queued()
        if on_echoed is not None:
            on_echoed()
        return await _turn_final_text(ws, thread_id, turn_id, timeout)
    finally:
        if ws is not None:
            ws.writer.close()


async def codex_turn(sock, thread_id, text, timeout=None, tui_held=False, on_queued=None,
                     on_echoed=None, cwd=None) -> str:
    """One user turn into the live thread; returns the agent's text.

    A TUI-held thread with a live private session server accepts local Codex messages into its
    active turn and starts a turn when idle (`start_idle_turn`); other TUI-held threads use the queue.
    On win32 the endpoint is the `cwd` directory's loopback ws app-server daemon (`_tui_session_endpoint`),
    and every sender is steered into the running turn, not only local Codex threads. A thread not held
    by a TUI is first offered the native send_message_to_thread slot (`attempt_native_slot`) when
    the sender is a Codex thread with a connected TUI registration on this app-server; every miss
    keeps the socket route below: the turn goes through the app-server socket, falling back to the
    queue when the socket is absent or unconnectable, and to a headless `codex exec` one-shot
    (`exec_turn`) when the queue finds no live app-server either.
    No wall deadline: a closed socket, a dead stdio child or an exited exec ends the wait; an
    explicit `timeout` bounds each wait for the next server message.
    """
    if tui_held:
        private = _tui_session_endpoint(thread_id, cwd)
        if private:
            if sys.platform == "win32" or _native_sender_thread(text):
                steered = await _steer_active_turn(private, thread_id, text)
                if steered is not None:
                    if on_queued is not None:
                        on_queued()
                    return steered
            outcome = {}

            def woken() -> None:
                _report_idle_wake(True)
                if on_queued is not None:
                    on_queued()

            started = await start_idle_turn(private, thread_id, text, timeout, on_queued=woken,
                                            on_echoed=on_echoed, outcome=outcome)
            if started is not None:
                return started
            if not outcome.get("running"):
                _report_idle_wake(False, "private session server unreachable: no turn could be started")
        else:
            _report_idle_wake(False, "no private session server for this thread: no turn can be started")
        return await queue_turn(thread_id, text, timeout, on_queued=on_queued, on_echoed=on_echoed, sock=sock)
    if sys.platform == "win32":
        return await queue_or_exec(thread_id, text, timeout, on_queued=on_queued, on_echoed=on_echoed)
    native = await attempt_native_slot(sock, thread_id, text)
    if native is not None:
        return native
    try:
        ws = await WsClient.connect(sock)
    except OSError:
        return await queue_or_exec(thread_id, text, timeout, on_queued=on_queued, on_echoed=on_echoed, sock=sock)
    try:
        await ws.call("initialize", {"clientInfo": {"name": "claude_bridge", "version": "0.1.0"}}, timeout)
        await ws.send(json.dumps({"method": "initialized"}))
        await ws.call("thread/resume", {"threadId": thread_id, "excludeTurns": True}, timeout)
        return await turn_reply(ws, thread_id, text, timeout)
    finally:
        await ws.close()


def _sibling(name) -> "ModuleType":
    spec = importlib.util.spec_from_file_location(name.replace("-", "_") + "_for_peer", Path(__file__).resolve().parent / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _has_em_row(peers_file, thread_id) -> bool:
    """True when peers_file already holds a role=em row for the codex thread."""
    try:
        data = json.loads(Path(peers_file).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    rows = data.get("peers") if isinstance(data, dict) else data
    return any(isinstance(r, dict) and r.get("vendor") == "codex" and r.get("target") == thread_id
               and r.get("role") == "em" for r in rows or [])


def register_face(thread_id, holder_pid, peers_file=None, registry_dir=None, launched=False) -> str:
    """Upsert the thread into peers.json as a Codex face held by `holder_pid`; returns "added", "rebound", "present" or "not-em".

    Only an EM is written: the thread classifies as an EM through the session-start hook's `_is_child`
    gate (`launched` stands in for the launch source of a thread the launcher started itself), or it
    already has an EM row. A worker, subagent or retained-worker thread returns "not-em" and writes nothing.
    The row carries the engine-owned address and the holder, so the router lists the face while
    that process lives and marks it stale when it dies. Raises RuntimeError when the engine has bound
    no address to the thread.
    """
    hook = _sibling("unimatrix-codex-hook-sessionstart")
    if peers_file is None:
        peers_file = _sibling("unimatrix-peer-router").default_peers_file()
    if registry_dir is None:
        registry_dir = _sibling("unimatrix-roster").delivery_settings_home() / "host-sessions" / "codex"
    payload = {"session_id": thread_id, "thread_id": thread_id}
    if hook._retained_worker(thread_id, registry_dir) or (
            hook._is_child(payload, registry_dir, launched=launched) and not _has_em_row(peers_file, thread_id)):
        return "not-em"
    address = _sibling("unimatrix-peer-contract").read_codex_address(registry_dir, thread_id, socket.gethostname())
    if not address:
        raise RuntimeError(f"codex thread {thread_id} is unbound: no engine address")
    return hook.register_peer(peers_file, address["name"], "codex", thread_id, address=address,
                              holder=hook.codex_holder(holder_pid), role="em")


async def _prime_face(ws, thread_id) -> None:
    """Run the priming turn until the app-server completes it or disconnects."""
    await ws.call("turn/start", {"threadId": thread_id, "input": [{"type": "text", "text": FACE_PRIME}]})
    while json.loads(await ws.recv()).get("method") != "turn/completed":
        pass


async def start_thread(sock, timeout=30, cwd=None, on_ready=None, hold=False) -> str:
    """Create a thread on the running app-server daemon (initialize, thread/start, one priming turn); returns its id.

    Never spawns a daemon: an absent socket raises. Windows Python has no unix sockets and the
    daemon proxy resets, so there the thread lives on a windowless `codex app-server --stdio` child
    that is registered as the face's holder; with `hold` the child is kept alive after `on_ready(thread_id)`
    until this task is cancelled, because the face is live only while its holder is.
    """
    try:
        ws = await (StdioClient.spawn(cwd) if sys.platform == "win32" else WsClient.connect(sock))
    except (asyncio.IncompleteReadError, OSError) as e:
        raise RuntimeError(f"app-server daemon not reachable at {sock}") from e
    try:
        await ws.call("initialize", {"clientInfo": {"name": "claude_bridge", "version": "0.1.0"}}, timeout)
        await ws.send(json.dumps({"method": "initialized"}))
        thread_id = (await ws.call("thread/start", {"cwd": cwd} if cwd else {}, timeout))["thread"]["id"]
        # A thread is a router face only once its rollout and state row exist, which the first turn writes.
        await _prime_face(ws, thread_id)
        if ws.proc is not None:
            register_face(thread_id, ws.proc.pid, launched=True)
        if on_ready:
            on_ready(thread_id)
        if hold and ws.proc is not None:
            await asyncio.Event().wait()
        return thread_id
    finally:
        await ws.close()


def main(argv=None) -> int:
    """`unimatrix-peer-codex.py <thread-id> <text>`: one turn into the thread; prints the reply.

    `unimatrix-peer-codex.py --start-face [cwd]`: start a thread on the daemon socket; prints its id.
    `unimatrix-peer-codex.py reconcile <thread-id>`: delete only already-delivered queued submissions; prints a JSON summary.
    """
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv[:1] == ["--start-face"] and len(argv) <= 2:
        try:
            asyncio.run(start_thread(socket_path(), cwd=argv[1] if len(argv) == 2 else None,
                                     on_ready=lambda tid: print(tid, flush=True), hold=True))
        except KeyboardInterrupt:
            pass
        return 0
    if len(argv) == 2 and argv[0] == "reconcile":
        print(json.dumps(asyncio.run(reconcile_native(socket_path(), argv[1]))))
        return 0
    if len(argv) != 2:
        sys.exit("usage: unimatrix-peer-codex.py <thread-id> <text> | --start-face [cwd] | reconcile <thread-id>")
    print(asyncio.run(codex_turn(socket_path(), argv[0], argv[1])))
    return 0


if __name__ == "__main__":
    if any(_a in ("-h", "--help") for _a in __import__("sys").argv[1:]):
        print("usage: unimatrix-peer-codex [-h]\nunimatrix Codex peer")
        raise SystemExit(0)
    sys.exit(main())
