"""Fresh-process process time of `own_delta_detail`'s default call, with git-spawn and read counters.

One fresh child interpreter per repeat (`sys.executable`) runs
`clean_overlay_verify.own_delta_detail(root, run_id, test_leg_run._declared_writes(root, run_id))` (the call
`test_leg_run._declared_overlay_detail` makes) and bills `time.process_time()` around it, so imports and caches
are never shared between repeats. The parent prints one JSON object:
`{run_id, process_s: [...], max_process_s, spawns, reads, unread}`.

`unread` is the own-delta index's flag for the run (`own_delta_index.read(record_dir).unread`), sampled before the
measured call (which seeds a missing index); it is true when
the index module is absent or the run's index is missing, so a run predating the index never passes as fast.
`--enforce-bar` exits 2 when `max_process_s` reaches `BAR_S` or `unread` is true.

Run: `python coordinator_core/benchmarks/own_delta_overlay_process_time.py --repo-root . [--run-id R] [--repeat N]
[--enforce-bar]`. With no `--run-id` the newest halted warp run with a manifest is measured.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

#: The brightline process-time bar (DR-344), in seconds.
BAR_S = 0.5
DEFAULT_REPEAT = 3
_CHILD_FLAG = "--child"


def newest_halted_run(root: Path) -> str | None:
    """Name of the newest (by directory mtime) `state/warp/<run>` holding both `halted.json` and `manifest.json`."""
    base = Path(root) / "state" / "warp"
    if not base.is_dir():
        return None
    held = [d for d in base.iterdir() if (d / "halted.json").is_file() and (d / "manifest.json").is_file()]
    if not held:
        return None
    return max(held, key=lambda d: d.stat().st_mtime).name


def summarize(run_id: str, children: list[dict]) -> dict:
    """The parent's JSON from the children's reports: per-repeat process seconds, their max, the last child's
    counters, and `unread` true when any child saw an unread (or absent) index."""
    process = [c["process_s"] for c in children]
    last = children[-1] if children else {}
    return {
        "run_id": run_id,
        "process_s": process,
        "max_process_s": max(process) if process else None,
        "spawns": last.get("spawns"),
        "reads": last.get("reads"),
        "unread": any(c.get("unread", True) for c in children) if children else True,
    }


def _run_child(root: str, run_id: str) -> dict:
    """In the child: measure one default call and return its report."""
    import time

    sys.path.insert(0, root)
    sys.path.append(str(Path(__file__).resolve().parents[2]))
    from coordinator_core.git import call_io_scope
    from coordinator_core.ops import test_leg_run
    from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov

    counts = {"spawns": 0, "reads": 0}
    real_read = call_io_scope.read_bytes
    real_init = subprocess.Popen.__init__

    def counted_read(path, *, bounded: bool = False) -> bytes | None:
        counts["reads"] += 1
        return real_read(path, bounded=bounded)

    def counted_init(self, *a, **k) -> None:
        counts["spawns"] += 1
        real_init(self, *a, **k)

    rp = Path(root)
    # trap: `own_delta_detail` seeds a missing index, so a later read never reports it unread.
    unread = _index_unread(rp, run_id)
    seed = test_leg_run._declared_writes(rp, run_id)
    # invariant: read before the call, which seeds a missing index.
    unread = _index_unread(rp, run_id)
    setattr(call_io_scope, "read_bytes", counted_read)
    setattr(subprocess.Popen, "__init__", counted_init)
    t0 = time.process_time()
    try:
        out = cov.own_delta_detail(rp, run_id, seed)
    finally:
        process_s = time.process_time() - t0
        setattr(call_io_scope, "read_bytes", real_read)
        setattr(subprocess.Popen, "__init__", real_init)
    return {
        "process_s": round(process_s, 4),
        "spawns": counts["spawns"],
        "reads": counts["reads"],
        "unread": unread,
        "paths": len(out[0]),
    }


def _index_unread(root: Path, run_id: str) -> bool:
    """The run's own-delta index `unread` flag; true when the index module does not exist yet or cannot be read."""
    try:
        from coordinator_core.ops.dispatch_emit import own_delta_index
        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

        return bool(own_delta_index.read(record_dir(root, run_id)).unread)
    except Exception:  # noqa: BLE001 -- an unreadable index is reported unread, never fast
        return True


def measure(root: Path, run_id: str, repeat: int) -> dict:
    """Spawn `repeat` fresh children and return the summary JSON dict."""
    children = []
    for _ in range(repeat):
        proc = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), _CHILD_FLAG, "--repo-root", str(root), "--run-id", run_id],
            capture_output=True,
            text=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode != 0:
            raise RuntimeError(f"child failed ({proc.returncode}): {proc.stderr.strip()[-500:]}")
        children.append(json.loads(proc.stdout.strip().splitlines()[-1]))
    return summarize(run_id, children)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--repo-root", default=".")
    ap.add_argument("--run-id", default=None)
    ap.add_argument("--repeat", type=int, default=DEFAULT_REPEAT)
    ap.add_argument("--enforce-bar", action="store_true")
    ap.add_argument(_CHILD_FLAG, dest="child", action="store_true", help=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    root = Path(args.repo_root).resolve()
    if args.child:
        print(json.dumps(_run_child(str(root), args.run_id)))
        return 0
    run_id = args.run_id or newest_halted_run(root)
    if not run_id:
        print(json.dumps({"error": "no halted warp run with a manifest; pass --run-id"}))
        return 1
    result = measure(root, run_id, args.repeat)
    print(json.dumps(result))
    if args.enforce_bar and (result["unread"] or result["max_process_s"] is None or result["max_process_s"] >= BAR_S):
        return 2
    return 0


if __name__ == "__main__":
    # The child inherits the declaration, and must import coordinator_core from its target root first.
    if _CHILD_FLAG not in sys.argv:
        sys.path.append(str(Path(__file__).resolve().parents[2]))
        from coordinator_core.benchmarks import declare_benchmark_origin

        declare_benchmark_origin()
    sys.exit(main())
