#!/usr/bin/env python3
"""warm-skew-exit-report.py -- how often the warm engine exits on source/token skew.

Reads the installed engine's `telemetry.jsonl` through
`coordinator_core.warm.telemetry.skew_exit_summary` and prints skew-exit counts
per day and per detail. Default window: the last 7 days; engine root: the clone
this file lives in.

COLD-PATH RULE: runnable with a plain interpreter, naked argparse, no session
surface. Exit 0 always for a readable report, including "no skew exits recorded".
"""

from __future__ import annotations

import argparse
import datetime
import json
import sys
from pathlib import Path

_BIN_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _BIN_DIR.parent.parent

_DEFAULT_DAYS = 7
_EMPTY_LINE = "no skew exits recorded"


def _render(summary: dict, since: str) -> str:
    """Human table for a `skew_exit_summary` dict."""
    lines = [f"skew exits since {since}: {summary['total']}"]
    lines.append("per day:")
    for day, count in sorted(summary["by_day"].items()):
        lines.append(f"  {day}  {count}")
    lines.append("per detail:")
    for detail, count in sorted(summary["by_detail"].items()):
        lines.append(f"  {detail}  {count}")
    lines.append(f"drained {summary['drained']}  cut {summary['cut']}")
    return "\n".join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Report warm-engine skew-exit frequency.")
    parser.add_argument("--days", type=int, default=_DEFAULT_DAYS, help="window in days (default 7)")
    parser.add_argument("--engine-root", default=None, help="engine root (default: this clone)")
    parser.add_argument("--json", action="store_true", help="emit the skew_exit_summary dict as JSON")
    args = parser.parse_args(argv)

    import lib  # noqa: F401 -- bootstraps coordinator/bin/lib onto sys.path
    from cc_invoke import ensure_engine_on_path

    ensure_engine_on_path(__file__)
    from coordinator_core.warm import telemetry

    root = Path(args.engine_root) if args.engine_root else _REPO_ROOT
    since = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=args.days)).date().isoformat()
    summary = telemetry.skew_exit_summary(root, since=since)
    if args.json:
        print(json.dumps(summary, sort_keys=True))
    elif summary["total"] == 0:
        print(_EMPTY_LINE)
    else:
        print(_render(summary, since))
    return 0


if __name__ == "__main__":
    sys.exit(main())
