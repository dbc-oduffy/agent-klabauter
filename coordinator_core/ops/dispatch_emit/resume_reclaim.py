"""Sweep CLI: `python -m coordinator_core.ops.dispatch_emit.resume_reclaim <root>` reclaims stale `resume.building` claims.

Walks `state/warp/*/` and `scratch/warp/*/` under `<root>`, runs `halt_resume_record.reclaim_recompose` on each run
directory that holds a claim, prints one JSON receipt per reclaim and `{"reclaimed": N}` last. Exit 0.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Optional

from coordinator_core.ops.dispatch_emit import halt_resume_record as hrr
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_DIR_ROOT


def _claimed_dirs(root: Path) -> list[Path]:
    """Run directories under the record and scratch roots that hold a `resume.building` claim, sorted."""
    found: list[Path] = []
    for base in (root / RECORD_DIR_ROOT, root / RUN_DIR_ROOT):
        try:
            children = sorted(base.iterdir())
        except OSError:
            continue
        found.extend(child for child in children if (child / hrr.BUILDING_FILE).is_file())
    return found


def sweep(root: Path, now: Optional[float] = None) -> list[dict]:
    """Reclaim every stale claim under `root`; return the receipts. Never raises."""
    stamp = time.time() if now is None else now
    receipts: list[dict] = []
    for run_dir in _claimed_dirs(root):
        receipt = hrr.reclaim_recompose(run_dir, stamp)
        if receipt is not None:
            receipts.append(receipt)
    return receipts


def main(argv: list[str]) -> int:
    """Print one receipt per reclaim, then `{"reclaimed": N}`; exit 2 on a wrong argument count, else 0."""
    if len(argv) != 1:
        print("usage: resume_reclaim.py <root>", file=sys.stderr)
        return 2
    receipts = sweep(Path(argv[0]))
    for receipt in receipts:
        print(json.dumps(receipt))
    print(json.dumps({"reclaimed": len(receipts)}))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
