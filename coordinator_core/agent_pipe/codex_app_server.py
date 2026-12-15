"""PROTOTYPE: agent_pipe.codex_app_server -- JSON-RPC client for the codex app-server, over `codex app-server proxy`.

TRAP: the proxy is a byte pipe and codex owns the OS socket (Unix socket or named pipe). The
daemon speaks WebSocket (RFC 6455) over that pipe, so bare newline JSON gets no reply: the client
writes an HTTP upgrade, then exchanges masked client text frames, one JSON-RPC message per frame.
A connection that did not start the thread receives only `thread/status/changed` for it, so a
delivery's replies are read back with `thread/turns/list` once the thread goes idle.
Never `thread/resume`: it fails with "no rollout found" on a loaded thread that has no turn yet.
A thread mid-turn gets `turn/steer` with `expectedTurnId` instead of a second `turn/start`.
"""
from __future__ import annotations

import base64
import json
import os
import queue
import socket
import struct
import subprocess
import threading
import time
from contextlib import contextmanager
from typing import Any, Callable, Iterator, Optional

from coordinator_core.agent_pipe.acp import stamped_env
from coordinator_core.agent_pipe.contract import KIND_CODEX
from coordinator_core.agent_pipe.session_driver import (
    ALLOW_ALWAYS,
    ALLOW_ONCE,
    REJECT_ONCE,
    ApprovalCallback,
    Decision,
    PermissionRequest,
    SessionHandle,
    Update,
)
from coordinator_core.codex_runner.codex_spawn_env import shape_codex_child
from coordinator_core.codex_runner.sandbox_preflight import SandboxSetupRefused

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_CLIENT_INFO = {"name": "coordinator-agent-pipe", "version": "1"}
_HANDSHAKE_TIMEOUT_S = 15.0
_ENQUEUE_REQUEST_S = 0.2


class AppServerError(Exception):
    """A JSON-RPC error response, or a transport loss after the handshake (code -1)."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(f"{message} (code {code})")
        self.code = code
        self.message = message


class AppServerUnreachable(AppServerError):
    """The daemon could not be reached: the proxy failed to spawn or closed before `initialize` returned."""


def _frame(payload: bytes, opcode: int = 0x1) -> bytes:
    """One masked client frame (FIN set); servers reject unmasked client frames."""
    n = len(payload)
    if n < 126:
        head = struct.pack("!BB", 0x80 | opcode, 0x80 | n)
    elif n < 1 << 16:
        head = struct.pack("!BBH", 0x80 | opcode, 0x80 | 126, n)
    else:
        head = struct.pack("!BBQ", 0x80 | opcode, 0x80 | 127, n)
    mask = os.urandom(4)
    return head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload))


def _read_exact(stream, n: int) -> bytes:
    if n <= 0:
        return b""
    first = stream.read(n)
    if not first:
        raise EOFError("proxy closed")
    if len(first) == n:
        return first
    chunks = [first]
    remaining = n - len(first)
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            raise EOFError("proxy closed")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _read_upgrade_reply(stream) -> bytes:
    head = b""
    while not head.endswith(b"\r\n\r\n"):
        head += _read_exact(stream, 1)
    return head


def _read_message(stream) -> tuple[int, bytes]:
    """(opcode, payload) of one complete message; continuation frames are joined."""
    data = b""
    first_opcode = 0
    while True:
        b0, b1 = _read_exact(stream, 2)
        opcode = b0 & 0x0F
        n = b1 & 0x7F
        if n == 126:
            (n,) = struct.unpack("!H", _read_exact(stream, 2))
        elif n == 127:
            (n,) = struct.unpack("!Q", _read_exact(stream, 8))
        mask = _read_exact(stream, 4) if b1 & 0x80 else None
        payload = _read_exact(stream, n)
        if mask:
            payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        if opcode >= 0x8:
            return opcode, payload
        if opcode:
            first_opcode = opcode
        data += payload
        if b0 & 0x80:
            return first_opcode, data


class _Conn:
    """An initialized JSON-RPC connection; a reader thread feeds `inbox` so waits can time out."""

    def __init__(self, reader, send_bytes: Callable[[bytes], None]) -> None:
        self.reader = reader
        self.send_bytes = send_bytes
        self.inbox: "queue.Queue[Any]" = queue.Queue()
        self._next_id = 0
        self.upgraded = threading.Event()
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self) -> None:
        try:
            reply = _read_upgrade_reply(self.reader)
            if b" 101 " not in reply.split(b"\r\n", 1)[0]:
                raise EOFError("upgrade refused")
            self.upgraded.set()
            while True:
                opcode, payload = _read_message(self.reader)
                if opcode == 0x8:
                    raise EOFError("ws close")
                if opcode == 0x9:
                    self.inbox.put(("ping", payload))
                elif opcode == 0x1:
                    self.inbox.put(("msg", json.loads(payload)))
        except (EOFError, OSError, ValueError) as exc:
            self.inbox.put(("eof", str(exc)))

    def send(self, obj: dict) -> None:
        self._write(_frame(json.dumps(obj).encode()))

    def _write(self, data: bytes) -> None:
        try:
            self.send_bytes(data)
        except (OSError, ValueError) as exc:
            raise AppServerError(-1, f"proxy write failed: {exc}") from exc

    def upgrade(self, host: str = "localhost") -> None:
        key = base64.b64encode(os.urandom(16)).decode()
        self._write(
            (f"GET / HTTP/1.1\r\nHost: {host}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
             f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode()
        )

    def next_message(self, deadline: Optional[float], unreachable: bool = False) -> dict:
        """The next JSON message; answers pings; raises on EOF or deadline.

        With no deadline, the reader's EOF is ordered after all buffered replies.
        """
        exc_cls = AppServerUnreachable if unreachable else AppServerError
        while True:
            wait = None if deadline is None else deadline - time.monotonic()
            if wait is not None and wait <= 0:
                raise exc_cls(-1, "timed out waiting for the app-server")
            try:
                kind, val = self.inbox.get(timeout=wait)
            except queue.Empty:
                raise exc_cls(-1, "timed out waiting for the app-server") from None
            if kind == "ping":
                self._write(_frame(val, 0xA))
            elif kind == "eof":
                raise exc_cls(-1, f"app-server connection closed: {val}")
            else:
                return val

    def request(self, method: str, params: dict, deadline: Optional[float], unreachable: bool = False) -> Any:
        """Send a request, skip unrelated messages, return its `result`; a JSON-RPC error raises.

        TRAP: notifications arriving before the response are dropped, so `deliver` relies on the
        daemon answering `turn/start` before it emits that turn's notifications.
        """
        self._next_id += 1
        rid = self._next_id
        self.send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        while True:
            msg = self.next_message(deadline, unreachable)
            if msg.get("id") == rid and "method" not in msg:
                err = msg.get("error")
                if err:
                    raise AppServerError(int(err.get("code", -1)), str(err.get("message", "")))
                return msg.get("result")


@contextmanager
def _connect(argv: list[str], *, experimental: bool = False, timeout: float = _HANDSHAKE_TIMEOUT_S) -> Iterator[_Conn]:
    """Spawn the proxy, upgrade, `initialize`/`initialized`; always kills the child."""
    try:
        env = shape_codex_child(stamped_env(KIND_CODEX), writable_root=None)
        proc = subprocess.Popen(
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            bufsize=0, creationflags=_NO_WINDOW, env=env,
        )
    except (OSError, SandboxSetupRefused) as exc:
        raise AppServerUnreachable(-1, f"cannot spawn proxy: {exc}") from exc
    try:
        def write(data: bytes) -> None:
            proc.stdin.write(data)
            proc.stdin.flush()

        conn = _Conn(proc.stdout, write)
        _initialize(conn, timeout, experimental=experimental)
        yield conn
    finally:
        proc.kill()
        try:
            proc.wait(timeout=min(5, timeout))
        except subprocess.TimeoutExpired:
            pass


def _initialize(conn: _Conn, timeout: float, *, host: str = "localhost", experimental: bool = False) -> None:
    conn.upgrade(host)
    # trap: sending frames before the daemon answers 101 drops the initialize request.
    deadline = time.monotonic() + timeout
    while not conn.upgraded.wait(min(0.05, max(0, deadline - time.monotonic()))):
        if time.monotonic() >= deadline or not conn.inbox.empty():
            raise AppServerUnreachable(-1, "no upgrade reply from the app-server")
    init = {"clientInfo": _CLIENT_INFO}
    if experimental:
        init["capabilities"] = {"experimentalApi": True}
    conn.request("initialize", init, deadline, unreachable=True)
    conn.send({"jsonrpc": "2.0", "method": "initialized"})


@contextmanager
def connect_loopback(port: int, *, timeout: float) -> Iterator[_Conn]:
    """Connect to a directory's existing loopback app-server without launching a proxy."""
    try:
        sock = socket.create_connection(("127.0.0.1", port), timeout=timeout)
    except OSError as exc:
        raise AppServerUnreachable(-1, f"cannot connect to the local app-server: {exc}") from exc
    with _connect_socket(sock, f"127.0.0.1:{port}", timeout) as conn:
        yield conn


@contextmanager
def connect_unix(path: str, *, timeout: float) -> Iterator[_Conn]:
    """Connect directly to the session's existing Unix app-server socket."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        try:
            sock.settimeout(timeout)
            sock.connect(path)
        except OSError as exc:
            raise AppServerUnreachable(-1, f"cannot connect to the local app-server: {exc}") from exc
        with _connect_socket(sock, "localhost", timeout) as conn:
            yield conn


@contextmanager
def _connect_socket(sock: socket.socket, host: str, timeout: float) -> Iterator[_Conn]:
    with sock, sock.makefile("rb") as reader:
        try:
            conn = _Conn(reader, sock.sendall)
            _initialize(conn, timeout, host=host)
            yield conn
        finally:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


def enqueue(argv: list[str], thread_id: str, text: str, message_id: str) -> str:
    """Persist a completion notice for a live TUI; never resume or start a competing writer.

    The returned submission id confirms queue acceptance, not consumption by the TUI.
    """
    with _connect(argv, experimental=True, timeout=_HANDSHAKE_TIMEOUT_S) as conn:
        # The 200ms budget starts once the upgrade and initialize are done: the proxy's own start-up is not charged to it.
        deadline = time.monotonic() + _ENQUEUE_REQUEST_S
        result = conn.request(
            "thread/queue/add",
            {"threadId": thread_id, "clientUserMessageId": message_id,
             "input": [{"type": "text", "text": text}]},
            deadline,
        ) or {}
        submission = result.get("queuedSubmission") or {}
        if not submission.get("id"):
            raise AppServerError(-1, "thread/queue/add returned no submission id")
        return submission["id"]


def thread_busy(argv: list[str], thread_id: str) -> bool:
    """True when `thread_id` has a turn in progress or a non-empty queue, read on one connection.

    Read-only: never thread/resume, turn/start or turn/steer. Any RPC error, timeout, EOF or
    unreachable daemon raises, so a caller can fall back rather than guess.
    """
    with _connect(argv, experimental=True, timeout=_HANDSHAKE_TIMEOUT_S) as conn:
        deadline = time.monotonic() + _ENQUEUE_REQUEST_S
        if _in_progress_turn(conn, thread_id, deadline):
            return True
        queued = conn.request("thread/queue/list", {"threadId": thread_id}, deadline) or {}
        return bool(queued.get("data"))


_NO_HISTORY_CODE = -32600
_NO_HISTORY_TEXT = ("no rollout", "not materialized")


def submission_state(argv: list[str], thread_id: str, message_id: str) -> bool:
    """True when `enqueue(..., message_id)` was accepted: still queued, or already a recorded user message.

    Read-only: never thread/resume, turn/start or turn/steer. Only a `thread/turns/list` -32600
    error saying "no rollout" or "not materialized" means the thread has no history (False);
    every other RPC error, timeout, EOF and unreachable daemon raises.
    """
    deadline = time.monotonic() + 0.2
    with _connect(argv, experimental=True, timeout=0.2) as conn:
        cursor: Optional[str] = None
        seen: set[str] = set()
        while True:
            params: dict = {"threadId": thread_id}
            if cursor:
                params["cursor"] = cursor
            result = conn.request("thread/queue/list", params, deadline) or {}
            for sub in result.get("data") or []:
                if isinstance(sub, dict) and sub.get("clientUserMessageId") == message_id:
                    return True
            cursor = result.get("nextCursor")
            if not cursor or cursor in seen:
                break
            seen.add(cursor)
        try:
            listed = conn.request(
                "thread/turns/list",
                {"threadId": thread_id, "limit": 20, "sortDirection": "desc", "itemsView": "full"},
                deadline,
            ) or {}
        except AppServerError as exc:
            text = exc.message.lower()
            if exc.code == _NO_HISTORY_CODE and any(t in text for t in _NO_HISTORY_TEXT):
                return False
            raise
        for turn in listed.get("data") or []:
            for item in (turn or {}).get("items") or []:
                if (isinstance(item, dict) and item.get("type") == "userMessage"
                        and item.get("clientId") == message_id):
                    return True
        return False


def loaded_threads(argv: list[str]) -> list[str]:
    """Ids of every thread loaded in the daemon (all pages), the live TUI's included."""
    ids: list[str] = []
    cursor: Optional[str] = None
    with _connect(argv) as conn:
        deadline = time.monotonic() + _HANDSHAKE_TIMEOUT_S
        while True:
            params = {"cursor": cursor} if cursor else {}
            result = conn.request("thread/loaded/list", params, deadline) or {}
            ids.extend(t for t in result.get("data", []) if isinstance(t, str))
            cursor = result.get("nextCursor")
            if not cursor:
                return ids


def _agent_texts(items: Any) -> list[str]:
    return [
        i["text"] for i in items or []
        if isinstance(i, dict) and i.get("type") == "agentMessage" and i.get("text")
    ]


def _failure(turn: dict) -> Optional[AppServerError]:
    if turn.get("status") in ("failed", "interrupted") or turn.get("error"):
        err = turn.get("error")
        text = err.get("message") if isinstance(err, dict) else err
        return AppServerError(-1, f"turn {turn.get('status')}: {text or 'no detail'}")
    return None


def _in_progress_turn(conn: _Conn, thread_id: str, deadline: Optional[float]) -> Optional[str]:
    """Id of the thread's running turn, or None; a thread with no rollout lists nothing."""
    try:
        listed = conn.request("thread/turns/list", {"threadId": thread_id}, deadline) or {}
    except AppServerError as exc:
        if exc.code == -1:
            raise
        return None
    for turn in listed.get("data", []):
        if turn.get("status") == "inProgress" and turn.get("id"):
            return turn["id"]
    return None


def deliver(
    argv: list[str], thread_id: str, text: str, *,
    on_approval: Optional[Callable[[dict], str]] = None,
) -> Iterator[str]:
    """`turn/start` `text` on a loaded thread; yield that turn's agent-message texts in order.

    A thread already mid-turn is steered, not restarted. `on_approval`, when given, answers each
    `*/requestApproval` server request with the codex decision it returns; without it such requests
    are ignored as before.
    Completion: `turn/completed` when this connection owns the thread's notifications, else the
    thread's `thread/status/changed` to idle followed by a `thread/turns/list` read-back.
    Transport loss ends the turn after buffered replies have been consumed.
    """
    with _connect(argv) as conn:
        items = [{"type": "text", "text": text}]
        turn_id = None
        busy = _in_progress_turn(conn, thread_id, None)
        if busy:
            try:
                steered = conn.request(
                    "turn/steer",
                    {"threadId": thread_id, "input": items, "expectedTurnId": busy},
                    None,
                )
                turn_id = (steered or {}).get("turnId") or busy
            except AppServerError as exc:
                if exc.code == -1:
                    raise
        if turn_id is None:
            started = conn.request("turn/start", {"threadId": thread_id, "input": items}, None)
            turn_id = ((started or {}).get("turn") or {}).get("id")
        saw_active = owner = False
        if busy and turn_id == busy:
            saw_active = True
        streamed: list[str] = []
        while True:
            msg = conn.next_message(None)
            method = msg.get("method")
            params = msg.get("params") or {}
            if not method or params.get("threadId") != thread_id:
                continue
            if "id" in msg:
                if on_approval is not None and method.endswith("/requestApproval"):
                    conn.send({"jsonrpc": "2.0", "id": msg["id"], "result": {"decision": on_approval(params)}})
                continue
            if method == "thread/status/changed":
                kind = (params.get("status") or {}).get("type")
                saw_active = saw_active or kind == "active"
                if kind == "idle" and saw_active and not owner:
                    break
            elif method in ("turn/started", "item/started", "item/completed") and params.get("turnId", turn_id) == turn_id:
                owner = True
                item = params.get("item") or {}
                if method == "item/completed":
                    streamed.extend(_agent_texts([item]))
            elif method == "turn/completed":
                turn = params.get("turn") or {}
                if turn_id and turn.get("id") != turn_id:
                    continue
                failure = _failure(turn)
                if failure:
                    raise failure
                yield from (_agent_texts(turn.get("items")) or streamed)
                return
        listed = conn.request("thread/turns/list", {"threadId": thread_id}, None) or {}
        for turn in listed.get("data", []):
            if turn.get("id") == turn_id:
                failure = _failure(turn)
                if failure:
                    raise failure
                yield from _agent_texts(turn.get("items"))
                return
        raise AppServerError(-1, f"turn {turn_id} missing from thread/turns/list")


def _codex_decision(approve: ApprovalCallback) -> Callable[[dict], str]:
    """Adapt a session-driver ApprovalCallback to codex decisions; a raising callback or unknown option declines."""
    def answer(params: dict) -> str:
        request = PermissionRequest(
            tool=str(params.get("command") or params.get("reason") or params.get("itemId") or ""),
            options=(ALLOW_ONCE, ALLOW_ALWAYS, REJECT_ONCE),
        )
        try:
            chosen = approve(request).option_id
        except Exception:  # noqa: BLE001 -- a broken callback must decline, never accept
            chosen = REJECT_ONCE
        return {ALLOW_ONCE: "accept", ALLOW_ALWAYS: "acceptForSession"}.get(chosen, "decline")
    return answer


class CodexAppServerDriver:
    """SessionDriver over the codex app-server: each call opens its own `_connect`; the thread lives in the daemon.

    `approve` defaults to rejecting every approval request. Threads start with approvalPolicy
    "on-request" so approvals reach the callback instead of being waived.
    """

    def __init__(
        self, argv: list[str], approve: Optional[ApprovalCallback] = None,
    ) -> None:
        self._argv = list(argv)
        self._on_approval = _codex_decision(approve or (lambda request: Decision(REJECT_ONCE)))
        self._cwds: dict[str, str] = {}
        self.start_updates: list[Update] = []

    def _thread_call(self, method: str, params: dict) -> dict:
        with _connect(self._argv) as conn:
            result = conn.request(method, params, time.monotonic() + _HANDSHAKE_TIMEOUT_S) or {}
        thread = result.get("thread") if isinstance(result.get("thread"), dict) else {}
        if not thread.get("id"):
            raise AppServerError(-1, f"{method} returned no thread id")
        return thread

    def start(self, cwd: str, prompt: Optional[str] = None) -> SessionHandle:
        """`thread/start` in `cwd`; an initial `prompt` is run to its end and its updates kept in `start_updates`."""
        thread = self._thread_call("thread/start", {"cwd": cwd, "approvalPolicy": "on-request"})
        handle = SessionHandle(session_id=str(thread["id"]), cwd=cwd)
        self._cwds[handle.session_id] = cwd
        self.start_updates = list(self.prompt(handle, prompt)) if prompt else []
        return handle

    def resume(self, session_id: str) -> SessionHandle:
        """`thread/resume` a thread that has a rollout; a loaded thread with no turn yet needs no resume."""
        thread = self._thread_call("thread/resume", {"threadId": session_id, "approvalPolicy": "on-request"})
        cwd = str(thread.get("cwd") or self._cwds.get(session_id) or os.getcwd())
        self._cwds[session_id] = cwd
        return SessionHandle(session_id=session_id, cwd=cwd)

    def prompt(self, handle: SessionHandle, text: str) -> Iterator[Update]:
        """`deliver` `text`; yield one message Update per agent reply, then Update('done') with stopReason end_turn."""
        for reply in deliver(self._argv, handle.session_id, text, on_approval=self._on_approval):
            yield Update(kind="message", text=reply)
        yield Update(kind="done", raw={"stopReason": "end_turn"})

    def cancel(self, handle: SessionHandle) -> None:
        """`turn/interrupt` the thread's running turn; a thread with none running is left alone."""
        with _connect(self._argv) as conn:
            deadline = time.monotonic() + _HANDSHAKE_TIMEOUT_S
            turn_id = _in_progress_turn(conn, handle.session_id, deadline)
            if turn_id:
                conn.request("turn/interrupt", {"threadId": handle.session_id, "turnId": turn_id}, deadline)

    def close(self, handle: SessionHandle) -> None:
        """Forget the session's cwd; the daemon owns the thread, so nothing is torn down."""
        self._cwds.pop(handle.session_id, None)
