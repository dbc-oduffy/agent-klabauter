#!/usr/bin/env python3
"""Codex PostToolUse: hand this session's held Unimatrix messages to the model mid-turn.

Claims the thread's rows from the held spool (coordinator_core.agent_pipe.codex_held_spool), prints one
PostToolUse additionalContext block, and journals `delivered-hook` per claimed id. Never raises.
"""
import importlib.util
import json
import os
import sys
import time
import types
from pathlib import Path

_BIN_DIR = Path(__file__).resolve().parent


def _spool_module() -> "types.ModuleType":
    """The codex_held_spool module, loaded by file from the repo layout beside this script, else from the registry's engine root.

    Loaded by path, not package import: another checkout's `coordinator_core` may already be importable and lack this module."""
    roots = [_BIN_DIR.parent.parent]
    try:
        from _unimatrix.hook_roots import hook_engine_root
        roots.append(hook_engine_root(__file__))
    except Exception:  # noqa: BLE001 -- an unresolved engine root leaves the next candidate
        pass
    for root in roots:
        path = root / "coordinator_core" / "agent_pipe" / "codex_held_spool.py"
        if path.is_file():
            spec = importlib.util.spec_from_file_location("codex_held_spool", path)
            module = importlib.util.module_from_spec(spec)
            sys.modules["codex_held_spool"] = module
            spec.loader.exec_module(module)
            return module
    raise ImportError("coordinator_core/agent_pipe/codex_held_spool.py not found beside this script or under registry key repos.agent_klabauter")


def _journal_delivered(home, peer_for, records) -> None:
    """Append one `delivered-hook` row per claimed record to codex-outcomes.jsonl (the `_journal_codex` row shape); never raises."""
    try:
        from _unimatrix import journal, message_status
        path = message_status.codex_outcomes_path(home)
        for r in records:
            journal.append(path, {"at": time.time(), "peer": r.peer or peer_for, "msg_id": r.msg_id, "event": "delivered-hook"})
    except Exception:  # noqa: BLE001 -- journaling never breaks a hook
        pass


def drain(payload, home=None, spool=None) -> tuple:
    """(additionalContext text, claimed msg ids) for the hook `payload`'s session; ("", []) when nothing is held.

    `home` is the settings home (resolved from COORDINATOR_SETTINGS_HOME or this script's install location when None).
    The pending paths are scanned once, before resolving a peer name."""
    if (payload or {}).get("agent_id") or (payload or {}).get("parent_session_id"):
        return "", []
    try:
        payload = payload or {}
        sid = str(payload.get("session_id") or "")
        if not sid or "/" in sid or "\\" in sid or ".." in sid:
            return "", []
        spool = spool or _spool_module()
        home = home or spool.resolve_settings_home(__file__)
        paths = spool.pending_paths(home)
        if not paths:
            return "", []
        name = None
        record_path = Path(home) / "host-sessions" / "codex" / f"{sid}.json"
        try:
            name = json.loads(record_path.read_text(encoding="utf-8")).get("name") or None
        except (OSError, ValueError, AttributeError):
            pass
        records = spool.claim(home, thread_id=sid, peer=name, paths=paths)
        if not records:
            return "", []
        _journal_delivered(home, name, records)
        return spool.render_context(records), [r.msg_id for r in records]
    except Exception as exc:  # noqa: BLE001 -- the drain never breaks a hook
        print(f"unimatrix-codex-held-drain: {type(exc).__name__}: {exc}", file=sys.stderr)
        return "", []


def main() -> None:
    try:
        text, _ids = drain(json.loads(sys.stdin.read() or "{}"))
    except Exception:  # noqa: BLE001
        text = ""
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": text}}) if text else "{}")


if __name__ == "__main__":
    main()
