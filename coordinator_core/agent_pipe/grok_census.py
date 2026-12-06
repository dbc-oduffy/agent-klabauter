"""Grok sessions census: read summary.json and usage.json per session under a grok home.

Run `python -m coordinator_core.agent_pipe.grok_census [--home DIR]` to print one JSON
record per session. A session directory sits at sessions/<id> or sessions/<cwd-slug>/<id>.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Iterator
from pathlib import Path

FILES = ("summary.json", "usage.json")


def grok_home(home=None) -> Path:
    """The grok state dir: the given home, else $GROK_HOME, else ~/.grok."""
    if home:
        return Path(home)
    return Path(os.environ.get("GROK_HOME") or Path.home() / ".grok")


def _load(path: Path) -> dict:
    """One file as a typed record: {"status": "ok", "data": ...}, "missing" or "unreadable"."""
    if not path.is_file():
        return {"status": "missing", "data": None}
    try:
        return {"status": "ok", "data": json.loads(path.read_text(encoding="utf-8"))}
    except (OSError, ValueError) as exc:
        return {"status": "unreadable", "data": None, "error": str(exc)}


def _session_dirs(sessions: Path) -> Iterator[Path]:
    if not sessions.is_dir():
        return
    for child in sorted(sessions.iterdir()):
        if not child.is_dir():
            continue
        if any((child / name).exists() for name in FILES):
            yield child
            continue
        for grand in sorted(child.iterdir()):
            if grand.is_dir() and any((grand / name).exists() for name in FILES):
                yield grand


def read_census(home=None) -> list[dict]:
    """One record per session dir: session_id, path, summary and usage (each status + data)."""
    sessions = grok_home(home) / "sessions"
    records = []
    for directory in _session_dirs(sessions):
        summary = _load(directory / "summary.json")
        usage = _load(directory / "usage.json")
        session_id = directory.name
        info = summary["data"].get("info") if isinstance(summary["data"], dict) else None
        if isinstance(info, dict) and info.get("id"):
            session_id = info["id"]
        records.append({
            "session_id": session_id,
            "path": str(directory),
            "summary": summary,
            "usage": usage,
        })
    return records


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="grok_census", description=__doc__.splitlines()[0])
    parser.add_argument("--home", help="grok home dir (default: $GROK_HOME or ~/.grok)")
    args = parser.parse_args(argv)
    for record in read_census(args.home):
        sys.stdout.write(json.dumps(record, sort_keys=True) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
