"""Persisted ignore record for ``group-em-watch --until-event``: noise lines that must not end a wait.

Record: ``<settings-home>/state/group-em/watch/ignore.json``, a JSON list of entries. Each entry is a
line ``pattern`` (case-insensitive regex, searched) or a ``box`` name (case-insensitive, matched as a
whole token), plus a reason and an expiry. Expiry is mandatory and capped at ``MAX_IGNORE_TTL_S``, so
an entry lapses on its own instead of drifting into a stale mute list. Leaf module. Every read fails
open: an absent or malformed record, or an entry that cannot be parsed, ignores nothing.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Iterable, Optional

from coordinator_core._settings_home import settings_home
from coordinator_core.atomic_replace import atomic_write_bytes

KIND_PATTERN = "pattern"
KIND_BOX = "box"
DEFAULT_IGNORE_TTL_S = 8 * 3600
MAX_IGNORE_TTL_S = 7 * 24 * 3600


@dataclass(frozen=True)
class IgnoreEntry:
    kind: str
    value: str
    reason: str
    added_at: float
    expires_at: float

    def matches(self, line: str) -> bool:
        """True when this entry's pattern or box name occurs in ``line``."""
        try:
            return _compile(self.kind, self.value).search(line) is not None
        except re.error:
            return False


def _compile(kind: str, value: str) -> "re.Pattern[str]":
    if kind == KIND_BOX:
        return re.compile(r"(?<![A-Za-z0-9])" + re.escape(value) + r"(?![A-Za-z0-9])", re.IGNORECASE)
    return re.compile(value, re.IGNORECASE)


def _ignore_path(directory: Optional[Path] = None) -> Path:
    base = Path(directory) if directory is not None else settings_home() / "state" / "group-em"
    return base / "watch" / "ignore.json"


def _parse_entry(data: object) -> Optional[IgnoreEntry]:
    if not isinstance(data, dict):
        return None
    kind, value, reason = data.get("kind"), data.get("value"), data.get("reason")
    if kind not in (KIND_PATTERN, KIND_BOX) or not isinstance(value, str) or not value:
        return None
    if not isinstance(reason, str):
        return None
    times = []
    for key in ("added_at", "expires_at"):
        n = data.get(key)
        if isinstance(n, bool) or not isinstance(n, (int, float)):
            return None
        times.append(float(n))
    try:
        _compile(kind, value)
    except re.error:
        return None
    return IgnoreEntry(kind, value, reason, times[0], times[1])


def _read_all(directory: Optional[Path]) -> list[IgnoreEntry]:
    try:
        with open(_ignore_path(directory), "r", encoding="utf-8") as fh:
            data = json.loads(fh.read())
    except (OSError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    parsed = (_parse_entry(item) for item in data)
    return [e for e in parsed if e is not None]


def _live(entry: IgnoreEntry, now: float) -> bool:
    return now < min(entry.expires_at, entry.added_at + MAX_IGNORE_TTL_S)


def read_ignores(now: Optional[float] = None, directory: Optional[Path] = None) -> list[IgnoreEntry]:
    """Live (unexpired, parseable) entries; empty when the record is absent or malformed."""
    t = time.time() if now is None else now
    return [e for e in _read_all(directory) if _live(e, t)]


def _write(entries: Iterable[IgnoreEntry], directory: Optional[Path]) -> None:
    payload = json.dumps([asdict(e) for e in entries], indent=2).encode("utf-8")
    atomic_write_bytes(_ignore_path(directory), payload)


def add_ignore(
    kind: str,
    value: str,
    reason: str,
    ttl_s: float = DEFAULT_IGNORE_TTL_S,
    directory: Optional[Path] = None,
    now: Optional[float] = None,
) -> IgnoreEntry:
    """Add (or replace the same kind+value) entry; ttl_s is clamped to (0, MAX_IGNORE_TTL_S].

    Raises ValueError for an unknown kind, an empty value, or a pattern that is not a valid regex.
    Expired entries are dropped on write.
    """
    if kind not in (KIND_PATTERN, KIND_BOX):
        raise ValueError(f"ignore kind must be {KIND_PATTERN!r} or {KIND_BOX!r}, got {kind!r}")
    if not value.strip():
        raise ValueError("ignore value must not be empty")
    try:
        _compile(kind, value)
    except re.error as exc:
        raise ValueError(f"ignore pattern is not a valid regex: {exc}") from exc
    t = time.time() if now is None else now
    ttl = max(1.0, min(float(ttl_s), float(MAX_IGNORE_TTL_S)))
    entry = IgnoreEntry(kind, value, reason, t, t + ttl)
    kept = [e for e in _read_all(directory) if _live(e, t) and (e.kind, e.value) != (kind, value)]
    _write(kept + [entry], directory)
    return entry


def clear_ignores(value: Optional[str] = None, directory: Optional[Path] = None) -> int:
    """Remove the entries whose value equals ``value`` (all entries when None); return how many."""
    entries = _read_all(directory)
    keep = [] if value is None else [e for e in entries if e.value != value]
    removed = len(entries) - len(keep)
    if removed == 0:
        return 0
    if keep:
        _write(keep, directory)
    else:
        try:
            _ignore_path(directory).unlink()
        except FileNotFoundError:
            pass
    return removed


def filter_lines(
    lines: Iterable[str], now: Optional[float] = None, directory: Optional[Path] = None
) -> list[str]:
    """``lines`` without those matching a live entry; never raises (a failed read drops nothing)."""
    lines = list(lines)
    try:
        entries = read_ignores(now, directory)
    except Exception:
        return lines
    if not entries:
        return lines
    return [ln for ln in lines if not any(e.matches(ln) for e in entries)]
