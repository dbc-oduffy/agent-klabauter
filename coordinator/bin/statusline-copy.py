#!/usr/bin/env python3
"""statusline-copy: print the full status line of every live registered host session; copy it with OSC 52 on a tty."""
from __future__ import annotations

import argparse
import base64
import sys
from pathlib import Path

BIN_DIR = Path(__file__).resolve().parent


def _status_bar_line():
    """The sibling `_unimatrix.status_bar_line` module; the bin dir joins sys.path here, never at import."""
    if str(BIN_DIR) not in sys.path:
        sys.path.insert(0, str(BIN_DIR))
    from _unimatrix import status_bar_line
    return status_bar_line


def session_lines(pids: set[int] | None = None, session_id: str | None = None) -> list[str]:
    """One full status line per live session. A PID filter can match multiple sessions.

    `session_id` selects one thread by a birth-verified row read; an unknown or ended id yields no lines.
    An unreadable registry yields no lines.
    """
    status_bar_line = _status_bar_line()
    try:
        registry = status_bar_line._registry()
        if session_id is not None:
            row = registry.lookup(session_id)
            rows = [row] if isinstance(row, dict) else []
        else:
            rows = registry.snapshot().values()
    except Exception:
        return []
    try:
        lib = str(BIN_DIR / "lib")
        if lib not in sys.path:
            sys.path.insert(0, lib)
        from cc_invoke import ensure_engine_on_path

        ensure_engine_on_path(__file__)
        from coordinator_core.tui_status.fields import resolve_name
    except ImportError:
        # An older engine can format workflow IDs before it publishes canonical routes.
        resolve_name = None
    lines: list[str] = []
    for row in sorted(rows, key=lambda r: (str(r.get("provider")), str(r.get("session_id")))):
        provider, sid = row.get("provider"), row.get("session_id")
        if not isinstance(provider, str) or not isinstance(sid, str):
            continue
        if pids is not None and row.get("pid") not in pids:
            continue
        route = resolve_name(provider, (sid,)) if resolve_name is not None else None
        name = route or row.get("name")
        if not isinstance(name, str) or not name:
            name = f"{status_bar_line.LABELS.get(provider, provider)} · unnamed"
        token = status_bar_line._workflow_token(sid)
        lines.append(f"{name} · {token}" if token else name)
    return lines


def osc52(text: str) -> str:
    """The OSC 52 sequence that sets the terminal clipboard to `text`."""
    return "\x1b]52;c;" + base64.b64encode(text.encode("utf-8")).decode("ascii") + "\x07"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="statusline-copy", description=__doc__)
    parser.add_argument("--pid", type=int, action="append", default=None,
                        help="only sessions registered under this host pid (repeatable)")
    parser.add_argument("--session-id", default=None,
                        help="only the session with this exact native thread id")
    args = parser.parse_args(argv)
    lines = session_lines(set(args.pid) if args.pid else None, args.session_id)
    text = "\n".join(lines)
    if text:
        print(text)
    if text and sys.stdout.isatty():
        sys.stdout.write(osc52(text))
        sys.stdout.flush()
    return 0 if lines else 1


if __name__ == "__main__":
    sys.exit(main())
