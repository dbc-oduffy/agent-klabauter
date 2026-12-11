"""Cold-index stage cost and killed-rebuild resume, over a tmp repo with many run dirs and no `.built-v3` sentinel.

Builds a repo whose `state/warp` holds N fresh run dirs (every `--withheld-every`th carries a `halted.json` with
withheld keys), times `write_baseline.exclude_halted_withheld` over a 10-path capture in process time (never wall
clock), counts `halted.json` opens, then runs `rebuild` to the end (`full_reads`), resets, kills a second rebuild
after N/2 reads and re-runs it (`resume_reads_after_kill`). Prints one JSON line: run_dirs, withheld_every,
legacy_scan, stage_ms, marker_reads, sentinel_written, index_cold, full_reads, resume_reads_after_kill,
resumed_complete.
Run: `python coordinator_core/benchmarks/stage_cold_halted_index_budget.py --run-dirs 7000 --withheld-every 2
[--legacy-scan] [--assert] [--keep]`. `--legacy-scan` times the pre-fix per-marker scan (every run dir's
`halted.json` through `halted_run._read`) instead of the staged-path lookup. `--assert` exits 1 when stage_ms is at
or above `BAR_MS` or the resume reads are not below the full reads. `--keep` builds the cold fixture under the
scratch root, leaves it, prints `{"repo": <path>}` and measures nothing.
"""

from __future__ import annotations

import argparse
import builtins
import json
import os
import shutil
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from coordinator_core.benchmarks import declare_benchmark_origin

BAR_MS = 500.0
CAPTURE_PATHS = 10
SIZING = "state/sizings/2026-12/cold-index-fixture.yaml"
SELF_RUN = "ask-20261211T000000-self00"


class Killed(RuntimeError):
    """The injected mid-scan kill of the second rebuild."""


def build_repo(root: Path, run_dirs: int, withheld_every: int) -> list[str]:
    """Create `run_dirs` fresh run dirs under `root/state/warp` (every `withheld_every`th halted with withheld keys
    `pkg/w_<i>.py`) and the live files for the first `CAPTURE_PATHS` withheld keys; return those keys."""
    stamp = (datetime.now(timezone.utc) - timedelta(hours=1)).strftime("%Y%m%dT%H%M%S")
    warp = root / "state" / "warp"
    warp.mkdir(parents=True, exist_ok=True)
    (root / ".git" / "objects").mkdir(parents=True, exist_ok=True)  # `capture` resolves the git common dir
    (root / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8", newline="\n")
    keys: list[str] = []
    for i in range(run_dirs):
        d = warp / f"ask-{stamp}-{i:06x}"
        d.mkdir()
        if withheld_every > 0 and i % withheld_every == 0:
            key = f"pkg/w_{i}.py"
            body = {"status": "halted", "sizing_rel": SIZING, "run_artifacts": {"withheld": {key: f"blob{i}"}}}
            (d / "halted.json").write_text(json.dumps(body), encoding="utf-8", newline="\n")
            if len(keys) < CAPTURE_PATHS:
                keys.append(key)
    (root / "pkg").mkdir(exist_ok=True)
    for key in keys:
        (root / key).write_text("live\n", encoding="utf-8", newline="\n")
    return keys


def _reset_index(root: Path) -> None:
    from coordinator_core.ops.dispatch_emit import halted_withheld_index as idx

    shutil.rmtree(root / ".coordinator-local", ignore_errors=True)
    idx._STAT_CACHE.clear()
    idx._drop_snapshot(root)
    idx.forget_fresh()
    idx.call_io_scope.invalidate(idx._PARSED)


def _count_halted_opens() -> tuple:
    """Patch `builtins.open` to count opens of a `halted.json`; return `(undo, opened paths list)`."""
    real: Callable[..., object] = builtins.open
    opened: list = []

    def counting(file: object, *args: object, **kwargs: object) -> object:
        if isinstance(file, (str, os.PathLike)) and os.fspath(file).endswith("halted.json"):
            opened.append(os.fspath(file))
        return real(file, *args, **kwargs)

    setattr(builtins, "open", counting)
    return (lambda: setattr(builtins, "open", real)), opened


def _stage_leg(root: Path, keys: list[str], legacy_scan: bool) -> dict:
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit import halted_withheld_index as idx
    from coordinator_core.ops.dispatch_emit import write_baseline as wb

    captured = wb.capture(root, keys)
    undo, opened = _count_halted_opens()
    notes: list = []
    try:
        start = time.process_time()
        if legacy_scan:
            for name in sorted(os.listdir(root / "state" / "warp")):
                halted_run._read(root / "state" / "warp" / name)
        else:
            wb.exclude_halted_withheld(root, captured, SIZING, SELF_RUN, notes)
        stage_ms = (time.process_time() - start) * 1000.0
    finally:
        undo()
    return {
        "stage_ms": round(stage_ms, 1),
        "marker_reads": len(opened),
        "sentinel_written": (root / idx.INDEX_DIR / idx.SENTINEL).exists(),
        "index_cold": any(str(n).startswith("index_cold") for n in notes),
    }


def _rebuild_counting(root: Path, kill_after: Optional[int]) -> tuple[int, bool]:
    """Run `rebuild`, counting `_read_marker` calls; raise `Killed` on the call after `kill_after`.
    Returns (reads, killed)."""
    from coordinator_core.ops.dispatch_emit import halted_withheld_index as idx

    real = idx._read_marker
    reads = [0]

    def counted(record_dir: str) -> tuple:
        if kill_after is not None and reads[0] >= kill_after:
            raise Killed()
        reads[0] += 1
        return real(record_dir)

    setattr(idx, "_read_marker", counted)
    try:
        idx.rebuild(root)
        return reads[0], False
    except Killed:
        return reads[0], True
    finally:
        setattr(idx, "_read_marker", real)


def _resume_leg(root: Path, run_dirs: int) -> dict:
    from coordinator_core.ops.dispatch_emit import halted_withheld_index as idx

    _reset_index(root)
    full_reads, _ = _rebuild_counting(root, None)
    _reset_index(root)
    _, killed = _rebuild_counting(root, run_dirs // 2)
    resumed, _ = _rebuild_counting(root, None)
    done = (root / idx.INDEX_DIR / idx.SENTINEL).exists() and not (root / idx.INDEX_DIR / idx.CURSOR_FILE).exists()
    return {"full_reads": full_reads, "resume_reads_after_kill": resumed, "resumed_complete": bool(killed and done)}


def measure(root: Path, run_dirs: int, withheld_every: int, legacy_scan: bool = False) -> dict:
    """Build the cold fixture under `root` and return the result row."""
    keys = build_repo(root, run_dirs, withheld_every)
    row = {"run_dirs": run_dirs, "withheld_every": withheld_every, "legacy_scan": legacy_scan}
    row.update(_stage_leg(root, keys, legacy_scan))
    row.update(_resume_leg(root, run_dirs))
    return row


def main(argv: Optional[list] = None) -> int:
    """Measure (or with `--keep` only build) the cold fixture; print one JSON line; `--assert` gates the exit code."""
    parser = argparse.ArgumentParser(prog="stage_cold_halted_index_budget", description=__doc__.splitlines()[0])
    parser.add_argument("--run-dirs", type=int, default=7000)
    parser.add_argument("--withheld-every", type=int, default=2)
    parser.add_argument("--legacy-scan", action="store_true")
    parser.add_argument("--assert", dest="gate", action="store_true")
    parser.add_argument("--keep", action="store_true")
    args = parser.parse_args(argv)
    declare_benchmark_origin()
    from coordinator_core import temp_layout

    parent = temp_layout.scratch_root()
    parent.mkdir(parents=True, exist_ok=True)
    root = temp_layout.mkdtemp_in("hwi-", parent)
    if args.keep:
        build_repo(root, args.run_dirs, args.withheld_every)
        sys.stdout.write(json.dumps({"repo": os.fspath(root)}) + "\n")
        return 0
    try:
        row = measure(root, args.run_dirs, args.withheld_every, args.legacy_scan)
    finally:
        shutil.rmtree(root, ignore_errors=True)
    sys.stdout.write(json.dumps(row) + "\n")
    if args.gate and (row["stage_ms"] >= BAR_MS or row["resume_reads_after_kill"] >= row["full_reads"]):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
