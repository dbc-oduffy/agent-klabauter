"""
coordinator_core.group_em.operator_start -- the start record an operator-facing app writes when a
person starts a session from its window (Cockpit's cockpit).

Such an app runs every engine headless, so the engine's own session record reads as a headless
spawn (Codex `source: exec`) or does not exist (Agy, Vibe, Muse). The app writes
`<settings home>/operator-starts/<session id>.json` before the session's first turn:
`{schema_version: 1, host, session_id, provider, cwd, started_at, pid, start_epoch, ended_at}`,
where `session_id` is the coordinator id the session runs under, `pid`/`start_epoch` name the
process that runs it, and `ended_at` is null until the session closes.

The path derives from the session id and is never accepted from a caller. Read-only and
fail-closed: a malformed record is absent.

It is as trustworthy as the harness records beside it and no more: any process running
unsandboxed as the same user can write either. So it vouches only for engines that leave no usable
record of their own, never for Claude, and a claim on it needs the recorded process alive.
"""

from __future__ import annotations

import json
from pathlib import Path

from coordinator_core._settings_home import settings_home

GENERATES = []

_MAX_BYTES = 1 << 16
_HOSTS = frozenset({"cockpit"})
_SELF_EVIDENT = frozenset({"claude"})


def record_path(session_id: str, root: Path | None = None) -> Path:
    return (root or settings_home() / "operator-starts") / f"{session_id}.json"


def read(session_id: str, root: Path | None = None) -> dict | None:
    from coordinator_core.group_em.human_entry import valid_session_id
    from coordinator_core.session.host_session_registry import PROVIDERS

    if not valid_session_id(session_id):
        return None
    try:
        with record_path(session_id, root).open("rb") as handle:
            record = json.loads(handle.read(_MAX_BYTES))
    except (OSError, ValueError):
        return None
    if not (
        isinstance(record, dict)
        and record.get("schema_version") == 1
        and record.get("host") in _HOSTS
        and record.get("provider") in PROVIDERS
        and record["provider"] not in _SELF_EVIDENT
        and record.get("session_id") == session_id
        and all(isinstance(record.get(k), str) and record[k] for k in ("cwd", "started_at"))
    ):
        return None
    return record


def is_live(session_id: str, root: Path | None = None) -> bool:
    """True while the recorded session is open and the exact process that runs it is alive."""
    record = read(session_id, root)
    if record is None or record.get("ended_at") is not None:
        return False
    pid, epoch = record.get("pid"), record.get("start_epoch")
    if type(pid) is not int or type(epoch) not in (int, float):
        return False
    from coordinator_core.session import core

    return core.stable_pid_alive(pid, stored_start_epoch=str(int(epoch)))
