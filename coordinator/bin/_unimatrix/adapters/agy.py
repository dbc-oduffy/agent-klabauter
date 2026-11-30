"""Agy (Antigravity) host adapter for Unimatrix."""
from __future__ import annotations

import asyncio
import importlib.util
import uuid
import json
import os
import re
import socket
import sys
import threading
import time
from pathlib import Path

from _unimatrix import proc as _proc
from _unimatrix import transport as _transport
from _unimatrix import agy_spool, paths

BRAIN_ENV = "AGY_BRAIN_DIR"
NO_REPLY = "[unimatrix-peer-agy] no final agy reply within timeout"
_TRANSCRIPT_TAIL = Path(".system_generated") / "logs" / "transcript_full.jsonl"
NO_LEG = ("[unimatrix-peer-agy] not delivered: this agy conversation has no leg endpoint. The SessionStart "
          "hook normally starts it; if this session predates the hook, ask the agy user to let it run any "
          "shell command (run_command), then resend.")
QUEUED = ("[unimatrix-peer-agy] queued: the agy leg is not live; the message is spooled and delivered at "
          "the agy session's next turn. No reply is awaited.")


def own_session(env=None) -> str | None:
    environ = os.environ if env is None else env
    return environ.get("ANTIGRAVITY_CONVERSATION_ID") or None


def brain_dir() -> Path:
    """Which transcript root applies: $AGY_BRAIN_DIR else ~/.gemini/antigravity-cli/brain."""
    return Path(os.environ.get(BRAIN_ENV) or Path.home() / ".gemini" / "antigravity-cli" / "brain")


def transcript_path(conversation_id) -> Path:
    """Where a conversation's transcript lives under the brain root."""
    return brain_dir() / conversation_id / _TRANSCRIPT_TAIL


def rows(path) -> list[dict]:
    """Parsed transcript rows, [] while the transcript does not exist yet."""
    try:
        with open(path, encoding="utf-8") as f:
            return [json.loads(line) for line in f if line.strip()]
    except FileNotFoundError:
        return []


def _pipe_roundtrip(leg_sock, text):
    with open(leg_sock, "r+b", buffering=0) as pipe:
        pipe.write((json.dumps({"text": text}) + "\n").encode())
        return json.loads(pipe.readline() or b'{"ok":false,"body":"leg closed"}')


def to_leg(leg_sock, text, timeout=40) -> dict:
    """Send one JSON line to the leg and return its one-line JSON answer."""
    if sys.platform == "win32" and str(leg_sock).startswith("\\\\"):
        box = {}

        def run() -> None:
            try:
                box["r"] = _pipe_roundtrip(leg_sock, text)
            except FileNotFoundError as e:
                box["gone"] = e
            except Exception as e:
                box["r"] = {"ok": False, "body": f"leg error: {e}"}

        t = threading.Thread(target=run, daemon=True)
        t.start()
        t.join(timeout)
        if "gone" in box:
            raise box["gone"]  # same contract as the unix branch: agy_turn answers NO_LEG
        return box.get("r", {"ok": False, "body": "leg timed out"})
    s = socket.socket(socket.AF_UNIX)
    s.settimeout(timeout)
    try:
        s.connect(str(leg_sock))
        s.sendall((json.dumps({"text": text}) + "\n").encode())
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
    finally:
        s.close()
    return json.loads(buf or b'{"ok":false,"body":"leg closed"}')


async def await_reply(path, baseline, timeout=600, interval=1.0):
    """First final model message (content, no tool calls) appended after `baseline` rows."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        for r in rows(path)[baseline:]:
            if (r.get("source") == "MODEL" and r.get("type") == "PLANNER_RESPONSE"
                    and r.get("content") and not r.get("tool_calls")):
                return r["content"]
        if loop.time() >= deadline:
            return NO_REPLY
        await asyncio.sleep(interval)


def _pending_record(state, target):
    try:
        record = json.loads((state / f"{target}.json").read_bytes())
    except (OSError, ValueError):
        return None
    if (isinstance(record, dict) and record.get("mode") == "pending" and record.get("spooled") is True
            and "pid" not in record and "agy_pid" in record and record.get("conversation") == target):
        return record
    return None


_BIN = Path(__file__).resolve().parents[2]
PROMOTE_WAIT_SECS = 2.0


def _owned_pending(state, target) -> dict | None:
    try:
        record = json.loads((state / f"{target}.json").read_bytes())
    except (OSError, ValueError):
        return None
    if (isinstance(record, dict) and record.get("mode") == "pending" and record.get("conversation", target) == target
            and type(record.get("agy_pid")) is int and record["agy_pid"] > 0):
        return record
    return None


def promote_pending(target, state=None) -> str | None:
    """None once the sidecar of `target`'s owning agy process has made its pending leg live, else the reason it did not."""
    state = state or paths.state_dir() / "agy-legs"
    record = _owned_pending(state, target)
    if record is None:
        return "not-pending"
    try:
        spec = importlib.util.spec_from_file_location("agy_adapter_sidecar", _BIN / "unimatrix-agy-sidecar.py")
        sidecar = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sidecar)
        why = sidecar.handoff_why(target, record.get("cwd"), record["agy_pid"], paths.settings_home(), _proc.pid_alive)
    except (OSError, ImportError, AttributeError):
        return "no-sidecar"
    if why is not None:
        return why
    try:
        live = json.loads((state / f"{target}.json").read_bytes())
    except (OSError, ValueError):
        return "bad-answer"
    return None if isinstance(live, dict) and live.get("mode", "live") == "live" else "bad-answer"


def _await_endpoint(endpoint, secs=PROMOTE_WAIT_SECS) -> bool:
    """True once `endpoint` exists, polling at most `secs`."""
    deadline = time.monotonic() + secs
    while not os.path.exists(endpoint):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)
    return True


def _queue_for_resume(target, text, source_name, owner=None):
    if not isinstance(target, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", target):
        return NO_LEG
    state = paths.state_dir() / "agy-legs"
    if owner is None and not ((state / f"{target}.log").is_file() or transcript_path(target).is_file()):
        return NO_LEG
    state.mkdir(parents=True, exist_ok=True)
    with agy_spool.delivery_lock(state / f"{target}.doorbell"):
        if owner is None:
            agy_spool.ensure_pending_record(state, target)
        else:
            with agy_spool._locked(state / f"{target}.start"):
                current = _pending_record(state, target)
                if (not current or _proc.agy_pending_owner_state(current) != "live"
                        or (current["agy_pid"], current["agy_proc_start"]) != owner):
                    return NO_LEG
                try:
                    msg_id = agy_spool.spool_append(state, target, text, source_name)
                except OSError as exc:
                    return f"[unimatrix-peer-agy] delivery failed: {exc}"
                directory = state / f"{target}.doorbell"
                tmp = directory / f"{msg_id}.tmp"
                try:
                    tmp.write_text(json.dumps({"id": msg_id, "text": text}), encoding="utf-8")
                    os.replace(tmp, directory / f"{msg_id}.msg")
                except OSError:
                    pass
                return {"queued": True, "spooled": True, "msg_id": msg_id, "from": source_name}
        wake = state / f"{target}.queue.wake"
        previous = wake.is_file()
        if not previous:
            wake.touch()
        try:
            msg_id = agy_spool.spool_append(state, target, text, source_name)
        except OSError as exc:
            if not previous:
                wake.unlink(missing_ok=True)
            return f"[unimatrix-peer-agy] delivery failed: {exc}"
    return {"queued": True, "spooled": True, "msg_id": msg_id, "from": source_name}


async def agy_turn(leg_sock, tpath, text, timeout=600, interval=1.0, sender=None, wait_reply=True,
                   conversation_id=None, source_name=None):
    """What did agy answer to `text`: baseline the transcript, deliver via the leg, return the reply.

    Peer-to-peer sends (`wait_reply=False`) return a receipt without waiting for a model turn.
    """
    baseline = len(rows(tpath)) if wait_reply else 0
    try:
        ack = await asyncio.to_thread(sender or to_leg, leg_sock, text)
    except (FileNotFoundError, ConnectionRefusedError):
        return await asyncio.to_thread(_queue_for_resume, conversation_id, text, source_name)
    if not ack.get("ok"):
        return f"[unimatrix-peer-agy] delivery failed: {ack}"
    if ack.get("queued"):
        if not wait_reply or not ack.get("rung"):
            receipt = {"queued": True}
            if ack.get("msg_id"):
                receipt["msg_id"] = ack["msg_id"]
            return receipt
    elif not wait_reply:
        return {"written": True, "msg_id": str(uuid.uuid4())}
    return await await_reply(tpath, baseline, timeout, interval)


class AgyAdapter:
    vendor = "agy"

    def own_session(self, env=None) -> str | None:
        return own_session(env)

    def discover_peers(self, **kwargs) -> list[dict]:
        return []

    async def deliver(self, peer: dict, text: str, leg_endpoint_fn=None, timeout=600, interval=1.0, from_=None) -> dict | str:
        target = peer["target"]
        if not isinstance(target, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", target):
            return NO_LEG
        state = paths.state_dir() / "agy-legs"
        promoted = (_owned_pending(state, target) is not None
                    and await asyncio.to_thread(promote_pending, target, state) is None)
        record = _pending_record(state, target)
        if record is not None:
            owner = (record.get("agy_pid"), record.get("agy_proc_start"))
            result = await asyncio.to_thread(_queue_for_resume, target, text, from_, owner)
            if result != NO_LEG:
                return result
            try:
                current = json.loads((paths.state_dir() / "agy-legs" / f"{target}.json").read_bytes())
            except (OSError, ValueError):
                return NO_LEG
            if (not isinstance(current, dict) or current.get("mode") != "live"
                    or (current.get("agy_pid"), current.get("agy_proc_start")) != owner):
                return NO_LEG
        ep = leg_endpoint_fn(target) if leg_endpoint_fn else peer.get("endpoint")
        if not ep:
            return await asyncio.to_thread(_queue_for_resume, target, text, from_)
        if promoted:
            await asyncio.to_thread(_await_endpoint, ep)
        return await agy_turn(ep, transcript_path(target), text, timeout=timeout, interval=interval,
                              conversation_id=target, source_name=from_, wait_reply=not peer.get("deliver_only"))

    def owned_endpoints(self, state_root=None) -> set[str]:
        if state_root is None:
            return set()
        return _transport.live_owned_endpoints(state_root, _proc.pid_alive)
