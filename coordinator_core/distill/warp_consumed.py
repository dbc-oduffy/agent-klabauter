"""coordinator_core.distill.warp_consumed — classify each state/warp run directory as consumed,
not-terminal or not-consumed, and name the runs distill has read.

A run is terminal when its directory holds ``run-outcome.json``, or when its tracked outcome
(``state/run-evidence/<run>/outcome.json``) says landed, closed or abandoned and the directory holds
no parked-work marker. It is consumed when a distillation-log row (DistillLogRow) names the run
directory or a path under it. Filesystem reads only; no git spawn, no writes.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Iterable, Literal

from coordinator_core.distill._common import DistillLogRow, parse_distillation_log
from coordinator_core.ops.dispatch_emit.ask_contract import RUN_OUTCOME_FILE
from coordinator_core.ops.state_commit_policy import PERMANENT_RUN_FILES
from coordinator_core.session.record_homes import home_dir, home_rel

RunClass = Literal["consumed", "not-terminal", "not-consumed"]

CANONICAL_LOG_RELPATH = "state/distillation-log.md"
CONSUMING_DISPOSITIONS = frozenset({"DISTILLED", "PROMOTE", "EPHEMERAL"})
_ENDED_STATES = frozenset({"landed", "closed", "abandoned"})
_HELD_MARKERS = ("kept.json", "withheld-own-delta.json")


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


def read_log_rows(repo_root: str | Path) -> list[DistillLogRow] | None:
    """Canonical-log rows; [] when the log does not exist; None when it exists but is unreadable."""
    try:
        text = (Path(repo_root) / CANONICAL_LOG_RELPATH).read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    except (OSError, UnicodeDecodeError):
        return None
    return parse_distillation_log(text)


def distill_read_runs(repo_root: str | Path) -> set[str] | None:
    """Run names distill has read: those on a consuming row of the canonical log. A missing log is
    the empty set; None means the log is unreadable and the caller must delete nothing."""
    rows = read_log_rows(repo_root)
    if rows is None:
        return None
    return consumed_run_names(r for r in rows if r.disposition in CONSUMING_DISPOSITIONS)


def removal_targets(run_dir: str | Path) -> list[Path]:
    """What a deletion leg may remove for this run: the whole dir, or, when it holds a permanent
    file, every other top-level entry. Empty when only permanent files remain or it is unreadable."""
    try:
        with os.scandir(run_dir) as it:
            entries = list(it)
    except OSError:
        return []
    if not any(e.name in PERMANENT_RUN_FILES for e in entries):
        return [Path(run_dir)]
    return sorted(Path(e.path) for e in entries if e.name not in PERMANENT_RUN_FILES)


def _is_terminal(repo_root: str, run_dir: str, run_id: str) -> bool:
    if os.path.isfile(os.path.join(run_dir, RUN_OUTCOME_FILE)):
        return True
    if any(os.path.isfile(os.path.join(run_dir, marker)) for marker in _HELD_MARKERS):
        return False
    from coordinator_core.ops.dispatch_emit.run_artifacts import read_tracked_outcome

    state = read_tracked_outcome(Path(repo_root), run_id).get("state")
    return isinstance(state, str) and state in _ENDED_STATES


def classify_runs(repo_root: str, log_rows: Iterable[DistillLogRow]) -> dict[str, RunClass]:
    """Classify every run directory under the warp home.

    ``not-terminal`` wins over consumption: a live run is never cleanable even if a log row names
    it. A missing warp home yields an empty dict.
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
        if not _is_terminal(repo_root, entry.path, entry.name):
            result[entry.name] = "not-terminal"
        elif entry.name in consumed:
            result[entry.name] = "consumed"
        else:
            result[entry.name] = "not-consumed"
    return result
