"""Machine-local quiet window: one owned, expiring key that holds only automatic background work.

Key ``engine.quiet_window`` in the machine-local registry holds one JSON string
``{"owner","reason","expires_at"}``. ``read`` judges expiry at call time, so nothing closes the window;
an unset, expired, malformed or unreadable key is no window. Requested ops never consult it.
Command: ``python -m coordinator_core.quiet_window open|status|close``.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional, Sequence

KEY = "engine.quiet_window"
MAX_WINDOW = timedelta(hours=24)


@dataclass(frozen=True)
class QuietWindow:
    owner: str
    reason: str
    expires_at: datetime


def _now(now: Optional[datetime]) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    return now if now.tzinfo else now.replace(tzinfo=timezone.utc)


def _parse_time(text: str) -> Optional[datetime]:
    try:
        stamp = datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def _parse(raw: object, now: datetime) -> tuple[Optional[QuietWindow], bool]:
    """(window, live): the parsed record, and whether it is unexpired and within MAX_WINDOW."""
    try:
        data = json.loads(raw) if isinstance(raw, str) else None
        owner, reason, expiry = data["owner"], data["reason"], data["expires_at"]
    except (ValueError, KeyError, TypeError):
        return None, False
    if not all(isinstance(v, str) and v.strip() for v in (owner, reason, expiry)):
        return None, False
    expires = _parse_time(expiry)
    if expires is None or expires > now + MAX_WINDOW:
        return None, False
    return QuietWindow(owner.strip(), reason.strip(), expires), expires > now


def _raw() -> Optional[str]:
    try:
        from coordinator_core import machine_resolver

        return machine_resolver.registry_get(KEY)
    except Exception:  # noqa: BLE001 -- an unreadable registry is no window
        return None


def read(now: Optional[datetime] = None) -> Optional[QuietWindow]:
    """The open window, or None when unset, expired, malformed, or missing owner, reason or expiry."""
    stamp = _now(now)
    window, live = _parse(_raw(), stamp)
    return window if live else None


def held(work: str, now: Optional[datetime] = None) -> Optional[str]:
    """One line naming ``work``, the owner, reason and expiry while a window is open, else None."""
    window = read(now)
    if window is None:
        return None
    return f"{work} held by quiet window (owner {window.owner}; reason {window.reason}; until {window.expires_at.isoformat()})"


def _describe(window: QuietWindow) -> str:
    return f"owner={window.owner} reason={window.reason} expires_at={window.expires_at.isoformat()}"


def open_window(owner: str, reason: str, minutes: float, now: Optional[datetime] = None) -> tuple[QuietWindow, Optional[QuietWindow]]:
    """Write the window; returns (new, replaced live window or None). ValueError on a blank owner or reason or a bad duration."""
    from coordinator_core import machine_resolver

    if not owner.strip() or not reason.strip():
        raise ValueError("owner and reason must not be blank")
    if not 0 < minutes <= MAX_WINDOW.total_seconds() / 60:
        raise ValueError(f"minutes must be above 0 and at most {int(MAX_WINDOW.total_seconds() // 60)}")
    stamp = _now(now)
    replaced = read(stamp)
    window = QuietWindow(owner.strip(), reason.strip(), (stamp + timedelta(minutes=minutes)).replace(microsecond=0))
    payload = json.dumps(
        {"owner": window.owner, "reason": window.reason, "expires_at": window.expires_at.isoformat()},
        separators=(",", ":"),
    ).replace("'", "\\u0027")
    machine_resolver.registry_set(KEY, payload)
    return window, replaced


def close_window() -> bool:
    """Remove the key; True when one was removed."""
    from coordinator_core import machine_resolver

    return machine_resolver.registry_unset(KEY)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m coordinator_core.quiet_window")
    sub = parser.add_subparsers(dest="cmd", required=True)
    opener = sub.add_parser("open")
    opener.add_argument("--owner", required=True)
    opener.add_argument("--reason", required=True)
    opener.add_argument("--minutes", type=float, required=True)
    sub.add_parser("status")
    sub.add_parser("close")
    args = parser.parse_args(argv)
    if args.cmd == "open":
        try:
            window, replaced = open_window(args.owner, args.reason, args.minutes)
        except (ValueError, OSError) as exc:
            print(f"quiet window not opened: {exc}", file=sys.stderr)
            return 2
        if replaced is not None:
            print(f"replaced: {_describe(replaced)}")
        print(f"open: {_describe(window)}")
        return 0
    if args.cmd == "status":
        window = read()
        print(f"open: {_describe(window)}" if window else "closed")
        return 0
    try:
        removed = close_window()
    except OSError as exc:
        print(f"quiet window not closed: {exc}", file=sys.stderr)
        return 2
    print("closed" if removed else "closed (none was open)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
