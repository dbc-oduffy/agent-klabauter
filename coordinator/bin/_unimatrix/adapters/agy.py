"""Agy (Antigravity) host adapter for Unimatrix."""
from __future__ import annotations

import asyncio
import importlib.util
import uuid
import json
import os
import re
import socket
import stat
import sys
import threading
import time
from pathlib import Path

from _unimatrix import proc as _proc
from _unimatrix import transport as _transport
from _unimatrix import agy_spool, paths, turn_liveness

BRAIN_ENV = "AGY_BRAIN_DIR"
NO_REPLY = "[unimatrix-peer-agy] the agy session ended before a final reply"
_TRANSCRIPT_TAIL = Path(".system_generated") / "logs" / "transcript_full.jsonl"
NO_LEG = ("[unimatrix-peer-agy] not handed off: this agy conversation has no leg endpoint. The SessionStart "
          "hook normally starts it; if this session predates the hook, ask the agy user to let it run any "
          "shell command (run_command), then resend.")
QUEUED = ("[unimatrix-peer-agy] queued: the agy leg is not live; the message is spooled, queued, not seen "
          "until the agy session's next turn hook drains it. No reply is awaited.")


def own_session(env=None) -> str | None:
    environ = os.environ if env is None else env
    return environ.get("ANTIGRAVITY_CONVERSATION_ID") or None


def brain_dir() -> Path:
    """Which transcript root applies: $AGY_BRAIN_DIR, else <$ANTIGRAVITY_APP_DATA_DIR or ~/.gemini/antigravity-cli>/brain."""
    if os.environ.get(BRAIN_ENV):
        return Path(os.environ[BRAIN_ENV])
    env = os.environ.get("ANTIGRAVITY_APP_DATA_DIR")
    return (Path(env) if env else Path.home() / ".gemini" / "antigravity-cli") / "brain"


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


def _bound_process_alive(pid, birth) -> bool:
    try:
        return _proc.proc_start(pid) == birth
    except (ProcessLookupError, FileNotFoundError):
        return False
    except OSError:
        try:
            if sys.platform != "win32":
                return _proc.pid_alive(pid)
            # The Windows pid_alive probe also returns False on access denial.
            from psutil import pid_exists
            return pid_exists(pid)
        except (ImportError, OSError):
            return True


def _turn_liveness_probe(conversation_id, endpoint):
    """Capture the host or route that receives this turn before the hand-off."""
    if not isinstance(conversation_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", conversation_id):
        return lambda: True
    record_path = paths.state_dir() / "agy-legs" / f"{conversation_id}.json"
    try:
        record = json.loads(record_path.read_bytes())
    except (OSError, ValueError):
        record = None
    if isinstance(record, dict) and record.get("conversation", conversation_id) == conversation_id:
        for pid_key, birth_key in (("agy_pid", "agy_proc_start"), ("pid", "procStart")):
            pid, birth = record.get(pid_key), record.get(birth_key)
            if type(pid) is int and pid > 0 and isinstance(birth, str) and birth:
                return lambda: _bound_process_alive(pid, birth)

    if _transport.is_pipe(endpoint):
        def pipe_alive():
            try:
                from _winapi import WaitNamedPipe
                WaitNamedPipe(str(endpoint), 1)
            except FileNotFoundError:
                return False
            except (ImportError, OSError):
                pass  # Busy or inaccessible pipes are indeterminate.
            return True

        return pipe_alive

    if endpoint:
        try:
            route = os.lstat(endpoint)
        except OSError:
            pass
        else:
            if stat.S_ISSOCK(route.st_mode):
                def route_alive():
                    try:
                        return os.path.samestat(route, os.lstat(endpoint))
                    except FileNotFoundError:
                        return False
                    except OSError:
                        return True

                return route_alive

    def host_alive():
        try:
            lib = str(Path(__file__).resolve().parents[2] / "lib")
            if lib not in sys.path:
                sys.path.insert(0, lib)
            from cc_invoke import ensure_engine_on_path

            ensure_engine_on_path(__file__)
            from coordinator_core.session.external_registry import host_gone
            return not host_gone(conversation_id)
        except Exception:
            return True

    return host_alive


def _conversation_of(tpath) -> str | None:
    parts = Path(tpath).parts
    tail = _TRANSCRIPT_TAIL.parts
    return parts[-len(tail) - 1] if len(parts) > len(tail) and parts[-len(tail):] == tail else None


async def await_reply(path, baseline, is_alive, interval=1.0):
    """First final model message (content, no tool calls) appended after `baseline` rows; NO_REPLY once `is_alive()` is False."""
    def ready():
        for r in rows(path)[baseline:]:
            if (r.get("source") == "MODEL" and r.get("type") == "PLANNER_RESPONSE"
                    and r.get("content") and not r.get("tool_calls")):
                return r["content"]
        return None

    return await turn_liveness.await_until_dead(ready, is_alive, interval) or NO_REPLY


def _pending_record(state, target):
    try:
        record = json.loads((state / f"{target}.json").read_bytes())
    except (OSError, ValueError):
        return None
    if (isinstance(record, dict) and record.get("mode") == "pending" and record.get("spooled") is True
            and "pid" not in record and "agy_pid" in record and record.get("conversation") == target):
        return record
    return None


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
        spec = importlib.util.spec_from_file_location("agy_adapter_sidecar", Path(__file__).resolve().parents[2] / "unimatrix-agy-sidecar.py")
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
                    return f"[unimatrix-peer-agy] not handed off: {exc}"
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
            return f"[unimatrix-peer-agy] not handed off: {exc}"
    return {"queued": True, "spooled": True, "msg_id": msg_id, "from": source_name}


async def agy_turn(leg_sock, tpath, text, interval=1.0, sender=None, wait_reply=True,
                   conversation_id=None, source_name=None, is_alive=None):
    """What did agy answer to `text`: baseline the transcript, hand it to the leg, return the reply.

    Peer-to-peer sends (`wait_reply=False`) return a receipt without waiting for a model turn.
    """
    baseline = len(rows(tpath)) if wait_reply else 0
    if wait_reply and is_alive is None:
        is_alive = _turn_liveness_probe(conversation_id or _conversation_of(tpath), leg_sock)
    try:
        ack = await asyncio.to_thread(sender or to_leg, leg_sock, text)
    except (FileNotFoundError, ConnectionRefusedError):
        return await asyncio.to_thread(_queue_for_resume, conversation_id, text, source_name)
    if not ack.get("ok"):
        return f"[unimatrix-peer-agy] not handed off: {ack}"
    if ack.get("queued"):
        if not wait_reply or not ack.get("rung"):
            receipt = {"queued": True}
            if ack.get("msg_id"):
                receipt["msg_id"] = ack["msg_id"]
            return receipt
    elif not wait_reply:
        return {"written": True, "msg_id": str(uuid.uuid4())}
    return await await_reply(tpath, baseline, is_alive, interval)


_CHILD_LOG_RETRY_LIMIT = 32
_CHILD_LOG_SCAN_LIMIT = 128
_child_log_scan_lock = threading.Lock()
_child_log_scan = None


def _log_owner(record):
    """Read a leg record that can establish log ownership."""
    try:
        owner = json.loads(record.read_bytes())
    except ValueError:
        return None
    if (not isinstance(owner, dict) or owner.get("mode") == "pending"
            or owner.get("conversation", record.stem) != record.stem):
        return None
    pids = [owner.get("pid")]
    if owner.get("agy_pid") is not None:
        pids.append(owner["agy_pid"])
    if record.suffix == ".child-log":
        previous = owner.get("previous_pids", [])
        if not isinstance(previous, list):
            return None
        pids.extend(previous)
    return pids if all(type(pid) is int and pid > 0 for pid in pids) else None


def _child_log_busy(state, conv, pids):
    if any(_proc.pid_alive(pid) for pid in pids) or _proc.agy_presence_held(conv):
        return True
    spool = agy_spool.spool_path(state, conv)
    try:
        if spool.lstat().st_size:
            return True
    except FileNotFoundError:
        pass
    if (state / f"{conv}.queue.wake").exists() or any(state.glob(f"{conv}.queue.claimed.*")):
        return True
    doorbell = state / f"{conv}.doorbell"
    try:
        for item in doorbell.iterdir():
            if item.name not in {"delivery.lock", "publish.lock"}:
                return True
            # Delivery leaves its lock files behind after draining.
            try:
                with item.open("r+b" if sys.platform == "win32" else "rb") as lock:
                    if not _transport.lock_file(lock):
                        return True
                    _transport.unlock_file(lock)
            except FileNotFoundError:
                continue
    except FileNotFoundError:
        pass
    return False


def _child_log_info(log, busy):
    try:
        return log.lstat()
    except FileNotFoundError:
        if not busy:
            return None
        # Give a writer that has not opened the log yet a pinned inode.
        log.touch(exist_ok=False)
        return log.lstat()


def _retire_child_route(record):
    custody = record.with_suffix(".child-log")
    pin = custody.with_suffix(".child-log-link")
    log = record.with_suffix(".log")
    with agy_spool._locked(record.with_suffix(".start")), agy_spool._locked(log):
        pids = _log_owner(record)
        busy = pids and _child_log_busy(record.parent, record.stem, pids)
        if os.path.lexists(custody):
            previous = _log_owner(custody)
            # Both generations can still write to the conversation's log path.
            if not pids or not previous:
                return False
            if busy or _child_log_busy(record.parent, record.stem, previous):
                info = _child_log_info(log, True)
                if stat.S_ISREG(info.st_mode):
                    if not set(pids).issubset(previous):
                        owner = json.loads(record.read_bytes())
                        owner["previous_pids"] = sorted(set(previous) - set(pids))
                        agy_spool._leg()._roster().write_json_atomic(custody, owner)
                    try:
                        pinned = os.path.samestat(info, pin.lstat())
                    except FileNotFoundError:
                        pinned = False
                    if not pinned:
                        next_pin = pin.with_suffix(".child-log-link-next")
                        next_pin.unlink(missing_ok=True)
                        os.link(log, next_pin)
                        os.replace(next_pin, pin)
                return False
            pin.unlink(missing_ok=True)
            custody.unlink()
        else:
            pin.unlink(missing_ok=True)
        if pids:
            info = _child_log_info(log, busy)
            if info is None:
                agy_spool._leg().mark_child_log_retired(log)
            elif info and stat.S_ISREG(info.st_mode):
                if busy:
                    # Pin the inode across passes, including unlink and inode reuse.
                    os.link(log, pin)
                    os.replace(record, custody)
                    return True
                agy_spool._leg().mark_child_log_retired(log)
                log.unlink()
        record.unlink()
        return True


def _retry_child_log(custody):
    conv = custody.stem
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", conv):
        return
    state = custody.parent
    pin = custody.with_suffix(".child-log-link")
    log = custody.with_suffix(".log")
    with agy_spool._locked(custody.with_suffix(".start")), agy_spool._locked(log):
        if os.path.lexists(custody.with_suffix(".json")):
            return
        pids = _log_owner(custody)
        if not pids or _child_log_busy(state, conv, pids):
            return
        try:
            info = log.lstat()
        except FileNotFoundError:
            agy_spool._leg().mark_child_log_retired(log)
        else:
            try:
                same_log = stat.S_ISREG(info.st_mode) and os.path.samestat(info, pin.lstat())
            except FileNotFoundError:
                same_log = False
            if same_log:
                agy_spool._leg().mark_child_log_retired(log)
                log.unlink()
        pin.unlink(missing_ok=True)
        custody.unlink()


def _child_log_retry_batch(state):
    """Advance the router's directory scan even when an individual retry fails."""
    global _child_log_scan
    batch = []
    with _child_log_scan_lock:
        if _child_log_scan is not None and _child_log_scan[0] != state:
            _child_log_scan[1].close()
            _child_log_scan = None
        try:
            if _child_log_scan is None:
                _child_log_scan = (state, os.scandir(state))
            for _ in range(_CHILD_LOG_SCAN_LIMIT):
                entry = next(_child_log_scan[1], None)
                if entry is None:
                    _child_log_scan[1].close()
                    _child_log_scan = None
                    break
                if entry.name.endswith(".child-log"):
                    batch.append(Path(entry.path))
                    if len(batch) == _CHILD_LOG_RETRY_LIMIT:
                        break
        except OSError:
            if _child_log_scan is not None:
                _child_log_scan[1].close()
                _child_log_scan = None
    return batch


def reap_child_legs(state=None, env=None) -> list[str]:
    """Remove the leg record of every conversation agy's store proves a subagent child; returns the conversation ids reaped.

    A conversation whose store is merely unreadable is not proven a child and keeps its record.
    Never raises."""
    from _unimatrix.session_role import evidence_for
    state = Path(state) if state else paths.state_dir() / "agy-legs"
    reaped = []
    try:
        records = sorted(state.glob("*.json"))
    except OSError:
        return reaped
    for custody in _child_log_retry_batch(state):
        try:
            _retry_child_log(custody)
        except OSError:
            continue
    for record in records:
        conv = record.stem
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", conv):
            continue
        try:
            child = bool(evidence_for("agy", {"conversationId": conv}, os.environ if env is None else env).get("parent_cascade_id"))
            if child and _retire_child_route(record):
                reaped.append(conv)
        except OSError:
            continue
    return reaped


class AgyAdapter:
    vendor = "agy"

    def own_session(self, env=None) -> str | None:
        return own_session(env)

    def discover_peers(self, **kwargs) -> list[dict]:
        return []

    async def deliver(self, peer: dict, text: str, leg_endpoint_fn=None, interval=1.0, from_=None) -> dict | str:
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
        return await agy_turn(ep, transcript_path(target), text, interval=interval,
                              conversation_id=target, source_name=from_, wait_reply=not peer.get("deliver_only"))

    def owned_endpoints(self, state_root=None) -> set[str]:
        if state_root is None:
            return set()
        return _transport.live_owned_endpoints(state_root, _proc.pid_alive)
