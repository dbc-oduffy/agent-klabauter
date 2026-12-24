"""Push one text to a live local Claude session through its messaging socket, mailbox as fallback.

The frame carries no reply endpoint: `sender` is used as both address and name, so replies go nowhere.

The authentication step (`key_name`, peer-token parsing) is ported from `coordinator/bin/unimatrix-roster.py`
rather than imported, which would load the whole bin script. Unlike `recipient_token` there, only the one key
file the record names is read. The token is never logged or returned.
"""
from __future__ import annotations

import errno
import hashlib
import importlib
import json
import socket
import sys
from pathlib import Path
from types import ModuleType

from coordinator_core.agent_pipe import bridge
from coordinator_core.session import harness_registry
from coordinator_core.session.harness_registry import RegistryRecord

_BIN_DIR = Path(__file__).resolve().parents[2] / "coordinator" / "bin"
_ACCEPT_READ_SECONDS = 0.05
_DELIVERY_SECONDS = 2.0
_MAILBOXED = ("delivered", "handed-off", "queued")


def _unimatrix(name: str) -> ModuleType:
    if str(_BIN_DIR) not in sys.path:
        sys.path.insert(0, str(_BIN_DIR))
    return importlib.import_module(f"_unimatrix.{name}")


def _token(pid: int, endpoint: str) -> str | None:
    """The recipient's peer token; None when a Unix session has no key file."""
    directory = harness_registry.registry_dir()
    if directory is None:
        raise OSError("sessions folder unresolved")
    hashed = endpoint.lower() if sys.platform == "win32" else endpoint
    key = directory / f"{pid}.{hashlib.sha256(hashed.encode()).hexdigest()}.key"
    try:
        raw = key.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        if sys.platform == "win32":
            raise
        return None
    try:
        parsed = json.loads(raw)
    except ValueError:
        token = raw
    else:
        token = parsed.get("peerToken") if isinstance(parsed, dict) else None
    if not isinstance(token, str) or not token:
        raise ValueError("recipient key has no peerToken")
    return token


def _check_reply(reply: bytes) -> None:
    """Silence is acceptance; any line other than ``{"ok": true}`` raises."""
    line = reply.split(b"\n", 1)[0].strip()
    if not line:
        return
    try:
        if json.loads(line).get("ok") is True:
            return
    except (ValueError, AttributeError):
        pass
    raise RuntimeError("delivery refused")


def _send_socket(record: RegistryRecord, text: str, sender: str, timeout_s: float) -> None:
    endpoint = record.messaging_socket_path
    if not endpoint:
        raise OSError("session has no messaging socket")
    frame = _unimatrix("protocol").build_frame(sender, sender, text)
    data = (json.dumps(frame) + "\n").encode("utf-8")
    token = _token(record.pid, endpoint)
    if token:
        data = (json.dumps({"type": "auth", "token": token}) + "\n").encode("utf-8") + data
    transport = _unimatrix("transport")
    if transport.is_pipe(endpoint):
        _check_reply(transport.pipe_exchange(endpoint, data, timeout_s, _ACCEPT_READ_SECONDS))
        return
    s = socket.socket(socket.AF_UNIX)
    try:
        s.settimeout(timeout_s)
        s.connect(endpoint)
        s.sendall(data)
        try:
            s.shutdown(socket.SHUT_WR)
        except OSError as exc:
            if exc.errno != errno.ENOTCONN:
                raise
        s.settimeout(_ACCEPT_READ_SECONDS)
        try:
            reply = s.recv(4096)
        except TimeoutError:
            reply = b""
        _check_reply(reply)
    finally:
        s.close()


def push(session_id: str, record: RegistryRecord, text: str, sender: str) -> str:
    """Send `text` to one session; returns "socket", "mailbox" or "failed:<reason>". Never raises."""
    try:
        _send_socket(record, text, sender, _DELIVERY_SECONDS)
        return "socket"
    except Exception:  # noqa: BLE001 - any socket-side failure takes the mailbox
        pass
    try:
        delivery = bridge.route(bridge.make_message(sender, session_id, text))
        if delivery.status in _MAILBOXED:
            return "mailbox"
        return f"failed:{delivery.status}: {delivery.reason}"
    except Exception as exc:  # noqa: BLE001 - push never raises
        return f"failed:{type(exc).__name__}: {exc}"
