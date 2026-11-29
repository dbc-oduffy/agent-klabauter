#!/usr/bin/env python3
"""Vibe (Mistral) pre_agent hook: drain the session's unimatrix spool into the turn.

The receive leg of unimatrix-peer-vibe: delivery appends one JSON line to
<settings home>/unimatrix/vibe-legs/<session id>.queue.jsonl, and this hook, fired once
per turn by Vibe with a snake_case payload on stdin, drains the spool and returns the
pending messages as hook_specific_output.additional_context — text appended for the
model. There is no socket and no daemon: Vibe kills background children of hooks, so
the spool file IS the leg.

Fail open: any expected condition (missing spool, unreadable or non-object payload)
prints nothing and exits 0, so the user's turn is never blocked or broken.
"""
from __future__ import annotations

import importlib
import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
HOOK = "unimatrix-vibe-hook-preagent-drain"

_adapter = None


def _adapter_mod():
    """The vibe adapter, loaded via the vendored `_unimatrix` package beside this file."""
    global _adapter
    if _adapter is None:
        bin_dir = str(HERE)
        if "_unimatrix" not in sys.modules and bin_dir not in sys.path:
            sys.path.insert(0, bin_dir)
        _adapter = importlib.import_module("_unimatrix.adapters.vibe")
    return _adapter


def render(messages) -> str:
    """One display block per message: `[unimatrix from <from>] <text>`, blank-line joined."""
    return "\n\n".join(f"[unimatrix from {m.get('from') or 'unknown'}] {m['text']}" for m in messages)


def drain_for_payload(payload_bytes) -> "str | None":
    """(stdout string, or None when nothing applies) for one hook payload.

    None covers a missing/blank session id, an unparsable or non-object payload and an
    empty spool. Anything the adapter raises for an unexpected session id also fails
    open: the caller treats it as no drain.
    """
    try:
        payload = json.loads(payload_bytes)
    except (ValueError, TypeError, UnicodeDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    session = payload.get("session_id")
    if not isinstance(session, str) or not session.strip():
        return None
    try:
        messages = _adapter_mod().drain(session)
    except (OSError, ValueError):
        return None
    if not messages:
        return None
    return json.dumps({"decision": "allow",
                       "hook_specific_output": {"additional_context": render(messages)}})


def main() -> int:
    try:
        payload = sys.stdin.buffer.read()
        out = drain_for_payload(payload)
        if out:
            print(out)
    except BaseException:  # a hook must never break the user's turn
        pass
    return 0


if __name__ == "__main__":
    from _unimatrix.off_switch import is_off as _unimatrix_off
    if _unimatrix_off() and not any(_a in ("-h", "--help") for _a in __import__("sys").argv[1:]):
        raise SystemExit(0)
    if any(_a in ("-h", "--help") for _a in __import__("sys").argv[1:]):
        print("usage: unimatrix-vibe-hook-preagent-drain [-h]\nVibe (Mistral) pre_agent hook body; reads hook JSON on stdin, emits JSON")
        raise SystemExit(0)
    sys.exit(main())
