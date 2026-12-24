"""Where a run's records live, and the names of the files that say so.

Split from `ask_contract`, which re-exports every name here, so a caller that only locates a record does not load
that module: the status line does so on each draw.

invariant: this module imports nothing heavier than `_path_guard`, `record_homes` and `route_preference`.
"""

from __future__ import annotations

import functools
import os
from pathlib import Path
from typing import Optional

from coordinator_core.ops._path_guard import contained_path, safe_id
from coordinator_core.ops.dispatch_emit.route_preference import ROUTE_PREFERENCE_FILE
from coordinator_core.session.record_homes import home_dir

RUN_DIR_ROOT = "scratch/warp"
RECORD_DIR_ROOT = Path(home_dir(".", "warp")).as_posix()
#: Engine-written beside the run's briefs: the ask as submitted (raw asks), and the PM's verbatim
#: intent every executor brief carries and every reviewer, judge and docs prompt reads first.
ASK_TEXT_FILE = "ask.md"
PM_INTENT_FILE = "pm-intent.md"
#: A relayed ask (an EM's relay, not the PM's words) lives here and never in `ask.md`, so `ask.md`
#: holds PM words or does not exist.
RELAYED_ASK_FILE = "relayed-ask.md"
#: The run's progress record, beside `run-baton.json`: `session_id`, `started_at`, `stage`,
#: `last_activity_at` and (once staged) `steps_planned`.
RUN_STAGE_FILE = "run-stage.json"
#: Additive progress label on the run-stage record; `stage` stays the frozen `RUN_STAGES` enum.
PHASE_FIELD = "phase"
MEASURED_REV_RECORD = "measured-rev.json"
SPINE_SUFFIX = ".spine.md"
#: Fixed record names a run's record directory holds, plus any `*SPINE_SUFFIX` file.
RUN_RECORD_FILES = (
    "revisions.jsonl",
    "run.json",
    "requirements.md",
    "manifest.json",
    ASK_TEXT_FILE,
    PM_INTENT_FILE,
    RELAYED_ASK_FILE,
    ROUTE_PREFERENCE_FILE,
)


@functools.lru_cache(maxsize=256)
def _resolved_base(base: str) -> Optional[Path]:
    try:
        return Path(base).resolve()
    except OSError:
        return None


def _maybe_junction(path: Path) -> bool:
    """True for a junction. Before Python 3.12 nothing in `os.path` can tell, so Windows answers True and takes the full resolve."""
    isjunction = getattr(os.path, "isjunction", None)
    return os.name == "nt" if isjunction is None else isjunction(path)


def _contained_child(base: Path, segment: str) -> Optional[Path]:
    """`contained_path(base / segment, [base])` for a `safe_id` segment, with `base` resolved once per process: a plain
    child of a resolved base is contained by construction, so only a link at the child takes the full resolve.
    invariant: Windows realpath costs ~1.3ms a call; two per record dir held the idle tick over its budget."""
    resolved = _resolved_base(os.fspath(base)) if base.is_absolute() else None
    if resolved is None:
        return contained_path(base / segment, [base])
    child = resolved / segment
    try:
        if child.is_symlink() or _maybe_junction(child):
            return contained_path(base / segment, [base])
    except OSError:
        return None
    return child


def _record_dir(repo_root: Path, run_id: str, *, state_present: bool = False) -> Path:
    """`ask_contract.record_dir` without its per-call memo; raises ValueError on an unsafe run id or an escape.
    `state_present`: the caller has seen the state directory, so its stat is skipped."""
    if not isinstance(run_id, str) or not safe_id(run_id):
        raise ValueError(f"run_id {run_id!r} is not a single safe path segment")
    root = Path(repo_root)
    state = _contained_child(root / RECORD_DIR_ROOT, run_id)
    if state is None:
        raise ValueError(f"record dir for {run_id!r} escapes {RECORD_DIR_ROOT}")
    # A measurement can create the state directory while the active run still lives in scratch.
    if (state_present or state.is_dir()) and (not (state / MEASURED_REV_RECORD).is_file()
                           or any((state / name).is_file() for name in RUN_RECORD_FILES)):
        return state
    scratch = _contained_child(root / RUN_DIR_ROOT, run_id)
    if scratch is not None and scratch.is_dir():
        if any((scratch / name).is_file() for name in RUN_RECORD_FILES) or any(
            child.name.endswith(SPINE_SUFFIX) for child in scratch.iterdir()
        ):
            return scratch
    return state
