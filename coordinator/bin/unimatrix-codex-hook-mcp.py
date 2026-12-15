#!/usr/bin/env python3
"""Codex hook MCP server: one interpreter per Codex session answers its per-tool and per-turn hooks.

Codex runs a `command` hook through the session's PowerShell (`pwsh -NoProfile -Command`, ~0.5s CPU)
plus a python and a conhost on every firing. An `mcp_tool` hook is a call on this already-running
stdio server instead: PreToolUse goes to unimatrix-host-guard's in-process guard(), every other event
to coordinator-external-session's warm round trip. Each body loads once per server.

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
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
TOOL = "hook"
SERVER_NAME = "coordinator-hooks"
PROTOCOL_VERSION = "2025-06-18"
_THREAD_RE = re.compile(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.jsonl$", re.I)
_MODULES: dict = {}


def _load(name: str, filename: str) -> object:
    if name not in _MODULES:
        spec = importlib.util.spec_from_file_location(name, HERE / filename)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _MODULES[name] = module
    return _MODULES[name]


def thread_payload(event: dict, meta: dict | None) -> tuple[dict, str | None]:
    """(payload with agent_id restored for a subagent thread, the calling thread id)."""
    payload = dict(event)
    thread = (meta or {}).get("threadId")
    if not isinstance(thread, str) or not thread:
        match = _THREAD_RE.search(str(payload.get("transcript_path") or ""))
        thread = match.group(1) if match else payload.get("session_id")
    session = payload.get("session_id")
    if isinstance(thread, str) and thread and session and thread != session and not payload.get("agent_id"):
        payload["agent_id"] = thread
    return payload, thread if isinstance(thread, str) else None


def answer(event: dict, meta: dict | None, engine_root: str | None) -> dict:
    payload, thread = thread_payload(event, meta)
    if thread:
        # invariant: one request at a time (serve() is sequential), so the per-call env overlay cannot race.
        os.environ["CODEX_THREAD_ID"] = thread
    name = payload.get("hook_event_name")
    if name == "PreToolUse":
        guard = _load("_unimatrix_host_guard", "unimatrix-host-guard.py")
        pending: list = []
        with contextlib.redirect_stderr(io.StringIO()):
            out, _state = guard.guard("codex", json.dumps(payload), engine_root, pending=pending)
        if pending:
            with contextlib.suppress(Exception):
                shim, nag = pending[0]
                shim.mark_if_delivered(nag, out)
        return out
    bridge = _load("_coordinator_external_session", "coordinator-external-session.py")
    held = bridge.held_drain(payload) if name == "PostToolUse" else ""
    try:
        root = bridge._engine_root(["--engine-root", engine_root] if engine_root else [])
        output, _notices = bridge.handle(root, name, payload, dict(os.environ))
        return bridge.with_held(output, held)
    except Exception as exc:  # noqa: BLE001 -- a hook must never break the session
        return bridge.with_held({"systemMessage": f"{bridge.HOOK}: degraded: {bridge._degrade_text(exc)}"}, held)


def _tool_result(text: str) -> dict:
    return {"content": [{"type": "text", "text": text}], "isError": False}


def respond(message: dict, engine_root: str | None) -> dict | None:
    """The JSON-RPC response for one message; None for a notification."""
    method, msg_id, params = message.get("method"), message.get("id"), message.get("params") or {}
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
        event = (params.get("arguments") or {}).get("event")
        if params.get("name") != TOOL or not isinstance(event, dict):
            out: dict = {}
        else:
            try:
                out = answer(event, params.get("_meta"), engine_root)
            except Exception as exc:  # noqa: BLE001 -- a hook must never break the session
                out = {"systemMessage": f"{SERVER_NAME}: degraded: {type(exc).__name__}: {exc}"}
        result = _tool_result(json.dumps(out))
    else:
        return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32601, "message": f"unknown method {method}"}}
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def serve(stdin, stdout, engine_root: str | None) -> None:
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
        reply = respond(message, engine_root)
        if reply is not None:
            stdout.write(json.dumps(reply) + "\n")
            stdout.flush()


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    engine_root = args[args.index("--engine-root") + 1] if "--engine-root" in args[:-1] else None
    stdin = io.TextIOWrapper(sys.stdin.buffer, encoding="utf-8")
    stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", newline="\n")
    # trap: a body that prints to stdout would corrupt the JSON-RPC stream; bodies only ever see stderr.
    sys.stdout = sys.stderr
    serve(stdin, stdout, engine_root)
    return 0


if __name__ == "__main__":
    sys.exit(main())
