"""Replay the halted d85f09 landing's reach claims through `reach_gate` inside a land scope on this repo.

Prints `REACH-JUDGE-LAND ms=<min process ms> wall=<s> spawns=<n>` (min of SAMPLES, process time never
wall clock), one `SPAWN argv=...` line per spawned child, and the judge leg's `leg_receipt` row
(including `child_cpu_ms`, which `process_time` excludes). The replay inputs are frozen below so a
later HEAD that moves or deletes those paths does not change what is measured.

Run: python coordinator_core/benchmarks/reach_judge_land_measure.py
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from coordinator_core.ops.dispatch_emit import land_deadline  # noqa: E402
from coordinator_core.ops.dispatch_emit.reach_claims import reach_gate  # noqa: E402

SAMPLES = 5
BOUND_MS = 100.0
SPAWN_CEILING = 1
JUDGE_LEG = "reach_claims_tree.judge_reach_claims"

# Frozen from docs/delivery/2026-12/warp-2026-12-12-c99a34-1-adopt-predecessor-no-kept-receipt-20261213T000925-bc52f9.md
# (the note text carrying the claims) and the run's manifest.json writes (the landing paths).
NOTE_TEXT = (
    "# Delivery: adopt predecessor work from the halted/manifest record\n\n"
    "Dispatch chain: `_handler` reaches `adopt_predecessor_work`; "
    "`adopt_predecessor_work` reaches `_credit_manifest`; "
    "`adopt_predecessor_work` reaches `_record_adoption`.\n"
)
LANDING_PATHS = (
    "coordinator_core/ops/dispatch_emit/adopt_predecessor_work.py",
    "coordinator_core/ops/dispatch_emit/tests/test_adopt_predecessor_work.py",
)
DELETED_PATHS: tuple = ()
WITHHELD_PATHS: tuple = ()


def measure(root: Path = REPO_ROOT, samples: int = SAMPLES) -> dict:
    """Min process ms, wall seconds, max spawn count, spawn argvs, verdict reply and judge leg receipt
    of `reach_gate` over the frozen landing, each sample inside a fresh `land_deadline.scope()`."""
    argvs: list = []
    real_popen = subprocess.Popen

    class _Counting(real_popen):
        def __init__(self, *a, **k) -> None:
            argvs.append(a[0] if a else k.get("args"))
            super().__init__(*a, **k)

    best_ms, best_wall, max_spawns = float("inf"), 0.0, 0
    reply, receipt, sample_argvs = {}, {}, []
    subprocess.Popen = _Counting  # ty: ignore[invalid-assignment]
    try:
        for _ in range(samples):
            argvs.clear()
            with land_deadline.scope():
                t0, w0 = time.process_time(), time.perf_counter()
                refusal, reply = reach_gate(
                    root, NOTE_TEXT, landing_paths=list(LANDING_PATHS),
                    deleted_paths=list(DELETED_PATHS), withheld_paths=list(WITHHELD_PATHS),
                )
                ms, wall = (time.process_time() - t0) * 1000, time.perf_counter() - w0
                legs = land_deadline.leg_receipt()
            if ms < best_ms:
                best_ms, best_wall = ms, wall
                receipt = next((r for r in legs if r["leg"] == JUDGE_LEG), {})
            if len(argvs) >= max_spawns:
                max_spawns, sample_argvs = len(argvs), list(argvs)
    finally:
        subprocess.Popen = real_popen
    return {
        "ms": best_ms, "wall": best_wall, "spawns": max_spawns, "argvs": sample_argvs,
        "reply": reply, "refusal": refusal, "judge_leg": receipt,
    }


def main() -> int:
    m = measure()
    print(f"REACH-JUDGE-LAND ms={m['ms']:.1f} wall={m['wall']:.2f} spawns={m['spawns']}")
    for argv in m["argvs"]:
        print(f"SPAWN argv={argv}")
    print(f"JUDGE-LEG {json.dumps(m['judge_leg'], sort_keys=True)}")
    print(f"REPLY {json.dumps(m['reply'], sort_keys=True)}")
    return 0 if m["ms"] < BOUND_MS and m["spawns"] <= SPAWN_CEILING else 1


if __name__ == "__main__":
    from coordinator_core.benchmarks import declare_benchmark_origin

    declare_benchmark_origin()
    sys.exit(main())
