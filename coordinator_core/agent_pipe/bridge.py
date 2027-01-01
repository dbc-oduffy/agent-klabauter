"""agent_pipe.bridge -- resident router delivering labelled, provenance-stamped messages between roster identities.

`enqueue` appends a BridgeMessage line to `<pipe root>/bridge.jsonl`; `serve` drains that file and calls
`route`, which resolves `to_identity` through the roster at dispatch time (so a line queued before a rebind
reaches the new binding), applies PM routing control from `routes.json` (default allow), prepends the
label line and hands the text to the target's leg: claude -> mailbox, codex -> app-server thread, agy ->
resumed conversation. The codex and agy legs hand off and never hold the drain loop for the remote turn.
No leg checks a messaging token; a stored token is data.

routes.json: {"paused": ["a>b", "*>b", "a>*"], "muted": ["name"]}. A paused pair is refused; a muted
identity neither sends nor receives. Refusals are appended to `<pipe root>/bridge.log.jsonl`.
Trap: a body starting "[reply" is refused (loop guard) so replies are never auto-forwarded back.
Trap: `_claim_inbox` shares `mailbox.drain`'s race (an appender that opened the path before the rename loses its line; `_append_lock` is win32-only), and roster/routes read-modify-write is unlocked.
"""
from __future__ import annotations

import json
import os
import subprocess
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from coordinator_core._settings_home import settings_home
from coordinator_core.agent_pipe import codex_app_server, codex_held_spool, mailbox, roster
from coordinator_core.agent_pipe.agy import AgyAdapter, SpoolRefused, claim_resume, take_spool
from coordinator_core.atomic_append import append_line
from coordinator_core.agent_pipe.contract import (
    KIND_AGY,
    KIND_CLAUDE,
    KIND_CODEX,
    KIND_GROK,
    BridgeMessage,
    CAUSE_HANDSHAKE_TIMEOUT,
    CAUSE_TURN_TIMEOUT,
    PipeMessage,
    classify_exit,
    _checked_id,
    _pipe_root,
    routes_path,
)

ORIGIN_BRIDGE = "bridge"
LOOP_GUARD_PREFIX = "[reply"
UNKNOWN_KIND = "unknown"
HELD_REASON = "held for the PostToolUse hook drain (thread busy)"
DIGEST_PREFIX = "bridge-digest-"

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_IDLE_POLL_S = 0.2
MAX_BYTES = 1_048_576  # bridge.log.jsonl size at which it rotates to bridge.log.jsonl.1


def inbox_path() -> Path:
    """Bridge inbox `<settings_home>/agent-pipe/bridge.jsonl`, one BridgeMessage JSON line per message."""
    return _pipe_root() / "bridge.jsonl"


def log_path() -> Path:
    """Refusal/failure log `<settings_home>/agent-pipe/bridge.log.jsonl`."""
    return _pipe_root() / "bridge.log.jsonl"


def label_line(from_identity: str, from_kind: str) -> str:
    """The provenance line prepended to every delivered body."""
    return f"[from {from_identity} ({from_kind}) via bridge]"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _append_line(path: Path, line: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = (line + "\n").encode("utf-8")
    with mailbox._append_lock(path):
        append_line(path, data, wait_secs=None, share_delete=False)


def _append_log_line(line: str) -> None:
    """Append `line` to bridge.log.jsonl; a log already at MAX_BYTES first moves to `bridge.log.jsonl.1`, replacing the prior one."""
    path = log_path()
    try:
        if path.stat().st_size >= MAX_BYTES:
            os.replace(path, path.with_name(path.name + ".1"))
    except OSError:
        pass
    _append_line(path, line)


#: The reason of an `unroutable` delivery to an identity that no roster row or live session backs.
NO_BINDING = "no binding"


def _log(event: str, msg: BridgeMessage, reason: str, cause: Optional[str] = None) -> None:
    row = {"ts": _now(), "event": event, "reason": reason, "id": msg.id,
           "from": msg.from_identity, "to": msg.to_identity}
    if cause:
        row["cause"] = cause
    _append_log_line(json.dumps(row, ensure_ascii=False, separators=(",", ":")))


def make_message(from_identity: str, to_identity: str, content: str) -> BridgeMessage:
    """BridgeMessage with a fresh id/ts; `from_kind` is the sender's current roster kind (or "unknown")."""
    _checked_id("from_identity", from_identity)
    _checked_id("to_identity", to_identity)
    sender = roster.resolve(from_identity)
    if from_identity == "workflow.fire":
        from coordinator_core.agent_pipe import mailbox_advisory

        try:
            mailbox_advisory.activate(_pipe_root())
        except (OSError, ValueError):
            pass
    return BridgeMessage(
        id=uuid.uuid4().hex, from_identity=from_identity,
        from_kind=sender["kind"] if sender else UNKNOWN_KIND,
        to_identity=to_identity, content=content, ts=_now(), origin=ORIGIN_BRIDGE,
    )


def enqueue(msg: BridgeMessage) -> Path:
    """Append msg to the bridge inbox so the sender never blocks on delivery; returns the inbox path."""
    _append_line(inbox_path(), msg.to_json_line())
    return inbox_path()


def _load_routes() -> dict:
    try:
        data = json.loads(routes_path().read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _store_routes(data: dict) -> None:
    path = routes_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def set_pause(from_identity: str, to_identity: str, paused: bool = True) -> dict:
    """PM control: pause (or resume) one route; either side may be "*". Returns the routes document."""
    pair = f"{_checked_id('from', from_identity)}>{_checked_id('to', to_identity)}"
    data = _load_routes()
    pairs = [p for p in data.get("paused", []) if p != pair]
    if paused:
        pairs.append(pair)
    data["paused"] = sorted(pairs)
    _store_routes(data)
    return data


def set_mute(identity: str, muted: bool = True) -> dict:
    """PM control: mute (or unmute) one identity for both sending and receiving."""
    _checked_id("identity", identity)
    data = _load_routes()
    names = [n for n in data.get("muted", []) if n != identity]
    if muted:
        names.append(identity)
    data["muted"] = sorted(names)
    _store_routes(data)
    return data


def refusal(msg: BridgeMessage) -> Optional[str]:
    """Why routes.json or the loop guard refuses msg, or None when it may be delivered."""
    if msg.content.lstrip().startswith(LOOP_GUARD_PREFIX):
        return "loop-guard"
    routes = _load_routes()
    muted = routes.get("muted", [])
    for name in (msg.from_identity, msg.to_identity):
        if name in muted:
            return f"muted:{name}"
    paused = set(routes.get("paused", []))
    for pair in (f"{msg.from_identity}>{msg.to_identity}", f"*>{msg.to_identity}", f"{msg.from_identity}>*", "*>*"):
        if pair in paused:
            return f"paused:{pair}"
    return None


@dataclass
class Delivery:
    """Outcome of one route(). status: delivered (claude mailbox written), handed-off (codex/agy running
    detached), queued (codex queue, or agy spool with reason "spooled": a held presence lock or running
    resume), refused (routing control), unroutable (no binding or leg failed to start).
    ``leg_error`` is set by a handed-off leg's thread when it ends in failure; a finished thread
    with no ``leg_error`` is the only evidence the leg ran."""

    status: str
    reason: Optional[str]
    msg: BridgeMessage
    handle: object = None
    leg_error: dict = field(default_factory=dict)

    def wait(self, timeout: Optional[float] = None) -> None:
        """Block until a handed-off codex/agy leg finishes; no-op for the other statuses."""
        if isinstance(self.handle, threading.Thread):
            self.handle.join(timeout)
        elif isinstance(self.handle, subprocess.Popen):
            try:
                self.handle.wait(timeout)
            except subprocess.TimeoutExpired:
                pass


@dataclass(frozen=True)
class _BridgeMailLine(PipeMessage):
    """PipeMessage whose mailbox line also carries the bridge provenance object."""

    provenance: Optional[dict] = None

    def to_json_line(self) -> str:
        d = asdict(self)
        if d["origin"] is None:
            del d["origin"]
        return json.dumps(d, ensure_ascii=False, separators=(",", ":"))


def _body(msg: BridgeMessage) -> str:
    return f"{msg.label}\n{msg.content}"


def _deliver_claude(binding: dict, msg: BridgeMessage) -> Delivery:
    provenance = {"from_identity": msg.from_identity, "from_kind": msg.from_kind, "origin": msg.origin, "ts": msg.ts}
    mailbox.append(_BridgeMailLine(
        id=msg.id, sender_agent=msg.from_identity, sender_conversation=msg.from_identity,
        to_session=binding["id"], content=_body(msg), ts=msg.ts, origin=msg.origin, provenance=provenance,
    ))
    return Delivery("delivered", None, msg)


def _hold_notice(thread_id: str, msg: BridgeMessage, text: str) -> None:
    """Spool `text` for the Codex PostToolUse drain as the thread's one digest row.

    An unclaimed digest for `thread_id` is taken over (renamed away, so a concurrent drain claim
    either wins it whole or never sees it) and rewritten with `text` appended; the hook then
    delivers one block instead of one queued turn per notice.
    """
    home = settings_home()
    received, texts, taken = time.time(), [], []
    spool_dir = codex_held_spool.spool_dir(home)
    if spool_dir.is_dir():
        for path in sorted(spool_dir.glob(f"{DIGEST_PREFIX}*{codex_held_spool.RECORD_SUFFIX}")):
            try:
                prior = codex_held_spool.HeldRecord.from_row(json.loads(path.read_text(encoding="utf-8")))
                if prior is None or prior.thread_id != thread_id:
                    continue
                merged = path.with_suffix(".merged")
                path.replace(merged)
            except (OSError, ValueError):
                continue
            taken.append((path, merged))
            received = min(received, prior.received or received)
            texts.append(prior.text)
    texts.append(text)
    try:
        codex_held_spool.append(home, codex_held_spool.HeldRecord(
            msg_id=f"{DIGEST_PREFIX}{msg.id}", sender="bridge", text="\n\n".join(texts), thread_id=thread_id,
            peer=msg.to_identity, received=received))
    except BaseException:
        for path, merged in taken:  # a failed rewrite must not lose the taken-over notices
            try:
                merged.replace(path)
            except OSError:
                pass
        raise
    for _path, merged in taken:
        merged.unlink(missing_ok=True)


def _deliver_codex(binding: dict, msg: BridgeMessage) -> Delivery:
    argv = binding.get("argv")
    if not argv:
        reason = "codex binding has no app-server argv"
        if binding.get("argv_error"):
            reason = f"{reason}: {binding['argv_error']}"
        return Delivery("unroutable", reason, msg)
    text = _body(msg)

    if msg.from_identity in ("workflow.fire", "ceremony.run"):
        try:
            busy = codex_app_server.thread_busy(argv, binding["id"])
        except Exception:  # noqa: BLE001 - a failed probe falls back to the queue, never drops
            busy = False
        if busy:
            try:
                _hold_notice(binding["id"], msg, text)
                return Delivery("queued", HELD_REASON, msg)
            except Exception:  # noqa: BLE001 - an unwritable spool falls back to the queue
                pass
        try:
            codex_app_server.enqueue(argv, binding["id"], text, msg.id)
        except Exception as exc:  # queue acceptance must survive a short-lived caller
            return Delivery("unroutable", f"codex queue: {exc}", msg)
        return Delivery("queued", None, msg)

    leg_error: dict = {}

    def run() -> None:
        try:
            for _ in codex_app_server.deliver(argv, binding["id"], text):
                pass
        except Exception as exc:  # noqa: BLE001 - a failed remote turn must not kill the router
            leg_error["error"] = str(exc)
            cause = classify_exit(str(exc))
            if cause == CAUSE_TURN_TIMEOUT and isinstance(exc, codex_app_server.AppServerUnreachable):
                cause = CAUSE_HANDSHAKE_TIMEOUT
            _log("leg-failed", msg, f"codex: {exc}", cause)

    thread = threading.Thread(target=run, daemon=True, name=f"bridge-codex-{msg.id[:8]}")
    thread.start()
    return Delivery("handed-off", None, msg, thread, leg_error)


def _deliver_agy(binding: dict, msg: BridgeMessage) -> Delivery:
    body = _body(msg)
    try:
        lease = claim_resume(binding["id"], body, msg.from_identity, wait_s=0)
    except SpoolRefused as exc:
        return Delivery("unroutable", f"agy spool: {exc}", msg)
    if lease is None:
        return Delivery("queued", "spooled", msg)
    def spawn(text: str) -> subprocess.Popen:
        return subprocess.Popen(
            AgyAdapter().resume_argv(binding["id"], text),
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, errors="replace", creationflags=_NO_WINDOW,
        )

    try:
        proc = spawn(body)
    except OSError as exc:
        lease.release()
        return Delivery("unroutable", f"cannot spawn agy: {exc}", msg)

    leg_error: dict = {}

    def watch() -> None:
        cause = None
        current = proc
        try:
            while True:
                for line in current.stdout:
                    cause = cause or (classify_exit(line) if line.lstrip().startswith("{") else None)
                current.wait()
                pending = take_spool(binding["id"])
                if not pending:
                    break
                current = spawn("\n\n".join(pending))
        except Exception as exc:  # noqa: BLE001 - a failed read must not kill the watcher silently
            leg_error["error"] = str(exc)
            _log("leg-failed", msg, f"agy: {exc}")
            return
        finally:
            lease.release()
        if cause:
            leg_error["error"] = str(cause)
            _log("leg-failed", msg, f"agy: {cause}", cause)

    thread = threading.Thread(target=watch, daemon=True, name=f"bridge-agy-{msg.id[:8]}")
    thread.start()
    return Delivery("handed-off", None, msg, thread, leg_error)


def _deliver_grok(binding: dict, msg: BridgeMessage) -> Delivery:
    """Resume the bound Grok ACP session; remote work never blocks the router.

    ACP's existing default permission callback rejects tool approvals. The
    notice conveys terminal state, never permission to perform arbitrary work.
    """
    from coordinator_core.agent_pipe.grok import GrokAcpDriver

    leg_error: dict = {}

    def run() -> None:
        try:
            with GrokAcpDriver(argv=binding.get("argv")) as driver:
                handle = driver.resume(binding["id"])
                for _ in driver.prompt(handle, _body(msg)):
                    pass
        except Exception as exc:  # a remote leg cannot kill the warm watchdog
            leg_error["error"] = str(exc)
            _log("leg-failed", msg, f"grok: {exc}", classify_exit(str(exc)))

    thread = threading.Thread(target=run, daemon=True, name=f"bridge-grok-{msg.id[:8]}")
    thread.start()
    return Delivery("handed-off", None, msg, thread, leg_error)


_LEGS = {KIND_CLAUDE: _deliver_claude, KIND_CODEX: _deliver_codex, KIND_AGY: _deliver_agy, KIND_GROK: _deliver_grok}


def _live_session_binding(name: str) -> Optional[dict]:
    """A claude mailbox binding for `name` when it is a live harness session id the roster never bound, else None.

    Never raises; a record whose process is gone or whose birth instant no longer matches is not live.
    """
    try:
        from coordinator_core.session import core, harness_registry

        record = harness_registry.lookup(name)
        if record is None or getattr(record, "provider", None) is not None:
            return None
        if not core.stable_pid_alive(record.pid, "", str(record.start_epoch)):
            return None
        return {"kind": KIND_CLAUDE, "id": name}
    except Exception:  # noqa: BLE001 - an unreadable registry leaves the message unroutable
        return None


def binding_of(name: str) -> Optional[dict]:
    """The binding a message to `name` would take now: its roster row, else its live harness session; None when neither."""
    return roster.resolve(name) or _live_session_binding(name)


def route(msg: BridgeMessage, *, workflow_only: bool = False) -> Delivery:
    """Resolve msg.to_identity now, apply routing control, label, and dispatch to the target's leg.

    Refusals and unroutable outcomes are logged, never raised.
    """
    why = refusal(msg)
    if why:
        _log("refused", msg, why)
        return Delivery("refused", why, msg)
    binding = binding_of(msg.to_identity)
    if binding is None or binding.get("kind") not in _LEGS:
        _log("unroutable", msg, NO_BINDING)
        return Delivery("unroutable", NO_BINDING, msg)
    if workflow_only and not roster.matches_workflow_recipient(binding):
        reason = "Workflow recipient changed before delivery"
        _log("unroutable", msg, reason)
        return Delivery("unroutable", reason, msg)
    labelled = replace(msg, label=label_line(msg.from_identity, msg.from_kind))
    result = _LEGS[binding["kind"]](binding, labelled)
    if result.status == "unroutable":
        _log("unroutable", labelled, result.reason or "")
    return result


def _claim_inbox() -> list[str]:
    """Take every line in the inbox (rename, read, delete); [] when empty."""
    path = inbox_path()
    claimed = path.with_name(f"{path.name}.claimed.{os.getpid()}.{os.urandom(4).hex()}")
    try:
        os.replace(path, claimed)
    except FileNotFoundError:
        return []
    try:
        return claimed.read_text(encoding="utf-8").splitlines()
    finally:
        claimed.unlink(missing_ok=True)


def drain_once() -> list[Delivery]:
    """Route every queued inbox line; a malformed line is logged and skipped."""
    out: list[Delivery] = []
    for line in _claim_inbox():
        if not line.strip():
            continue
        try:
            msg = BridgeMessage(**json.loads(line))
        except (ValueError, TypeError):
            _append_log_line(json.dumps({"ts": _now(), "event": "malformed", "line": line[:200]}))
            continue
        try:
            out.append(route(msg))
        except Exception as exc:  # noqa: BLE001 - one bad binding must not kill the resident loop or drop the claimed batch
            _log("route-failed", msg, f"{type(exc).__name__}: {exc}")
            out.append(Delivery("unroutable", f"{type(exc).__name__}: {exc}", msg))
    return out


def serve(stop: Optional[threading.Event] = None, poll_s: float = _IDLE_POLL_S, max_cycles: Optional[int] = None) -> None:
    """Resident loop: drain the inbox, idle on a short event wait when empty (no spawns), until `stop` is set.

    `max_cycles` bounds the loop for tests; None runs until stopped.
    """
    stop = stop or threading.Event()
    cycles = 0
    while not stop.is_set():
        if not drain_once():
            stop.wait(poll_s)
        cycles += 1
        if max_cycles is not None and cycles >= max_cycles:
            return
