#!/usr/bin/env python3
"""Vibe status companion: live Mistral (Vibe) sessions on this box, read-only.

Answers "which vibe sessions are live, on what model, in which cwd, under what routing name"
from Vibe's own session files. Liveness is the session's active lock
(`<vibe home>/logs/session/active/<sid>.lock.json`) whose `process_id` is still alive —
`meta.json`'s `end_time` is NOT a live marker (it updates at turn end while the session stays
open). Row fields come from `unified/<sid>/meta.json`; an optional
`unified/.session-index.json` lookup adds the index status. The routing name, when the session
registered with the engine, is the `name` field of
`<settings home>/host-sessions/mistral/<sid>.json` (the SessionStart hook's binding).

No liveness of our own is invented: a gone PID is a dead session, a stale lock is skipped.
Never writes anything. Vibe session paths derive from $VIBE_HOME, else `<home>/.vibe`.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _unimatrix.proc import pid_alive  # trap: os.kill(pid, 0) is CTRL_C_EVENT on Windows


def vibe_home(env: dict[str, str] | None = None) -> Path:
    env = os.environ if env is None else env
    return Path(env["VIBE_HOME"]) if env.get("VIBE_HOME") else Path.home() / ".vibe"


def _session_dir(home: Path, sid: str) -> Path | None:
    # Subagent sessions live beside roots as child-<hex>; only real session dirs carry a meta.json.
    d = home / "logs" / "session" / "unified" / sid
    return d if (d / "meta.json").is_file() else None


def _index_entry(home: Path, sid: str) -> dict:
    try:
        index = json.loads((home / "logs" / "session" / "unified" / ".session-index.json").read_text(encoding="utf-8"))
        entries = index.get("sessions", index) if isinstance(index, dict) else index
        for e in entries if isinstance(entries, list) else []:
            if isinstance(e, dict) and (e.get("session_id") == sid or e.get("id") == sid):
                return e
    except (OSError, ValueError, AttributeError, TypeError):
        pass
    return {}


def routing_name(sid: str, env: dict[str, str] | None = None) -> str | None:
    """The engine address bound to this session, when the SessionStart hook registered it."""
    settings = env.get("COORDINATOR_SETTINGS_HOME") if env else None
    base = Path(settings) if settings else Path.home() / ".coordinator-claude-settings"
    try:
        row = json.loads((base / "host-sessions" / "mistral" / f"{sid}.json").read_text(encoding="utf-8"))
        name = row.get("name")
        return name if isinstance(name, str) and name else None
    except (OSError, ValueError, AttributeError):
        return None


def live_sessions(home: Path | None = None, env: dict[str, str] | None = None) -> list[dict]:
    """One row per live vibe session, keyed on the lock file (the liveness source)."""
    home = home or vibe_home(env)
    active = home / "logs" / "session" / "active"
    rows: list[dict] = []
    try:
        locks = sorted(active.glob("*.lock.json"))
    except OSError:
        return []
    for lock in locks:
        try:
            rec = json.loads(lock.read_text(encoding="utf-8"))
            sid = rec.get("session_id") or lock.name.removesuffix(".lock.json")
            pid = rec.get("process_id")
        except (OSError, ValueError):
            continue
        if not isinstance(sid, str) or not pid_alive(pid):
            continue
        sdir = _session_dir(home, sid)
        row: dict = {"session_id": sid, "pid": pid}
        if sdir is not None:
            try:
                meta = json.loads((sdir / "meta.json").read_text(encoding="utf-8"))
                row.update({
                    "title": meta.get("title"),
                    "model": (meta.get("config") or {}).get("active_model") or (meta.get("config") or {}).get("model_name"),
                    "cwd": (meta.get("environment") or {}).get("working_directory"),
                    "start_time": meta.get("start_time"),
                    "bumped_at": meta.get("bumped_at"),
                })
            except (OSError, ValueError, AttributeError):
                pass
        entry = _index_entry(home, sid)
        status = (entry.get("session") or {}).get("status") or entry.get("status")
        if isinstance(status, dict) and status.get("type"):
            row["status"] = status["type"]
        name = routing_name(sid, env)
        if name:
            row["routing_name"] = name
        rows.append(row)
    return rows


def main(argv: list[str] | None = None) -> int:
    if any(a in ("-h", "--help") for a in (argv if argv is not None else sys.argv[1:])):
        print("usage: vibe-status-companion [--json]\nLive Mistral (Vibe) sessions from Vibe's own session files; read-only.")
        return 0
    rows = live_sessions()
    if "--json" in (argv if argv is not None else sys.argv[1:]):
        print(json.dumps({"sessions": rows}, indent=2))
        return 0
    for row in rows:
        title = row.get("title") or "untitled"
        model = row.get("model") or "model not yet observed"
        name = row.get("routing_name") or "unregistered"
        print(f"{row['session_id'][:8]}  {name}  {model}  {title}  {row.get('cwd') or '?'}  [{row.get('status', 'unknown')}]")
    if not rows:
        print("no live vibe sessions")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
