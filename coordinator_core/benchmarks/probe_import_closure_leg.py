"""Measure the import_closure leg of a land: `landing_integrity.import_closure_findings` run under
`land_deadline.scope` over the N most recently changed tracked `.py` files of this repo, reporting the
process time `land_deadline.leg_receipt()` charges to every `authoring_leaks.import_closure*` leg and to
`landing_integrity.import_closure_findings`.

Run: `python -m coordinator_core.benchmarks.probe_import_closure_leg --paths 30 [--root DIR]`.
Prints one JSON line `{import_closure_leg_process_time_ms, by_leg, read_calls, spawns, paths}`;
exit 0 when the figure is under `TARGET_MS`, 1 otherwise.
"""
import argparse
import json
import sys
from pathlib import Path

SRC = Path(__file__).resolve().parents[2]
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from coordinator_core.benchmarks import declare_benchmark_origin
from coordinator_core.git.run import run_git

TARGET_MS = 100.0
LEG_PREFIX = "authoring_leaks.import_closure"
ENTRY_LEG = "landing_integrity.import_closure_findings"
READ_LEG = "authoring_leaks.import_closure._read_text"


def recent_py_paths(root: Path, n: int) -> list:
    """The `n` most recently changed tracked `.py` paths under `root` that exist on disk, newest first."""
    tracked = set(run_git(["ls-files", "--", "*.py"], cwd=str(root)).stdout.split("\n"))
    log = run_git(["log", "--name-only", "--pretty=format:", "-n", "2000"], cwd=str(root)).stdout
    out: list = []
    seen: set = set()
    for line in log.split("\n"):
        rel = line.strip()
        if not rel or rel in seen or rel not in tracked or not (root / rel).is_file():
            continue
        seen.add(rel)
        out.append(rel)
        if len(out) >= n:
            break
    return out


def is_import_closure_leg(leg: str) -> bool:
    """True for a leg row the import_closure cost is summed over."""
    return leg.startswith(LEG_PREFIX) or leg == ENTRY_LEG


def measure(root: Path, n: int) -> dict:
    """Run the entry point once over the `n` newest tracked `.py` files and return the report dict."""
    from coordinator_core.ops.dispatch_emit import land_deadline, landing_integrity

    paths = recent_py_paths(root, n)
    with land_deadline.scope():
        landing_integrity.import_closure_findings(root, paths, [])
        rows = land_deadline.leg_receipt()
    by_leg: dict = {}
    spawns = 0
    read_calls = 0
    total = 0.0
    for row in rows:
        leg = row["leg"]
        if not is_import_closure_leg(leg):
            continue
        ms = float(row["process_time_ms"] or 0.0)
        by_leg[leg] = round(by_leg.get(leg, 0.0) + ms, 3)
        total += ms
        spawns += int(row.get("spawns") or 0)
        if leg == READ_LEG:
            read_calls += 1
    return {
        "import_closure_leg_process_time_ms": round(total, 3),
        "by_leg": by_leg,
        "read_calls": read_calls,
        "spawns": spawns,
        "paths": len(paths),
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--paths", type=int, default=30)
    parser.add_argument("--root", default=str(SRC))
    args = parser.parse_args(argv)
    declare_benchmark_origin()
    report = measure(Path(args.root), args.paths)
    print(json.dumps(report))
    return 0 if report["import_closure_leg_process_time_ms"] < TARGET_MS else 1


if __name__ == "__main__":
    sys.exit(main())
