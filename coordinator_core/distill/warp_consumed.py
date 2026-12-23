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
from coordinator_core.distill.log_store import CANONICAL_LOG_RELPATH, SHARD_DIR_RELPATH, parse_shard_name, read_log_text
from coordinator_core.git.git_dir import resolve_git_common_dir
from coordinator_core.git.git_objects import read_object
from coordinator_core.git.git_state import _parse_tree_entries, head_sha
from coordinator_core.git.rollback_check import _blob_at_commit
from coordinator_core.ops.dispatch_emit.ask_contract import RUN_OUTCOME_FILE
from coordinator_core.ops.state_commit_policy import PERMANENT_RUN_FILES
from coordinator_core.session.record_homes import home_dir, home_rel

RunClass = Literal["consumed", "not-terminal", "not-consumed"]

CONSUMING_DISPOSITIONS = frozenset({"DISTILLED", "PROMOTE", "EPHEMERAL"})
_ENDED_STATES = frozenset({"landed", "closed", "abandoned"})
_HELD_MARKERS = ("kept.json", "withheld-own-delta.json")


def _run_and_rest(path: str) -> tuple[str, str]:
    path = path.strip().replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    prefix = home_rel("warp") + "/"
    if not path.startswith(prefix):
        return "", ""
    run, _, rest = path[len(prefix):].partition("/")
    return run, rest


def held_run_names(log_rows: Iterable[DistillLogRow]) -> set[str]:
    """Runs with a PRESERVE row anywhere under them."""
    return {_run_and_rest(r.path)[0] for r in log_rows if r.disposition == "PRESERVE"} - {""}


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


def _committed_log_text(common: Path, commit: str) -> str | None:
    """The log's old file and shards as ``commit`` holds them, in append order; None when it holds
    neither. Raises OSError when a named object is unreadable."""
    def blob(sha: str) -> bytes:
        found = read_object(common, sha)
        if found is None:
            raise OSError(f"unreadable object {sha}")
        return found[1]

    old = _blob_at_commit(common, commit, CANONICAL_LOG_RELPATH)
    shards = _blob_at_commit(common, commit, SHARD_DIR_RELPATH)
    if old is None or shards is None:
        raise OSError(f"unreadable tree at {commit}")
    parts = [blob(old)] if isinstance(old, str) else []
    if isinstance(shards, str):
        entries = _parse_tree_entries(blob(shards))
        if entries is None:
            raise OSError(f"unreadable {SHARD_DIR_RELPATH} at {commit}")
        names = sorted(
            (n for n in entries if n.endswith(".md")), key=lambda n: (parse_shard_name(n) or ("", 0), n)
        )
        parts += [blob(entries[n][1]) for n in names]
    return "\n".join(p.decode("utf-8") for p in parts) if parts else None


def read_committed_log_rows(repo_root: str | Path, commit: str | None = None) -> list[DistillLogRow] | None:
    """Canonical-log rows, shards included, as committed at ``commit`` (default HEAD); [] when that
    commit has no log; None when unreadable. A directory that is no git repo reads the files on disk."""
    root = Path(repo_root)
    if not (root / ".git").exists():
        return read_log_rows(root)
    try:
        commit = commit or head_sha(root)
        if commit is None:
            return []
        text = _committed_log_text(resolve_git_common_dir(root), commit)
        return [] if text is None else parse_distillation_log(text)
    except (OSError, ValueError):
        return None


def read_log_rows(repo_root: str | Path) -> list[DistillLogRow] | None:
    """Canonical-log rows, shards included; [] when no log file exists; None when any is unreadable."""
    try:
        text = read_log_text(Path(repo_root) / CANONICAL_LOG_RELPATH)
    except (OSError, UnicodeDecodeError):
        return None
    return [] if text is None else parse_distillation_log(text)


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
