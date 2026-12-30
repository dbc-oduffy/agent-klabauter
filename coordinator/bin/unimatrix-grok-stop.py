#!/usr/bin/env python3
"""Stop and PostToolUse hook: pending agent mail reaches this session.

At Stop the mail is a block reason; after a tool call it is `additionalContext` the model reads in the
same turn. Either offer is recorded, and mail is marked shown only when updates.jsonl proves a later
round ran. A Stop with no prompt id is the session-end or idle ping. That one exits without reading the
spool, so shutting down does not eat a message and does not keep the process alive. A subagent's hook
is not this session's.
"""
from __future__ import annotations

import json
import os
import sys
import time
import types
from pathlib import Path


def _python() -> str:
    """A console python for a child process (lib/python_interp), never a forwarder exe."""
    import os

    lib_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "lib")
    if lib_dir not in sys.path:
        sys.path.append(lib_dir)
    from python_interp import resolve_console_python

    return resolve_console_python() or sys.executable


def _boot() -> "types.ModuleType":
    """`_unimatrix.adapters.grok` with this script's directory on sys.path."""
    bin_dir = os.path.dirname(os.path.abspath(__file__))
    if bin_dir not in sys.path:
        sys.path.insert(0, bin_dir)
    from _unimatrix.adapters import grok

    return grok


def _event(payload) -> str:
    """Hook event name lowercased with separators removed, so `post_tool_use` and `PostToolUse` agree."""
    raw = payload.get("hook_event_name") or payload.get("hookEventName") or ""
    return str(raw).replace("_", "").replace("-", "").lower()


def _session_id(payload) -> "str | None":
    sid = os.environ.get("GROK_SESSION_ID") or payload.get("session_id") or payload.get("sessionId")
    return sid if isinstance(sid, str) and sid else None


def _anything_pending(home, session_id) -> bool:
    """True when a `pending/` directory of the session or of another session of its process holds a file.

    Stdlib only: the hook runs after every tool call and must exit before importing the adapter when the
    inbox is empty."""
    ids = [session_id]
    try:
        rows = json.loads((Path(home) / "active_sessions.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        rows = []
    rows = [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []
    pid = next((r.get("pid") for r in rows if r.get("session_id") == session_id and type(r.get("pid")) is int), None)
    if pid is not None:
        ids += [r["session_id"] for r in rows if r.get("pid") == pid and isinstance(r.get("session_id"), str)
                and r["session_id"] != session_id]
    for sid in ids:
        if any(c in sid for c in ("/", "\\", "\x00")) or sid in (".", ".."):
            continue
        try:
            if any(True for _ in (Path(home) / "unimatrix-inbox" / sid / "pending").glob("*.json")):
                return True
        except OSError:
            continue
    return False


_HEADLESS_FLAGS = ("-p", "--single", "--prompt-file", "--prompt-json")


def _headless(argv) -> bool:
    """True when a Grok command line is a one-shot run (`-p`, `--single`, `--prompt-file`, `--prompt-json`)."""
    for arg in argv[1:]:
        if arg == "--":
            break
        name = arg.partition("=")[0]
        if name in _HEADLESS_FLAGS or (arg.startswith("-p") and not arg.startswith("--")):
            return True
    return False


def _grok_image(argv) -> bool:
    """True when the command line runs the Grok CLI: its image, or the script a launcher runs, is `grok`."""
    for arg in argv[:2]:
        stem = os.path.basename(arg.replace("\\", "/")).lower()
        if stem in ("grok", "grok.exe", "grok.cmd"):
            return True
    return False


def watch_command(session_id: str) -> str:
    """Shell command line that runs the mail watcher for `session_id`."""
    script = Path(__file__).resolve().with_name("unimatrix-grok-listen.py")
    parts = [_python(), str(script), "--watch", "--session-id", session_id]
    if os.name == "nt":
        import subprocess

        return subprocess.list2cmdline(parts)
    import shlex

    return shlex.join(parts)


def _arming_text(grok, home, session_id) -> "str | None":
    """Instruction to start the mail watcher, at most once per Grok process; None when not due.

    Not due: the process is headless or its arguments cannot be read, a watcher is live, or this
    process (pid and start stamp) was already asked. The ask is recorded before it is returned, so a
    Grok without the monitor tool is not asked again; a session resumed in a new process is."""
    from _unimatrix import proc

    rows = grok._read_rows(home)
    pid = next((r.get("pid") for r in rows if isinstance(r, dict) and r.get("session_id") == session_id
                and type(r.get("pid")) is int), None)
    if pid is None:
        return None
    argv = proc._process_argv(pid)
    if not argv or not _grok_image(argv) or _headless(argv):
        return None
    try:
        stamp = proc.proc_start(pid)
    except OSError:
        return None
    for sid in [session_id, *grok._process_session_ids(home, session_id)]:
        root = grok.inbox_root(home, sid)
        if root is None:
            continue
        held = grok._read_json(root / "watch.json")
        watcher = held.get("pid") if isinstance(held, dict) else None
        if type(watcher) is int and proc.pid_alive(watcher):
            return None
        asked = grok._read_json(root / "armed.json")
        if isinstance(asked, dict) and asked.get("pid") == pid and asked.get("pid_start") == stamp:
            return None
    root = grok.inbox_root(home, session_id)
    if root is None:
        return None
    root.mkdir(parents=True, exist_ok=True)
    grok._write_atomic(root / "armed.json", json.dumps({"pid": pid, "pid_start": stamp, "ts": time.time()}))
    return ("Start the Unimatrix mail watcher now, once. Call your `monitor` tool with persistent set to true "
            f"and this command: {watch_command(session_id)}\n"
            "Do not run it any other way. Reply with one short line when it is running.")


def decide(payload, home=None) -> "dict | None":
    """Block reason for a completed main-session turn, else None."""
    grok = _boot()
    if not isinstance(payload, dict) or grok.coordinator_worker():
        return None
    if payload.get("subagentType") or payload.get("subagent_type"):
        return None
    prompt_id = payload.get("promptId") or payload.get("prompt_id")
    if not prompt_id:
        return None
    session_id = _session_id(payload)
    if session_id is None:
        return None
    home = home or grok.grok_home()
    continuing = bool(payload.get("stopHookActive") or payload.get("stop_hook_active"))
    try:
        grok.confirm_started(home, session_id, prompt_id, continuing)
        text = grok.offer_mail(home, session_id, prompt_id)
        arming = None if continuing else _arming_text(grok, home, session_id)
    except OSError:
        return None
    reason = "\n\n".join(part for part in (text, arming) if part)
    if not reason:
        return None
    return {"decision": "block", "reason": reason}


def decide_tool(payload, home=None, at=None) -> "dict | None":
    """`hookSpecificOutput` carrying pending mail for a main-session tool call, else None.

    An empty inbox returns before the adapter is imported."""
    if not isinstance(payload, dict):
        return None
    if payload.get("subagentType") or payload.get("subagent_type"):
        return None
    session_id = _session_id(payload)
    tool_use_id = payload.get("toolUseId") or payload.get("tool_use_id")
    if session_id is None or not isinstance(tool_use_id, str) or not tool_use_id:
        return None
    if home is None:
        home = Path(os.environ.get("GROK_HOME") or Path.home() / ".grok")
    if not _anything_pending(home, session_id):
        return None
    grok = _boot()
    if grok.coordinator_worker():
        return None
    try:
        grok.confirm_tool_offers(home, session_id)
        text = grok.offer_tool_mail(home, session_id, tool_use_id, at=at)
    except OSError:
        return None
    if not text:
        return None
    return {"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": text}}


def main(argv=None) -> int:
    del argv
    started = time.time()
    raw = sys.stdin.read()
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except ValueError:
        payload = {}
    if isinstance(payload, dict) and _event(payload) == "posttooluse":
        decision = decide_tool(payload, at=started)
    else:
        decision = decide(payload)
    if decision is not None:
        sys.stdout.write(json.dumps(decision) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
