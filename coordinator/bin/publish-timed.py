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
`row_staging_unattributed wall=<s>`. The last line is the child's `io_counters: full_compares=<n> binary_sniffs=<n>`
re-emitted, or `io_counters: missing` when the log has none. Before it, a `round_substeps` section lists one
`<label> wall= cpu_total= calls=` line per `<round>` label that is not a `phase:` line, by wall descending.
After `round_substeps`, the round's `gate_reads:` lines are re-emitted in log order (`gate_reads: missing` when
there are none), then its `check_io: check=<name> opens=<n> bytes=<n> spawns=<n>` lines (one per end-of-run check,
then `check=total`; `check_io: missing` when there are none), then `mirror_seed: warm=<n> network=<n>` counts rounds' mirrors seeded from the warm mirror and
those whose seed was skipped (one `mirror_seed: <key> skipped (<first line of why>)` line each). A key with no warm
mirror registered logs neither message and is not counted.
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
_IO_COUNTERS = re.compile(r"^\s*io_counters: full_compares=(?P<f>\d+) binary_sniffs=(?P<b>\d+)\s*$")
_GATE_READS = re.compile(r"^\s*gate_reads: (?P<body>.*)$")
_CHECK_IO = re.compile(r"^\s*check_io: (?P<body>check=.*)$")
_SEED_WARM = re.compile(r"Round mirror '[^']*' seeded from the warm mirror")
_SEED_SKIPPED = re.compile(r"Advisory: warm mirror seed of '(?P<key>[^']*)' skipped \((?P<why>.*)$")

_ROUND_ROW = re.compile(
    r"\[timing\]\s+<round>: (?P<label>\w+): (?P<wall>[\d.]+)s wall / (?P<cpu>[\d.]+)s cpu(?P<tail>.*)$"
)


def _python() -> str:
    """A console python for a child process (lib/python_interp), never a forwarder exe."""
    import os

    lib_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "lib")
    if lib_dir not in sys.path:
        sys.path.append(lib_dir)
    from python_interp import resolve_console_python

    return resolve_console_python() or sys.executable


class RoundSubStep:
    """One `<round>` `_time_phase` label summed over its calls; cpu_total is None when no call reported it."""

    def __init__(self, label: str) -> None:
        self.label = label
        self.wall = 0.0
        self.cpu_total: "Optional[float]" = None
        self.calls = 0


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


def extract_round_substeps(lines: "Iterable[str]") -> "List[RoundSubStep]":
    """Aggregate the `[timing]   <round>: <label>: ...` lines by label (phase lines excluded), in first-seen order."""
    steps: "dict[str, RoundSubStep]" = {}
    for line in collapse_double_write(list(lines)):
        m = _ROUND_ROW.search(line)
        if not m or m["label"] == "phase":
            continue
        step = steps.setdefault(m["label"], RoundSubStep(m["label"]))
        step.calls += 1
        step.wall += float(m["wall"])
        cpu = _CPU_TOTAL.search(m["tail"])
        if cpu and cpu["v"] != "unavailable":
            step.cpu_total = (step.cpu_total or 0.0) + float(cpu["v"])
    return list(steps.values())


def render_round_substeps(steps: "Sequence[RoundSubStep]") -> str:
    """Format the `round_substeps` section, wall descending; empty when no `<round>` label was logged."""
    if not steps:
        return ""
    out = ["round_substeps"]
    for st in sorted(steps, key=lambda s: -s.wall):
        cpu = f"{st.cpu_total:.3f}" if st.cpu_total is not None else "unavailable"
        out.append(f"{st.label} wall={st.wall:.3f} cpu_total={cpu} calls={st.calls}")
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


def extract_io_counters(lines: "Iterable[str]") -> str:
    """Return the child's `io_counters: ...` line (last one wins), or `io_counters: missing` when it printed none."""
    found = "io_counters: missing"
    for line in lines:
        m = _IO_COUNTERS.search(line)
        if m:
            found = f"io_counters: full_compares={m['f']} binary_sniffs={m['b']}"
    return found


def extract_gate_reads(lines: "Iterable[str]") -> str:
    """Return the round's `gate_reads: ...` lines in log order (stripped), or `gate_reads: missing` when it printed none."""
    found = [m["body"].rstrip() for m in map(_GATE_READS.match, collapse_double_write(list(lines))) if m]
    return "\n".join(f"gate_reads: {body}" for body in found) if found else "gate_reads: missing"


def extract_check_io(lines: "Iterable[str]") -> str:
    """Return the round's `check_io:` lines in log order (stripped), or `check_io: missing` when it printed none."""
    found = [m["body"].rstrip() for m in map(_CHECK_IO.match, collapse_double_write(list(lines))) if m]
    return "\n".join(f"check_io: {body}" for body in found) if found else "check_io: missing"


def extract_mirror_seed(lines: "Iterable[str]") -> str:
    """Return `mirror_seed: warm=<n> network=<n>` plus one `mirror_seed: <key> skipped (<why>)` line per skipped key.

    A key with no warm mirror registered logs neither message and is not counted. `<why>` is the first line of the
    advisory: git's multi-line stderr may continue on later lines, and the closing `); cloning from` may be absent."""
    warm = 0
    skipped: "List[Tuple[str, str]]" = []
    for line in collapse_double_write(list(lines)):
        if _SEED_WARM.search(line):
            warm += 1
            continue
        m = _SEED_SKIPPED.search(line)
        if m:
            why = m["why"].split("); cloning from", 1)[0].rstrip()
            skipped.append((m["key"], why))
    out = [f"mirror_seed: warm={warm} network={len(skipped)}"]
    out.extend(f"mirror_seed: {key} skipped ({why})" for key, why in skipped)
    return "\n".join(out)


def _run_round(extra: "Sequence[str]") -> "Tuple[int, List[str]]":
    log_dir = _REPO_ROOT / ".coordinator-local" / "publish-rounds"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / (time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + "-publish-timed.log")
    lines: "List[str]" = []
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    with log_path.open("w", encoding="utf-8") as log:
        proc = subprocess.Popen(
            [_python(), str(_ROUND_SCRIPT), *extra],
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
    round_substeps = render_round_substeps(extract_round_substeps(lines))
    if round_substeps:
        print(round_substeps)
    print(extract_gate_reads(lines))
    print(extract_check_io(lines))
    print(extract_mirror_seed(lines))
    print(extract_io_counters(lines))
    return rc


if __name__ == "__main__":
    sys.exit(main())
