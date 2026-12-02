#!/usr/bin/env python3
"""statusline-copy: print the full status line of every live registered host session; copy it with OSC 52 on a tty."""
from __future__ import annotations

import argparse
import base64
import sys
from pathlib import Path

BIN_DIR = Path(__file__).resolve().parent
if str(BIN_DIR) not in sys.path:
    sys.path.insert(0, str(BIN_DIR))

from _unimatrix import status_bar_line  # noqa: E402


def session_lines(pids: set[int] | None = None) -> list[str]:
    """One full status line per live registry row (deduplicated by provider and pid); `pids` narrows to those host pids.

    Never raises: an unreadable registry yields [].
    """
    try:
        rows = list(status_bar_line._registry().snapshot().values())
    except Exception:
        return []
    seen: set[tuple[str, int]] = set()
    lines: list[str] = []
    for row in sorted(rows, key=lambda r: (str(r.get("provider")), str(r.get("session_id")))):
        provider, pid = row.get("provider"), row.get("pid")
        if not isinstance(provider, str) or type(pid) is not int or (provider, pid) in seen:
            continue
        if pids is not None and pid not in pids:
            continue
        seen.add((provider, pid))
        lines.append(status_bar_line.line_for_pid(provider, pid))
    return lines


def osc52(text: str) -> str:
    """The OSC 52 sequence that sets the terminal clipboard to `text`."""
    return "\x1b]52;c;" + base64.b64encode(text.encode("utf-8")).decode("ascii") + "\x07"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="statusline-copy", description=__doc__)
    parser.add_argument("--pid", type=int, action="append", default=None,
                        help="only the session registered under this host pid (repeatable)")
    args = parser.parse_args(argv)
    lines = session_lines(set(args.pid) if args.pid else None)
    text = "\n".join(lines)
    if text:
        print(text)
    if text and sys.stdout.isatty():
        sys.stdout.write(osc52(text))
        sys.stdout.flush()
    return 0 if lines else 1


if __name__ == "__main__":
    sys.exit(main())
