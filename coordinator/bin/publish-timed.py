#!/usr/bin/env python3
"""publish-timed.py -- print a publish round's per-phase wall timings.

Run: publish-timed.py [ROUND_LOG | -] [-- percolate-round args]

With a log path (or `-` for stdin) it parses that round log. With no arguments it runs
coordinator/bin/percolate-round.py at default arguments, tees the round's output to
.coordinator-local/publish-rounds/<utc>-publish-timed.log, and exits with the round's exit code.
Extra argv after `--` is passed through to percolate-round.py.

Output: one `<phase> <wall_s>` line per `[timing]   <round>: phase:<name>:` line, then
`round_total <wall_s>` from the `round wall time:` line. When the log carries per-row `[timing]   <row>: <label>:`
lines, a `row_staging_substeps` section follows: one `<label> wall= cpu_total= spawns= rows=` line per label,
sorted by cpu_total descending (`unavailable` last), nested labels marked `parent=<label>`, then
`row_staging_unattributed wall=<s>`. Only lines publish.py already emits are parsed.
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
_ROW = re.compile(
    r"\[timing\]\s+(?P<row>.+?): (?P<label>\w+): (?P<wall>[\d.]+)s wall / (?P<cpu>[\d.]+)s cpu(?P<tail>.*)$"
)
_CPU_TOTAL = re.compile(r"\bcpu_total=(?P<v>[\d.]+|unavailable)")
_SPAWNS = re.compile(r"\bspawns=(?P<v>\d+|unavailable)")
# Labels whose span runs inside another label's span; the parent's cost includes the child's.
_NESTED_PARENT = {
    "snapshot_staging_seed": "dispatch_percolate_post_rsync",
    "content_transform_sweep": "dispatch_percolate_post_rsync",
}
# Row labels whose span the round accounts to another round phase (a `_in_round_phase` function), not row_staging.
_OTHER_PHASE = {"run_pre_sync_gates": "pre_sync_gates"}
_PARENT_TAIL = re.compile(r"\bparent=(?P<v>\w+)")
_ROW_STAGING_PHASE = "row_staging"


class SubStep:
    """One `_time_phase` label summed over every row; cpu_total and spawns are None when no row reported them."""

    def __init__(self, label: str) -> None:
        self.label = label
        self.wall = 0.0
        self.cpu_total: "Optional[float]" = None
        self.spawns: "Optional[int]" = None
        self.rows = 0
        self.explicit_parent: "Optional[str]" = None

    @property
    def parent(self) -> "Optional[str]":
        """The `parent=` a row line named, else the `_NESTED_PARENT` entry, else None (top level)."""
        return self.explicit_parent or _NESTED_PARENT.get(self.label)

    @property
    def other_phase(self) -> "Optional[str]":
        """The round phase that owns this label's wall instead of row_staging, or None."""
        return _OTHER_PHASE.get(self.label)


def extract_substeps(lines: "Iterable[str]") -> "List[SubStep]":
    """Aggregate the per-row `[timing]   <row>: <label>: ...` lines by label; `<round>` lines are skipped."""
    steps: "dict[str, SubStep]" = {}
    for line in collapse_double_write(list(lines)):
        m = _ROW.search(line)
        if not m or m["row"].startswith("<round>"):
            continue
        step = steps.setdefault(m["label"], SubStep(m["label"]))
        step.rows += 1
        step.wall += float(m["wall"])
        named = _PARENT_TAIL.search(m["tail"])
        if named:
            step.explicit_parent = named["v"]
        cpu = _CPU_TOTAL.search(m["tail"])
        if cpu and cpu["v"] != "unavailable":
            step.cpu_total = (step.cpu_total or 0.0) + float(cpu["v"])
        spawns = _SPAWNS.search(m["tail"])
        if spawns and spawns["v"] != "unavailable":
            step.spawns = (step.spawns or 0) + int(spawns["v"])
    return list(steps.values())


def render_substeps(steps: "Sequence[SubStep]", phases: "Sequence[Tuple[str, float]]") -> str:
    """Format the `row_staging_substeps` section, sorted by cpu_total descending (unavailable last), then the unattributed wall."""
    if not steps:
        return ""
    ranked = sorted(steps, key=lambda st: (st.cpu_total is None, -(st.cpu_total or 0.0)))
    out = ["row_staging_substeps"]
    for st in ranked:
        cpu = f"{st.cpu_total:.3f}" if st.cpu_total is not None else "unavailable"
        spawns = str(st.spawns) if st.spawns is not None else "unavailable"
        line = f"{st.label} wall={st.wall:.3f} cpu_total={cpu} spawns={spawns} rows={st.rows}"
        if st.parent:
            line += f" parent={st.parent}"
        if st.other_phase:
            line += f" phase={st.other_phase}"
        out.append(line)
    staging = [w for name, w in phases if name == _ROW_STAGING_PHASE]
    if staging:
        top = sum(st.wall for st in steps if not st.parent and not st.other_phase)
        out.append(f"row_staging_unattributed wall={sum(staging) - top:.3f}")
    else:
        out.append("row_staging_unattributed wall=unavailable")
    return "\n".join(out)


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
    substeps = render_substeps(extract_substeps(lines), phases)
    if substeps:
        print(substeps)
    return rc


if __name__ == "__main__":
    sys.exit(main())
