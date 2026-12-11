"""Same-box broadcast helpers for unimatrix-send --broadcast-box: recipient selection, EM gate, per-sender rate window.

Stdlib-only and inert on import.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from _unimatrix import paths, session_role

BROADCAST_WINDOW_SECONDS = 600
WINDOW_ENV = "UNIMATRIX_BROADCAST_WINDOW_SECONDS"


def select_recipients(rows: list, local_box: str, self_name: str) -> list:
    """Sorted names of resolved --list rows (name, box, this_box, stale, alive) that are live on `local_box`, self excluded.

    A row stays only when this_box is True and its box equals local_box (a missing box is excluded), it is not
    stale, and its alive cell is not "no"; "unknown" and "-" stay.
    """
    out = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        name = row.get("name")
        if not name or name == self_name:
            continue
        if row.get("this_box") is not True or row.get("box") != local_box:
            continue
        if row.get("stale") is True or row.get("alive") == "no":
            continue
        out.add(name)
    return sorted(out)


def caller_is_em(family, evidence) -> bool:
    """True when session_role classifies the caller as an EM."""
    return session_role.classify(family, evidence) == "em"


def window_seconds() -> int:
    """Rate window in seconds: UNIMATRIX_BROADCAST_WINDOW_SECONDS when a positive int, else 600."""
    try:
        v = int(os.environ.get(WINDOW_ENV, ""))
    except ValueError:
        return BROADCAST_WINDOW_SECONDS
    return v if v > 0 else BROADCAST_WINDOW_SECONDS


def _state_path(sender, home=None) -> Path:
    key = sender if paths.safe_alias(sender) else hashlib.sha256(str(sender).encode("utf-8")).hexdigest()[:24]
    return paths.state_dir(home) / "broadcast" / f"{key}.json"


def _iso(ts) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(timespec="seconds")


def check_rate(sender: str, now: float, home=None) -> tuple:
    """(ok, next_allowed_iso) for `sender` at epoch seconds `now`.

    An unreadable or corrupt state file reads as no prior broadcast, with a stderr notice.
    """
    p = _state_path(sender, home)
    try:
        last = float(json.loads(p.read_text(encoding="utf-8"))["last"])
    except FileNotFoundError:
        return True, _iso(now)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"unimatrix-send: broadcast rate state unreadable ({exc.__class__.__name__}); allowing", file=sys.stderr)
        return True, _iso(now)
    nxt = last + window_seconds()
    return (now >= nxt), _iso(max(nxt, now))


def record_broadcast(sender, now, home=None) -> None:
    """Atomically record a broadcast by `sender` at epoch seconds `now`."""
    p = _state_path(sender, home)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix=".bc-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"last": float(now)}, fh)
        os.replace(tmp, p)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
