"""The published roster listing: written by the router, read and rechecked by `unimatrix-send.py --list`.

Stdlib-only and inert on import.
"""
from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path

from _unimatrix import proc

FILE_NAME = "roster-list.json"
VERSION = 1
MAX_AGE_SECONDS = 60
CELLS = ("name", "box", "this_box", "vendor", "state", "alive", "pending")
REPLACE_ATTEMPTS = 5
REPLACE_BACKOFF_SECONDS = 0.02


def _start_or_none(pid) -> "str | None":
    try:
        return proc.proc_start(pid)
    except (OSError, OverflowError, TypeError):
        return None


def _stamped(row) -> dict:
    holder = row.get("holder")
    if not isinstance(holder, dict) or holder.get("procStart"):
        return row
    return {**row, "holder": {"pid": holder.get("pid"), "procStart": _start_or_none(holder.get("pid"))}}


def write(state_dir, rows, footer, checked_at, *, far_seen_max_age) -> None:
    """Publish a listing into `state_dir`, atomically and owner-only, stamped with this process as router.

    `rows` are dicts of the CELLS strings plus `holder` ({pid, procStart} or None) and `seen_at` (epoch ms
    or None). `checked_at` is epoch seconds taken before the rows were built. `far_seen_max_age` is the
    roster's FAR_SEEN_MAX_AGE_SECONDS. Raises on failure, leaving any previous file in place."""
    target = Path(state_dir) / FILE_NAME
    data = {"version": VERSION, "checked_at": checked_at, "far_seen_max_age": far_seen_max_age,
            "router": {"pid": os.getpid(), "procStart": _start_or_none(os.getpid())},
            "rows": [_stamped(row) for row in rows], "footer": list(footer)}
    payload = json.dumps(data, separators=(",", ":"))
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=FILE_NAME + ".", suffix=".tmp", dir=target.parent)  # mode 0600
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        for attempt in range(REPLACE_ATTEMPTS):
            try:
                os.replace(tmp, target)
                return
            except PermissionError:  # a reader holding the target open blocks the replace on some systems
                if attempt == REPLACE_ATTEMPTS - 1:
                    raise
                time.sleep(REPLACE_BACKOFF_SECONDS * (attempt + 1))
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _recheck(row, now, window) -> "dict | None":
    """The printed cells of one stored row as of `now`; None when its recorded process is gone."""
    cells = {key: row[key] for key in CELLS}
    if not all(isinstance(value, str) for value in cells.values()):
        raise ValueError("non-string cell")
    holder = row["holder"]
    if holder is not None:
        if not proc.entry_live(holder):
            return None
        if not holder.get("procStart"):
            holder = None  # a live pid with no recorded start may be a reused one
    if cells["state"] == "stale":
        cells["alive"] = "no"
        return cells
    if cells["this_box"] == "yes":
        if holder is None:
            cells["state"], cells["alive"] = "unverified", "unknown"
        return cells
    if holder is None and cells["state"] == "ready":
        cells["state"] = "unverified"
    seen = row["seen_at"]
    age = int(now - seen / 1000) if _number(seen) and now * 1000 >= seen else None
    if age is not None and age <= window:
        cells["alive"] = f"seen {age}s"
    elif cells["alive"] != "unverified":
        cells["alive"] = "unknown"
    return cells


def read(state_dir, now=None) -> "dict | None":
    """`{"age_seconds", "rows", "footer"}` from the published file, rows carrying their final CELLS.

    None when the file cannot be trusted: absent, unreadable, malformed, another version, older than
    MAX_AGE_SECONDS, future-dated, or its router is no longer the same live process. Never raises."""
    try:
        with open(Path(state_dir) / FILE_NAME, encoding="utf-8") as fh:
            data = json.load(fh)
        now = time.time() if now is None else now
        version, checked_at, window = data["version"], data["checked_at"], data["far_seen_max_age"]
        router, footer = data["router"], data["footer"]
        if type(version) is not int or version != VERSION or not (_number(checked_at) and _number(window)):
            return None
        if not 0 <= now - checked_at <= MAX_AGE_SECONDS:
            return None
        if not (router.get("procStart") and proc.entry_live(router)):
            return None
        if not (isinstance(data["rows"], list) and isinstance(footer, list)
                and all(isinstance(line, str) for line in footer)):
            return None
        rows = [cells for row in data["rows"] if (cells := _recheck(row, now, window)) is not None]
        return {"age_seconds": int(now - checked_at), "rows": rows, "footer": footer}
    except Exception:
        return None
