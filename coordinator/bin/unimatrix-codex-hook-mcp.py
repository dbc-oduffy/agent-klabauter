#!/usr/bin/env python3
"""Codex hook MCP server: one interpreter per Codex session answers its per-tool and per-turn hooks.

Codex runs a `command` hook through the session's PowerShell (`pwsh -NoProfile -Command`, ~0.5s CPU)
plus a python and a conhost on every firing. An `mcp_tool` hook is a call on this already-running
stdio server instead: PreToolUse calls unimatrix-host-guard in process, PostToolUse and
UserPromptSubmit drain held messages, and lifecycle consumers use coordinator-external-session's
warm round trip. Each body loads once, and again when its file changes; the engine modules they
import are dropped and imported again after an install changes any of them.

An mcp_tool input template cannot carry an optional field, so the subagent marker `agent_id` is
restored here from the call's `_meta.threadId` (else the transcript file's thread id): Codex gives a
subagent's hook the root session_id and its own thread id. Any miss answers the open {} answer.

CLI: unimatrix-codex-hook-mcp.py [--engine-root PATH]   (stdio MCP, newline-delimited JSON-RPC)
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import re
import signal
import sys
import threading
import time
from collections import OrderedDict
from pathlib import Path
from time import monotonic as _monotonic
from typing import Any

HERE = Path(__file__).resolve().parent
# Codex handler timeouts are 10s (PreToolUse) and 3s (other events) in unimatrix-install.py; answer below them.
PRETOOL_DEADLINE_SECS = 7.0
OTHER_DEADLINE_SECS = 2.5
CAUSE_LOG_NAME = "codex-hook-mcp-degrades.jsonl"
CAUSE_LOG_MAX_BYTES = 256_000
_UNREACHABLE_TYPES = frozenset({"FileNotFoundError", "ConnectionError", "ConnectionRefusedError",
                                "ConnectionResetError", "ConnectionAbortedError", "BrokenPipeError"})
_DRAIN_EVENTS = ("PostToolUse", "UserPromptSubmit")
_STUCK: list = []  # the one worker that outlived its deadline; serve() stays sequential while it runs
_UNSETTLED: list = []  # held-message claims whose answer serve() has yet to write; serve() settles or releases them


class _ClaimBox(list):
    """The held-message claims one hook body took; once close()d (the body overran its deadline) a later claim is released at once."""

    def __init__(self) -> None:
        super().__init__()
        self._lock = threading.Lock()
        self._closed = False

    def append(self, claim) -> None:
        with self._lock:
            if not self._closed:
                super().append(claim)
                return
        _call_claim(claim, "release")

    def close(self) -> None:
        """Release every claim taken so far and refuse to keep later ones."""
        with self._lock:
            self._closed = True
            taken = list(self)
            del self[:]
        for claim in taken:
            _call_claim(claim, "release")


def _call_claim(claim, method: str) -> None:
    with contextlib.suppress(Exception):
        getattr(claim, method)()


def _finish_unsettled(written: bool) -> None:
    """Settle the claims behind the answer serve() just wrote (`written`), or release them when no answer reached Codex."""
    taken = list(_UNSETTLED)
    del _UNSETTLED[:]
    for claim in taken:
        _call_claim(claim, "settle" if written else "release")


TOOL = "hook"
SERVER_NAME = "coordinator-hooks"
PROTOCOL_VERSION = "2025-06-18"
_THREAD_RE = re.compile(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.jsonl$", re.I)
_POST_TOOL_ENGINE_CONSUMERS = re.compile(r"close_agent|multi_agent_v1close_agent|mcp__project[-_]rag__.*")
_MODULES: dict = {}
_STAMPS: dict = {}
_ENGINE_STAMPS: dict = {}  # engine module name -> (file, its stamp when first seen loaded)
_DEGRADED_TTL_S = 60
_DEGRADED_MAX_THREADS = 256
_DEGRADED_UNTIL: OrderedDict[str | None, float] = OrderedDict()


def _degraded(thread: str | None, message: str) -> dict:
    now = _monotonic()
    while _DEGRADED_UNTIL and next(iter(_DEGRADED_UNTIL.values())) <= now:
        _DEGRADED_UNTIL.popitem(last=False)
    if thread in _DEGRADED_UNTIL:
        return {}
    if len(_DEGRADED_UNTIL) >= _DEGRADED_MAX_THREADS:
        _DEGRADED_UNTIL.popitem(last=False)
    _DEGRADED_UNTIL[thread] = now + _DEGRADED_TTL_S
    return {"systemMessage": message}


def _windowed(thread: str | None, out: dict) -> dict:
    """`out` with its degrade notice kept once per thread per window; a decision or held context always passes."""
    text = out.get("systemMessage")
    if not isinstance(text, str) or not text.startswith(f"{SERVER_NAME}: degraded"):
        return out
    return {**{k: v for k, v in out.items() if k != "systemMessage"}, **_degraded(thread, text)}


def _changed(name: str, filename: str) -> bool:
    """True once per change of the hook body on disk, so an install reaches a running server."""
    try:
        stat = (HERE / filename).stat()
    except OSError:
        return False
    seen, now = _STAMPS.get(name), (stat.st_mtime_ns, stat.st_size)
    _STAMPS[name] = now
    return seen is not None and seen != now


def _engine_modules() -> dict:
    """{module name: file} of every loaded engine module: `coordinator_core` and this folder's `lib`."""
    lib, found = str(HERE / "lib"), {}
    for name, module in list(sys.modules.items()):
        path = getattr(module, "__file__", None)
        if path and (name.partition(".")[0] == "coordinator_core" or os.path.dirname(path) == lib):
            found[name] = path
    return found


def _file_stamp(path: str) -> tuple | None:
    try:
        stat = os.stat(path)
    except OSError:
        return None
    return stat.st_mtime_ns, stat.st_size


def _stamp_engine_modules() -> None:
    """Record the file stamp of each engine module loaded since the last call; runs before the answer is written."""
    for name, path in _engine_modules().items():
        if name not in _ENGINE_STAMPS:
            _ENGINE_STAMPS[name] = (path, _file_stamp(path))


def _drop_changed_engine() -> bool:
    """Forget every loaded engine module when an install changed the file of any; True when it did.

    trap: without this a session opened before an install runs the new guard script on the old engine until it ends."""
    if _STUCK and _STUCK[0].is_alive():
        return False
    if not any(now is not None and now != seen
               for path, seen in _ENGINE_STAMPS.values() for now in (_file_stamp(path),)):
        return False
    for name in _engine_modules():
        sys.modules.pop(name, None)
    _ENGINE_STAMPS.clear()
    return True


def _load(name: str, filename: str) -> Any:
    changed = _changed(name, filename)
    if name not in _MODULES or changed:
        spec = importlib.util.spec_from_file_location(name, HERE / filename)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        try:
            # Read source directly so a same-size replacement within a second cannot reuse stale bytecode.
            path = HERE / filename
            exec(compile(path.read_bytes(), str(path), "exec"), module.__dict__)
        except Exception:  # noqa: BLE001 -- a half-written install keeps the loaded body
            if name not in _MODULES:
                raise
            _STAMPS[name] = (0, 0)
            return _MODULES[name]
        _MODULES[name] = module
    return _MODULES[name]


def thread_payload(event: dict, meta: dict | None) -> tuple[dict, str | None]:
    """(payload with agent_id restored for a subagent thread, the calling thread id)."""
    payload = dict(event)
    thread = meta.get("threadId") if isinstance(meta, dict) else None
    if not isinstance(thread, str) or not thread:
        match = _THREAD_RE.search(str(payload.get("transcript_path") or ""))
        thread = match.group(1) if match else payload.get("session_id")
    session = payload.get("session_id")
    if isinstance(thread, str) and thread and session and thread != session and not payload.get("agent_id"):
        payload["agent_id"] = thread
    return payload, thread if isinstance(thread, str) and thread else None


def advisory(cause: str, detail: str) -> dict:
    """The allow-with-advisory hook body: no decision field, one systemMessage naming the cause."""
    return {"systemMessage": f"{SERVER_NAME}: degraded ({cause}): {detail}; allowed without a guard verdict"}


def classify_exception(exc: BaseException) -> str:
    """timeout | engine-unreachable | exception for a failure raised by a hook body or the warm-engine bridge."""
    if isinstance(exc, TimeoutError):
        return "timeout"
    if isinstance(exc, (FileNotFoundError, ConnectionError)):
        return "engine-unreachable"
    text = str(exc)
    if type(exc).__name__ == "Classified":
        if text.startswith("late-response"):
            return "timeout"
        if text.startswith("service-absent"):
            return "engine-unreachable"
    return "exception"


def _classify_guard_degrade(cause: str, detail: dict | None) -> str:
    if cause == "timeout":
        return "timeout"
    if cause == "no_engine_root":
        return "engine-unreachable"
    if cause == "run_error" and (detail or {}).get("exc_type") in _UNREACHABLE_TYPES:
        return "engine-unreachable"
    return "exception"


def _guard_text(cause: str, detail: dict | None) -> str:
    """The cause-log text for a guard degrade. A timeout with a step record leads with the running step and the
    three slowest finished ones, so the log's length cut cannot drop the name."""
    if cause == "timeout" and detail and "running" in detail:
        named = (s for s in detail.get("steps") or () if s[0] != "other")  # "other" is a sum, not a step
        slowest = sorted(named, key=lambda s: s[1], reverse=True)[:3]
        return "guard timeout running=%s running_ms=%s slowest=%s" % (
            detail["running"], detail.get("running_ms"), ",".join("%s:%s" % (n, ms) for n, ms in slowest))
    return f"guard {cause}" + (f" {detail}" if detail else "")


def cause_log_path() -> Path:
    """<settings home>/host-hooks/codex-hook-mcp-degrades.jsonl; COORDINATOR_SETTINGS_HOME overrides the home."""
    env = os.environ.get("COORDINATOR_SETTINGS_HOME")
    home = Path(env) if env else Path.home() / ".agent-coordinator-settings"
    return home / "host-hooks" / CAUSE_LOG_NAME


def record_cause(cause: str, detail: str, event: str | None, elapsed_secs: float) -> None:
    """Append one JSON row to the cause log; at CAUSE_LOG_MAX_BYTES the file rotates to a single `.1` generation. Never raises."""
    try:
        path = cause_log_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            if path.stat().st_size >= CAUSE_LOG_MAX_BYTES:
                path.replace(path.with_suffix(".jsonl.1"))
        row = {"ts": round(time.time(), 3), "cause": cause, "event": event, "elapsed_secs": round(elapsed_secs, 3),
               "detail": detail[:300]}
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        try:
            os.write(fd, (json.dumps(row) + "\n").encode("utf-8"))
        finally:
            os.close(fd)
    except Exception:  # noqa: BLE001 -- the log never breaks the hook
        pass


def _capture_guard_degrades(guard) -> list:
    """The guard's causes for this call: wraps guard._record_degrade once so a degrade names its cause here."""
    captured = getattr(guard, "_codex_mcp_captured", None)
    if captured is None:
        captured = []
        original = guard._record_degrade

        def capture(host, cause, *args, **kwargs) -> object:
            captured.append((cause, kwargs.get("detail")))
            return original(host, cause, *args, **kwargs)

        guard._record_degrade = capture
        guard._codex_mcp_captured = captured
    return captured


def answer(event: dict, meta: dict | None, engine_root: str | None, notes: list | None = None, claims: list | None = None) -> dict:
    """The hook body for one call; a fallback to allow appends (cause, detail) to `notes` so the caller can log it.

    A held-message claim is appended to `claims` for the caller to settle once its answer is written; with `claims` None the held rows settle before this returns."""
    payload, thread = thread_payload(event, meta)
    if thread:
        # invariant: one request at a time (serve() is sequential), so the per-call env overlay cannot race.
        os.environ["CODEX_THREAD_ID"] = thread
    else:
        os.environ.pop("CODEX_THREAD_ID", None)
    name = payload.get("hook_event_name")
    if name == "PreToolUse":
        guard = _load("_unimatrix_host_guard", "unimatrix-host-guard.py")
        captured = _capture_guard_degrades(guard)
        del captured[:]
        pending: list = []
        with contextlib.redirect_stderr(io.StringIO()):
            out, state = guard.guard("codex", json.dumps(payload), engine_root, pending=pending)
        if state == "degraded":
            cause, gdetail = captured[-1] if captured else ("unknown", None)
            kind, text = _classify_guard_degrade(cause, gdetail), _guard_text(cause, gdetail)
            if notes is not None:
                notes.append((kind, text))
            return advisory(kind, text)
        if pending:
            with contextlib.suppress(Exception):
                shim, nag = pending[0]
                shim.mark_if_delivered(nag, out)
        return out
    bridge = _load("_coordinator_external_session", "coordinator-external-session.py")
    held = ""
    if name in _DRAIN_EVENTS and not payload.get("agent_id"):
        held = bridge.held_drain(payload, claims)
    # trap: a half-installed older bridge takes no event argument, so one is passed only with held text to place.
    event_args = (name,) if name == "UserPromptSubmit" and held else ()
    if name == "PostToolUse":

        def refresh_missed(exc: BaseException, elapsed: float) -> None:
            record_cause(classify_exception(exc), f"title refresh: {bridge._degrade_text(exc)}", "PostToolUse", elapsed)

        with contextlib.suppress(Exception):  # a half-installed older bridge has no refresh; the answer stands
            bridge.request_title_refresh(payload, ["--engine-root", engine_root] if engine_root else [], refresh_missed)
        # Legacy payloads omitted tool_name; preserve their lifecycle path.
        tool = payload.get("tool_name")
        if tool is not None and not _POST_TOOL_ENGINE_CONSUMERS.fullmatch(str(tool)):
            return bridge.with_held({}, held)
    try:
        root = bridge._engine_root(["--engine-root", engine_root] if engine_root else [])
        output, _notices = bridge.handle(root, name, payload, dict(os.environ))
        return bridge.with_held(output, held, *event_args)
    except Exception as exc:  # noqa: BLE001 -- a hook must never break the session
        cause, text = classify_exception(exc), bridge._degrade_text(exc)
        if notes is not None:
            notes.append((cause, text))
        return bridge.with_held(advisory(cause, text), held, *event_args)


def _fallback(cause: str, detail: str, event: dict, meta: dict | None) -> dict:
    """The advisory for a hook body that gave no answer; on UserPromptSubmit it also claims and carries the held text."""
    out = advisory(cause, detail)
    if event.get("hook_event_name") != "UserPromptSubmit":
        return out
    claims: list = []
    try:
        payload, thread = thread_payload(event, meta)
        if thread:
            os.environ["CODEX_THREAD_ID"] = thread
        else:
            os.environ.pop("CODEX_THREAD_ID", None)
        bridge = _load("_coordinator_external_session", "coordinator-external-session.py")
        out = bridge.with_held(out, bridge.held_drain(payload, claims), "UserPromptSubmit")
    except Exception as exc:  # noqa: BLE001 -- the advisory still answers; an unclaimed row stays pending
        for claim in claims:
            _call_claim(claim, "release")
        record_cause("exception", f"fallback drain: {type(exc).__name__}: {exc}", "UserPromptSubmit", 0.0)
        return out
    _UNSETTLED.extend(claims)
    return out


def answer_bounded(event: dict, meta: dict | None, engine_root: str | None) -> dict:
    """answer() inside the in-server deadline; every fallback is an allow-with-advisory body plus one cause-log row."""
    name = event.get("hook_event_name")
    deadline = PRETOOL_DEADLINE_SECS if name == "PreToolUse" else OTHER_DEADLINE_SECS
    box: dict = {}
    notes: list = []
    claims = _ClaimBox()

    def work() -> None:
        try:
            box["out"] = answer(event, meta, engine_root, notes, claims)
        except BaseException as exc:  # noqa: BLE001 -- SystemExit from a hook body must not kill the server
            box["exc"] = exc

    started = time.perf_counter()
    if _STUCK and _STUCK[0].is_alive():
        detail = "a previous hook body is still running past its deadline"
        record_cause("timeout", detail, name if isinstance(name, str) else None, 0.0)
        return _fallback("timeout", detail, event, meta)
    worker = threading.Thread(target=work, daemon=True)
    worker.start()
    worker.join(deadline)
    elapsed = time.perf_counter() - started
    event_name = name if isinstance(name, str) else None
    if worker.is_alive():
        claims.close()
        detail = f"no answer within {deadline}s"
        _STUCK[:] = [worker]
        record_cause("timeout", detail, event_name, elapsed)
        return _fallback("timeout", detail, event, meta)
    exc = box.get("exc")
    if exc is None and notes:
        record_cause(notes[-1][0], notes[-1][1], event_name, elapsed)
    if exc is not None:
        claims.close()
        cause, detail = classify_exception(exc), f"{type(exc).__name__}: {exc}"
        record_cause(cause, detail, event_name, elapsed)
        return _fallback(cause, detail, event, meta)
    out = box.get("out")
    if not isinstance(out, dict):
        claims.close()
        record_cause("exception", f"body returned {type(out).__name__}", event_name, elapsed)
        return _fallback("exception", "body returned no object", event, meta)
    _UNSETTLED.extend(claims)
    return out


def _tool_result(text: str) -> dict:
    return {"content": [{"type": "text", "text": text}], "isError": False}


def respond(message: dict, engine_root: str | None) -> dict | None:
    """The JSON-RPC response for one message; None for a notification."""
    method, msg_id, params = message.get("method"), message.get("id"), message.get("params")
    params = params if isinstance(params, dict) else {}
    if msg_id is None:
        return None
    if method == "initialize":
        version = params.get("protocolVersion") if isinstance(params.get("protocolVersion"), str) else PROTOCOL_VERSION
        result = {"protocolVersion": version, "capabilities": {"tools": {}},
                  "serverInfo": {"name": SERVER_NAME, "version": "1"}}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": [{"name": TOOL, "description": "Codex hook endpoint; Codex calls it from hooks.json.",
                             "inputSchema": {"type": "object", "properties": {"event": {"type": "object"}},
                                             "required": ["event"]}}]}
    elif method == "tools/call":
        arguments = params.get("arguments")
        event = arguments.get("event") if isinstance(arguments, dict) else None
        if params.get("name") != TOOL or not isinstance(event, dict):
            out: dict = {}
        else:
            try:
                out = answer_bounded(event, params.get("_meta"), engine_root)
            except Exception as exc:  # noqa: BLE001 -- a hook must never break the session
                record_cause("exception", f"{type(exc).__name__}: {exc}", None, 0.0)
                out = advisory("exception", f"{type(exc).__name__}: {exc}")
            out = _windowed(thread_payload(event, params.get("_meta"))[1], out)
        result = _tool_result(json.dumps(out))
    else:
        return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32601, "message": f"unknown method {method}"}}
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _start_prefetch(engine_root: str | None) -> threading.Thread | None:
    """Import the guard's post-wait modules on a daemon thread, so the first slow-engine call does not pay for them.

    Never raises and never writes to stdout; the real call resolves the engine again and owns any failure."""
    try:
        # trap: the guard loads on the serving thread; two threads in _load can build two guard modules.
        guard = _load("_unimatrix_host_guard", "unimatrix-host-guard.py")

        def work() -> None:
            try:
                root = engine_root
                if not root or not Path(root).is_dir():
                    root, _error = guard._resolve_engine_root(root)
                guard._load_shim(root).import_post_wait_modules()
            except BaseException:  # noqa: BLE001 -- a prefetch never ends or disturbs the server
                pass

        thread = threading.Thread(target=work, daemon=True)
        thread.start()
        return thread
    except Exception:  # noqa: BLE001
        return None


def serve(stdin, stdout, engine_root: str | None) -> None:
    prefetched = False
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            continue
        if not isinstance(message, dict):
            continue
        try:
            reply = respond(message, engine_root)
        except Exception as exc:  # noqa: BLE001 -- invariant: one bad message never ends the server; Codex does not restart it
            record_cause("exception", f"respond: {type(exc).__name__}: {exc}", None, 0.0)
            msg_id = message.get("id")
            reply = None if msg_id is None else {"jsonrpc": "2.0", "id": msg_id,
                                                 "error": {"code": -32603, "message": type(exc).__name__}}
            _finish_unsettled(False)
        if reply is None:
            _finish_unsettled(False)
            continue
        _stamp_engine_modules()
        try:
            stdout.write(json.dumps(reply) + "\n")
            stdout.flush()
        except BaseException:
            _finish_unsettled(False)
            raise
        _finish_unsettled("result" in reply)
        if _drop_changed_engine() or (not prefetched and message.get("method") == "initialize"):
            prefetched = True
            _start_prefetch(engine_root)


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    engine_root = args[args.index("--engine-root") + 1] if "--engine-root" in args[:-1] else None
    # trap: a Codex-less console Ctrl+C/Ctrl+Break would raise KeyboardInterrupt here and end a server Codex never restarts.
    for name in ("SIGINT", "SIGBREAK"):
        with contextlib.suppress(Exception):
            signal.signal(getattr(signal, name), signal.SIG_IGN)
    # trap: strict decoding made one invalid byte on stdin end the server for the rest of the Codex thread.
    stdin = io.TextIOWrapper(sys.stdin.buffer, encoding="utf-8", errors="replace")
    stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", newline="\n")
    # trap: a body that prints to stdout would corrupt the JSON-RPC stream; bodies only ever see stderr.
    sys.stdout = sys.stderr
    try:
        serve(stdin, stdout, engine_root)
    except BaseException as exc:  # noqa: BLE001 -- name the exit: a dead server is a silent "tool call failed" on every later hook
        record_cause("server-exit", f"{type(exc).__name__}: {exc}", None, 0.0)
        return 0 if isinstance(exc, BrokenPipeError) else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
