"""coordinator_core.distill.warp_consumed — classify each state/warp run directory as consumed,
not-terminal or not-consumed.

A run is terminal when its directory holds ``run-outcome.json``. It is consumed when a
distillation-log row (DistillLogRow) names the run directory or a path under it. Pure
filesystem read plus the supplied log rows; no git spawn, no writes.
"""

from __future__ import annotations

import os
from typing import Iterable, Literal

from coordinator_core.distill._common import DistillLogRow
from coordinator_core.ops.dispatch_emit.ask_contract import RUN_OUTCOME_FILE
from coordinator_core.session.record_homes import home_dir, home_rel

RunClass = Literal["consumed", "not-terminal", "not-consumed"]


def consumed_run_names(log_rows: Iterable[DistillLogRow]) -> set[str]:
    """Run directory names that a log row path equals or sits under (`state/warp/<run>[/...]`)."""
    prefix = home_rel("warp") + "/"
    names: set[str] = set()
    for row in log_rows:
        path = row.path.strip().replace("\\", "/")
        while path.startswith("./"):
            path = path[2:]
        if not path.startswith(prefix):
            continue
        run = path[len(prefix):].split("/", 1)[0]
        if run:
            names.add(run)
    return names


def classify_runs(repo_root: str, log_rows: Iterable[DistillLogRow]) -> dict[str, RunClass]:
    """Classify every run directory under the warp home.

    ``not-terminal`` (no run-outcome.json) wins over consumption: a live run is never
    cleanable even if a log row names it. A missing warp home yields an empty dict.
    """
    warp_root = home_dir(repo_root, "warp")
    consumed = consumed_run_names(log_rows)
    result: dict[str, RunClass] = {}
    try:
        entries = sorted(os.scandir(warp_root), key=lambda e: e.name)
    except FileNotFoundError:
        return result
    for entry in entries:
        if not entry.is_dir(follow_symlinks=False):
            continue
        if not os.path.isfile(os.path.join(entry.path, RUN_OUTCOME_FILE)):
            result[entry.name] = "not-terminal"
        elif entry.name in consumed:
            result[entry.name] = "consumed"
        else:
            result[entry.name] = "not-consumed"
    return result
