"""Close answered `abandoned_at_minted` halt markers; leave an unresumed one open as a pause.

A run the stale-minted reaper halted `abandoned_at_minted` was a shell (nothing withheld). `close_abandoned` rewrites its marker `closed` through `halted_run.mark_closed` only once a run continued it (a `resumed_from` descendant record exists, so the halt was answered), and never while the run or a descendant is active (`run_activity_epoch`) or a run whose Workflow started still holds a live run token. An unresumed marker stays `halted`, so `halt_pauses.open_pauses` lists it with its resume command.
Stat and marker reads only: no git, no subprocess. At most `limit` markers are closed per call, and the marker scan and the resume scan both stop at `SCAN_BUDGET_SECONDS`.

`python -m coordinator_core.ops.dispatch_emit.abandoned_minted_close --root <repo>` closes one bounded batch.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Collection, Optional, Sequence

from coordinator_core.ops._path_guard import safe_id
from coordinator_core.ops.dispatch_emit import halted_run, run_hold, run_token
from coordinator_core.ops.dispatch_emit.ask_contract import (
    PLAN_STARTED_FIELD,
    RECORD_DIR_ROOT,
    RUN_DIR_ROOT,
    read_run_stage,
    record_dir,
)
from coordinator_core.ops.fleet._common import main_worktree_root
from coordinator_core.ops.warp_run_deliverable import (
    ABANDONED_AT_MINTED,
    MINTED_STALE_SECONDS,
    retry_pending,
    run_activity_epoch,
)

CLOSE_REASON = "abandoned_at_minted: shell run with nothing withheld, resumed by a later run and no live descendant; closed"
DEFAULT_LIMIT = 8
SCAN_BUDGET_SECONDS = 0.2


def _resumed_parents(wt: Path, deadline: float) -> frozenset:
    """Run ids some run record names in `resumed_from`: the halts a resume has answered.
    Stops at `deadline` (`time.process_time()`); a partial set only leaves markers open."""
    parents: set = set()
    for base in (RECORD_DIR_ROOT, RUN_DIR_ROOT):
        try:
            names = [e.name for e in os.scandir(wt / base) if e.is_dir()]
        except OSError:
            continue
        for name in names:
            if time.process_time() > deadline:
                return frozenset(parents)
            try:
                data = json.loads((wt / base / name / "run.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            prev = data.get("resumed_from") if isinstance(data, dict) else None
            if isinstance(prev, str):
                parents.add(prev)
    return frozenset(parents)


def _closable(wt: Path, run_id: str, marker: dict, now: float) -> bool:
    """A halted `abandoned_at_minted` marker (the caller filtered on both) with no `held.json` (a hold is
    not a death verdict), no pending abandon retry (`retry_pending`), nothing withheld, no
    live token when its Workflow started (`plan_started_at`; a token is minted before the Workflow and
    says nothing of a never-started mint) and no activity within `MINTED_STALE_SECONDS`."""
    if halted_run._withheld_of(marker) or run_hold.read_hold(record_dir(wt, run_id)) is not None:
        return False
    if retry_pending(wt, run_id):
        return False
    stage = read_run_stage(wt, run_id) or {}
    if stage.get(PLAN_STARTED_FIELD) and run_token.is_live(wt, run_id):
        return False
    seen = run_activity_epoch(wt, run_id, now, own=False)
    return seen is None or now - seen > MINTED_STALE_SECONDS


def close_abandoned(
    root: Any, now: Optional[float] = None, limit: int = DEFAULT_LIMIT, skip: Collection[str] = (),
) -> list[str]:
    """Close up to `limit` dead, resumed `abandoned_at_minted` markers (oldest run id first); returns the closed run ids.
    A marker no run resumed stays `halted` (an open pause), however old.
    Only closes count against `limit`; a kept (not closable) marker is bounded by `SCAN_BUDGET_SECONDS` instead,
    so unclosable markers at the oldest end never starve the closable ones behind them.
    Run ids in `skip` are never touched (the caller just halted them). Also wakes the parked stages whose
    blockers already ended with no wake call (`run_token.sweep_terminal_waiters`)."""
    wt = main_worktree_root(Path(root))
    run_token.sweep_terminal_waiters(wt)
    current = time.time() if now is None else now
    deadline = time.process_time() + SCAN_BUDGET_SECONDS
    at = datetime.fromtimestamp(current, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        names = sorted(e.name for e in os.scandir(wt / RECORD_DIR_ROOT) if e.is_dir())
    except OSError:
        return []
    closed: list[str] = []
    resumed: Optional[frozenset] = None
    for name in names:
        if len(closed) >= limit or time.process_time() > deadline:
            break
        if name in skip or not safe_id(name):
            continue
        rdir = record_dir(wt, name)
        marker = halted_run._read(rdir)
        if marker is None or marker.get("halted") != ABANDONED_AT_MINTED or marker.get("status") != "halted":
            continue
        if resumed is None:
            resumed = _resumed_parents(wt, deadline)
        if name in resumed and _closable(wt, name, marker, current) and halted_run.mark_closed(rdir, CLOSE_REASON, at):
            closed.append(name)
    if closed:
        from coordinator_core.ops.dispatch_emit.run_record_set import commit_run_records

        got = commit_run_records(wt, closed, f"warp: record closed abandoned runs {', '.join(closed)}")
        if got.get("error"):
            print(f"abandoned_minted_close: record commit failed: {got['error']}", file=sys.stderr)
    return closed


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="abandoned_minted_close", description=__doc__.splitlines()[0])
    parser.add_argument("--root", default=".", help="repo root (default: the working directory)")
    parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT)
    args = parser.parse_args(argv)
    closed = close_abandoned(Path(args.root).resolve(), limit=args.limit)
    print(json.dumps({"closed": closed}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
