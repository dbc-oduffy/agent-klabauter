"""coordinator_core.ops.state_run_prune -- prune aged, uncommitted `state/warp/<run_id>/` run dirs.

One leg of `retention_run`. A run dir is eligible only when its newest file is older than
`STATE_RUN_RETENTION_SECONDS`, the run is ended (terminal per `run_terminality`, or absent from
the `live_run_index` and older than every live run), and it holds no `kept.json` or `withheld-own-delta.json` (the em_rule hand land reads it), and no
ledger, doc or handoff cites its id (`cruft_sweep._cited_warp_run_ids`). A run
`distill.warp_consumed.classify_runs` reports not-consumed stays, and an unreadable distillation log keeps every run.
Only files git does not track are deleted (one `git ls-files` per pass); untracked
cross-box records (`CROSS_BOX_RECORD_FILES`) stay for the backfill to commit. Any read error keeps
the file. Symlinks are never followed. Never raises.
"""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Optional

GENERATES = []

STATE_RUN_PRUNE_MAX_DIRS = 40
MAX_FILES_PER_RUN = 50000
BUDGET_SECONDS = 0.4
CITATION_SCAN_SECONDS = 5.0
LS_FILES_TIMEOUT_S = 60.0
DISTILLATION_LOG_RELPATH = "state/distillation-log.md"
KEPT_NAME = "kept.json"
WITHHELD_OWN_DELTA_NAME = "withheld-own-delta.json"
_KEEP_MARKERS = (KEPT_NAME, WITHHELD_OWN_DELTA_NAME)


def _tracked(root: Path, prefix: str) -> "Optional[frozenset]":
    """Repo-relative tracked paths under `prefix`; None when git cannot answer (everything is kept)."""
    from coordinator_core.git.run import run_git

    proc = run_git(
        ["-C", str(root), "--no-optional-locks", "ls-files", "-z", "--", prefix],
        binary=True,
        timeout=LS_FILES_TIMEOUT_S,
    )
    if proc.returncode != 0:
        return None
    return frozenset(
        raw.decode("utf-8", "surrogateescape") for raw in proc.stdout_bytes.split(b"\0") if raw
    )


def _walk(run_dir: Path) -> "tuple[list, list, float]":
    """`(files, dirs, newest_mtime)` below `run_dir` (symlinks skipped); `([], [], inf)` when the walk fails or is too big."""
    files: list = []
    dirs: list = []
    newest = 0.0
    pending = [run_dir]
    while pending:
        cur = pending.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    if entry.is_symlink():
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        dirs.append(Path(entry.path))
                        pending.append(Path(entry.path))
                    elif entry.is_file(follow_symlinks=False):
                        files.append(Path(entry.path))
                        newest = max(newest, entry.stat(follow_symlinks=False).st_mtime)
                        if len(files) > MAX_FILES_PER_RUN:
                            return [], [], float("inf")
        except OSError:
            return [], [], float("inf")
    return files, dirs, newest


def _terminal(root: Path, record_root: str, run_id: str) -> bool:
    from coordinator_core.ops.dispatch_emit import run_terminality

    return bool(run_terminality._handler({"run_dir": f"{record_root}/{run_id}"}, repo_root=root).get("terminal"))


def _live_starts(root: Path) -> dict:
    """run_id -> minted_at (None when unknown) for every indexed run."""
    from coordinator_core.ops.dispatch_emit import live_run_index

    path = live_run_index.index_path(root)
    runs = live_run_index._load(root, path) if path is not None else {}
    return {rid: (e.get("minted_at") if isinstance(e, dict) else None) for rid, e in runs.items()}


def _floor(root: Path, record_root: str, starts: dict) -> float:
    """The oldest non-terminal indexed run's start; `inf` when none has a known start."""
    stamps = [
        s for rid, s in starts.items()
        if isinstance(s, (int, float)) and not isinstance(s, bool) and not _terminal(root, record_root, rid)
    ]
    return min(stamps) if stamps else float("inf")


def _ended(root: Path, record_root: str, run_id: str, newest: float, starts: dict, floor: float) -> bool:
    if _terminal(root, record_root, run_id):
        return True
    if run_id in starts:
        return False
    return newest < floor


def _cited(root: Path, names: frozenset) -> "Optional[set]":
    """Run ids from `names` cited by a ledger, doc or handoff (the `sweep_warp_runs` filter); None keeps everything."""
    from coordinator_core.ops import cruft_sweep

    return cruft_sweep._cited_warp_run_ids(root, names, cruft_sweep._Watchdog(ceiling_secs=CITATION_SCAN_SECONDS))


def _unharvested(root: Path) -> "Optional[set]":
    """Run names `classify_runs` reports not-consumed (terminal, no distillation-log row); None when the log is unreadable."""
    from coordinator_core.distill._common import parse_distillation_log
    from coordinator_core.distill.warp_consumed import classify_runs

    log = root / DISTILLATION_LOG_RELPATH
    try:
        rows = parse_distillation_log(log.read_text(encoding="utf-8")) if log.exists() else []
    except Exception:  # noqa: BLE001 -- an unreadable log keeps every run
        return None
    return {name for name, kind in classify_runs(str(root), rows).items() if kind == "not-consumed"}


def _candidates(root: Path, record_root: str) -> list:
    """Run-dir names under the record root, least recently touched first (an ordering hint only)."""
    from coordinator_core.ops._path_guard import safe_id

    out = []
    try:
        with os.scandir(root / record_root) as it:
            for e in it:
                if e.is_dir(follow_symlinks=False) and safe_id(e.name):
                    out.append((e.stat(follow_symlinks=False).st_mtime, e.name))
    except OSError:
        return []
    return [name for _m, name in sorted(out)]


def prune(repo_root, now: "Optional[float]" = None, apply: bool = True) -> dict:
    """Delete untracked files of aged ended run dirs; returns `{"files": n, "runs": m}`.

    With `apply=False` nothing is deleted and the counts are what would go."""
    result = {"files": 0, "runs": 0}
    try:
        from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
        from coordinator_core.ops.state_commit_policy import (
            CROSS_BOX_RECORD_FILES,
            STATE_RUN_RETENTION_SECONDS,
        )

        root = Path(repo_root)
        now = time.time() if now is None else now
        cutoff = now - STATE_RUN_RETENTION_SECONDS
        record_root = RECORD_DIR_ROOT
        names = _candidates(root, record_root)
        if not names:
            return result
        tracked = _tracked(root, record_root)
        if tracked is None:
            return result
        starts = _live_starts(root)
        floor = _floor(root, record_root, starts) if starts else float("inf")
        deadline = time.monotonic() + BUDGET_SECONDS
        scanned = 0
        eligible = []
        for name in names:
            if scanned >= STATE_RUN_PRUNE_MAX_DIRS or time.monotonic() > deadline:
                break
            run_dir = root / record_root / name
            if any(os.path.lexists(run_dir / keep) for keep in _KEEP_MARKERS):
                continue
            scanned += 1
            files, dirs, newest = _walk(run_dir)
            if not files or newest >= cutoff:
                continue
            if not _ended(root, record_root, name, newest, starts, floor):
                continue
            eligible.append((name, run_dir, files, dirs))
        if not eligible:
            return result
        cited = _cited(root, frozenset(name for name, _d, _f, _s in eligible))
        if cited is None:
            return result
        unharvested = _unharvested(root)
        if unharvested is None:
            return result
        for name, run_dir, files, dirs in eligible:
            if name in cited or name in unharvested:
                continue
            removed = 0
            for path in files:
                rel = f"{record_root}/{name}/{path.relative_to(run_dir).as_posix()}"
                if rel in tracked:
                    continue
                if path.parent == run_dir and path.name in CROSS_BOX_RECORD_FILES:
                    continue
                try:
                    if os.lstat(path).st_mtime >= cutoff:
                        continue
                    if apply:
                        os.unlink(path)
                    removed += 1
                except OSError:
                    continue
            if apply:
                for d in sorted(dirs, key=lambda p: len(p.parts), reverse=True):
                    try:
                        os.rmdir(d)
                    except OSError:
                        pass
                try:
                    os.rmdir(run_dir)
                except OSError:
                    pass
            if removed:
                result["files"] += removed
                result["runs"] += 1
    except Exception:  # noqa: BLE001 -- unattended housekeeping never fails loud
        pass
    return result
