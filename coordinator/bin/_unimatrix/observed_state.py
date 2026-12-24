"""The observed-state vocabulary for how far a Unimatrix message got, and the receiver-written seen receipt.

`seen` is claimed only from a row a receiver's own drain appended to `<settings home>/unimatrix/seen.jsonl`;
a router, relay, bridge or Codex event is at most `handed` or `queued`. Stdlib-only; imports no adapter.
"""

from __future__ import annotations
import json
import os
import time
from pathlib import Path

from _unimatrix import paths

STATES = ("unknown", "not_handed", "handed", "queued", "seen", "replied")
RANK = {state: index for index, state in enumerate(STATES)}

SEEN = "seen.jsonl"
SETTINGS_HOME_KEY = "COORDINATOR_SETTINGS_HOME"
NO_RECEIPT_FAMILIES = frozenset({"claude", "codex"})

MAX_FIELD = 256
TAIL_BYTES = 1 << 20

_WORDS = {
    "replied": "replied",
    "seen": "seen at hook",
    "queued": "queued, not seen",
    "handed": "handed to",
    "not_handed": "not handed",
    "unknown": "unknown",
}


def render(state, family=None) -> str:
    """The sender-facing words for `state` (a STATES member); raises ValueError on any other state.

    `queued` for a family in NO_RECEIPT_FAMILIES, which has no receiver drain proven to write a seen
    receipt, carries `(no receiver receipt for this family)`; every other state renders unchanged."""
    words = _WORDS.get(state)
    if words is None:
        raise ValueError(f"unknown observed state: {state!r}")
    if state == "queued" and family in NO_RECEIPT_FAMILIES:
        return f"{words} (no receiver receipt for this family)"
    return words


def _home(settings_home) -> "str | Path":
    if settings_home is not None:
        return settings_home
    env = os.environ.get(SETTINGS_HOME_KEY)
    return paths.settings_home_for(env if env and env.strip() else None, Path.home())


def seen_path(settings_home=None) -> Path:
    """`<settings home>/unimatrix/seen.jsonl`, the receiver-written seen receipts on this box."""
    return paths.state_dir(_home(settings_home)) / SEEN


def write_seen(msg_id, family, session, settings_home=None) -> bool:
    """Append one seen receipt row for `msg_id`; True when written, False on any failure. Never raises.

    One O_APPEND write of one complete JSON line under 4 KiB, no lock and no spawn, so concurrent
    receiver drains never tear a row; fields are clipped to MAX_FIELD characters."""
    try:
        path = seen_path(settings_home)
        row = {"msg_id": str(msg_id)[:MAX_FIELD], "family": str(family)[:MAX_FIELD],
               "session": str(session)[:MAX_FIELD], "at": time.time()}
        data = (json.dumps(row, separators=(",", ":")) + "\n").encode("utf-8")
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_BINARY", 0)
        try:
            fd = os.open(path, flags, 0o600)
        except FileNotFoundError:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(path, flags, 0o600)
        try:
            os.write(fd, data)
        finally:
            os.close(fd)
        return True
    except Exception:
        return False


def seen_rows(msg_id, settings_home=None) -> list:
    """Receipt rows for `msg_id`, oldest first, read from the last TAIL_BYTES of the local seen.jsonl.

    A missing or unreadable file, a torn line or a row of another id yields nothing; never raises."""
    key = str(msg_id)
    token = key.encode("utf-8")
    out = []
    try:
        with seen_path(settings_home).open("rb") as handle:
            size = handle.seek(0, os.SEEK_END)
            start = max(0, size - TAIL_BYTES)
            handle.seek(start)
            lines = handle.read().splitlines()
        if start:
            lines = lines[1:]
    except Exception:
        return out
    for line in lines:
        if token not in line and b"\\" not in line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("msg_id") == key:
            out.append(row)
    return out
