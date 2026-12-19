#!/usr/bin/env python3
"""publish-timed.py -- print a publish round's per-phase wall timings.

Run: publish-timed.py [ROUND_LOG | -] [-- percolate-round args]

With a log path (or `-` for stdin) it parses that round log. With no arguments it runs
coordinator/bin/percolate-round.py at default arguments, tees the round's output to
.coordinator-local/publish-rounds/<utc>-publish-timed.log, and exits with the round's exit code.
Extra argv after `--` is passed through to percolate-round.py.

Output: one `<phase> <wall_s>` line per `[timing]   <round>: phase:<name>:` line, then
`round_total <wall_s>` from the `round wall time:` line. Only lines publish.py already emits are parsed.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Iterable, List, Optional, Sequence, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
from publish_round_redo_probe import collapse_double_write  # noqa: E402

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
_ROUND_SCRIPT = Path(__file__).resolve().parent / "percolate-round.py"
_PHASE = re.compile(r"\[timing\]\s+<round>: phase:(?P<name>\S+): (?P<s>[\d.]+)s wall")
_TOTAL = re.compile(r"\[timing\] round wall time: (?P<s>[\d.]+)s")


def extract(lines: "Iterable[str]") -> "Tuple[List[Tuple[str, float]], Optional[float]]":
    """Return the (phase, wall_s) pairs in log order and the round wall time, or None when absent."""
    phases: "List[Tuple[str, float]]" = []
    total: "Optional[float]" = None
    for line in collapse_double_write(list(lines)):
        m = _PHASE.search(line)
        if m:
            phases.append((m["name"], float(m["s"])))
            continue
        m = _TOTAL.search(line)
        if m:
            total = float(m["s"])
    return phases, total


def render(phases: "Sequence[Tuple[str, float]]", total: "Optional[float]") -> str:
    """Format the table: one `<phase> <wall_s>` line per phase, then `round_total <wall_s>`."""
    rows = [f"{name} {wall:.3f}" for name, wall in phases]
    rows.append(f"round_total {total:.3f}" if total is not None else "round_total unavailable")
    return "\n".join(rows)


def _run_round(extra: "Sequence[str]") -> "Tuple[int, List[str]]":
    log_dir = _REPO_ROOT / ".coordinator-local" / "publish-rounds"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / (time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + "-publish-timed.log")
    lines: "List[str]" = []
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    with log_path.open("w", encoding="utf-8") as log:
        proc = subprocess.Popen(
            [sys.executable, str(_ROUND_SCRIPT), *extra],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=flags,
        )
        assert proc.stdout is not None
        for line in proc.stdout:
            log.write(line)
            lines.append(line)
        rc = proc.wait()
    print(f"publish-timed: round log {log_path}", file=sys.stderr)
    return rc, lines


def main(argv: "Optional[Sequence[str]]" = None) -> int:
    """Print the per-phase table for a log, or run a default round and print it; return the round's exit code."""
    args = list(sys.argv[1:] if argv is None else argv)
    extra: "List[str]" = []
    if "--" in args:
        idx = args.index("--")
        args, extra = args[:idx], args[idx + 1 :]
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("log", nargs="?", help="round log path, or - for stdin; omit to run a round")
    ns = parser.parse_args(args)
    rc = 0
    if ns.log is None:
        rc, lines = _run_round(extra)
    elif ns.log == "-":
        lines = sys.stdin.read().splitlines()
    else:
        lines = Path(ns.log).read_text(encoding="utf-8", errors="replace").splitlines()
    phases, total = extract(lines)
    print(render(phases, total))
    return rc


if __name__ == "__main__":
    sys.exit(main())
