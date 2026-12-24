#!/usr/bin/env python3
"""Vibe (Mistral) pre_agent and post_tool hook: drain the session's unimatrix spool into the turn.

The receive leg of unimatrix-peer-vibe: delivery appends one JSON line to
<settings home>/unimatrix/vibe-legs/<session id>.queue.jsonl, and this hook drains the spool
and returns the pending messages as hook_specific_output.additional_context — text appended
for the model. invariant: wired on both events; pre_agent fires once per user turn, so a
message spooled mid-turn reaches the model only through the post_tool row. There is no socket and no daemon: Vibe kills background children of hooks, so
the spool file IS the leg.

The same hook also delivers the session's stashed PreToolUse advisories (`drain_advisories`).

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


def _log_error(exc) -> None:
    """Record exc through the adapter's log_hook_error (jsonl row + one stderr line); never raises."""
    try:
        _adapter_mod().log_hook_error(HOOK, exc)
    except BaseException:
        try:
            print(f"[unimatrix] {HOOK}: {type(exc).__name__}: {exc}", file=sys.stderr)
        except BaseException:
            pass


def render(messages) -> str:
    """One display block per message: `[unimatrix from <from>] <text>`, blank-line joined."""
    return "\n\n".join(f"[unimatrix from {m.get('from') or 'unknown'}] {m['text']}" for m in messages)


_SEEN_SINK = None  # a list while main() defers receipts until the payload is printed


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
    if payload.get("parent_session_id"):
        return None
    if payload.get("hook_event_name") == "pre_agent":
        from _unimatrix.session_role import peer_role

        if peer_role("vibe", payload) == "agent":
            return None
    blocks = []
    drained = []
    try:
        messages = _adapter_mod().drain(session)
        if messages:
            blocks.append(render(messages))
            drained = messages
    except Exception as exc:
        _log_error(exc)
    blocks += drain_advisories(session)
    if not blocks:
        return None
    out = json.dumps({"decision": "allow",
                      "hook_specific_output": {"additional_context": "\n\n".join(blocks)}})
    if _SEEN_SINK is None:
        _write_seen(drained, session)
    else:
        _SEEN_SINK.append((drained, session))
    return out


def _write_seen(messages, session) -> None:
    """One seen receipt per drained message id, written once the payload carrying its text is built; never raises."""
    try:
        _adapter_mod()
        from _unimatrix import observed_state
        for message in messages:
            if isinstance(message.get("id"), str) and message["id"]:
                observed_state.write_seen(message["id"], "vibe", session)
    except Exception as exc:
        _log_error(exc)


def drain_advisories(session) -> list:
    """The session's stashed PreToolUse advisories, oldest first, each removed as read; [] on any miss.

    The stash is written by `coordinator_core/host_hooks/mistral_adapter.py :: stash_advisory` under
    `<settings home>/unimatrix/vibe-advisories/<session id>/`; vibe drops `additional_context` on a pre_tool answer.
    """
    try:
        adapter = _adapter_mod()
        folder = adapter._paths.state_dir() / "vibe-advisories" / adapter._safe_session_id(session)
        out = []
        for path in sorted(folder.glob("*.txt")):
            try:
                text = path.read_text(encoding="utf-8").strip()
                path.unlink()
            except OSError:
                continue
            if text:
                out.append(text)
        return out
    except (OSError, ValueError, AttributeError):
        return []


def main() -> int:
    try:
        payload = sys.stdin.buffer.read()
        global _SEEN_SINK
        pending = _SEEN_SINK = []
        out = drain_for_payload(payload)
        if out:
            print(out, flush=True)
            for drained, session in pending:
                _write_seen(drained, session)
    except BaseException as exc:  # a hook must never break the user's turn
        _log_error(exc)
    return 0


if __name__ == "__main__":
    from _unimatrix.off_switch import is_off as _unimatrix_off
    if _unimatrix_off() and not any(_a in ("-h", "--help") for _a in __import__("sys").argv[1:]):
        raise SystemExit(0)
    if any(_a in ("-h", "--help") for _a in __import__("sys").argv[1:]):
        print("usage: unimatrix-vibe-hook-preagent-drain [-h]\nVibe (Mistral) pre_agent/post_tool hook body; reads hook JSON on stdin, emits JSON")
        raise SystemExit(0)
    sys.exit(main())
