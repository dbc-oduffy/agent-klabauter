"""Read-only census of ``state/warp/*/usage.json``: how many carry real token figures, and why the rest do not.

    python -m coordinator_core.usage.usage_census --root . [--run <run_id>]
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from coordinator_core.usage.usage_record import defects
from coordinator_core.session import record_homes

BARE = "bare"


def _load(path: Path) -> dict | None:
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return body if isinstance(body, dict) else None


def _reason(body: dict | None) -> str:
    reason = (body or {}).get("usage_reason")
    return reason if isinstance(reason, str) and reason else BARE


def census(root: Path) -> dict:
    """Return ``{total, populated, lacking_run_total, by_reason}`` over every run's usage.json under ``root``."""
    total = populated = lacking = 0
    by_reason: dict[str, int] = {}
    for path in sorted(Path(record_homes.home_dir(str(root), "warp")).glob("*/usage.json")):
        body = _load(path)
        total += 1
        if "run_total" not in (body or {}):
            lacking += 1
        if not defects(body or {}):
            populated += 1
        else:
            key = _reason(body)
            by_reason[key] = by_reason.get(key, 0) + 1
    return {"total": total, "populated": populated, "lacking_run_total": lacking, "by_reason": by_reason}


def run_report(root: Path, run_id: str) -> dict:
    """Return ``{run_id, populated, defects, usage_reason}`` for one run; a missing file reports its absence."""
    path = Path(record_homes.home_dir(str(root), "warp")) / run_id / "usage.json"
    body = _load(path)
    if body is None:
        return {"run_id": run_id, "populated": False, "defects": ["usage.json missing or unreadable"], "usage_reason": None}
    found = defects(body)
    reason = body.get("usage_reason")
    return {"run_id": run_id, "populated": not found, "defects": found, "usage_reason": reason if reason else None}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="usage_census", description=__doc__)
    parser.add_argument("--root", default=".", help="repo root holding state/warp")
    parser.add_argument("--run", default=None, help="report one run instead of the census")
    args = parser.parse_args(argv)
    root = Path(args.root)
    out = run_report(root, args.run) if args.run else census(root)
    json.dump(out, sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
