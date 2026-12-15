"""coordinator_core.ops.state_run_prune -- prune aged, uncommitted `state/warp/<run_id>/` run dirs.

One leg of `retention_run`; `census` counts what is left. A run dir is eligible only when its newest file is older than
`STATE_RUN_RETENTION_SECONDS` (or, for a terminal run's scratch, `TERMINAL_THIN_SECONDS`), the run is ended (terminal per `run_terminality`, or absent from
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

STATE_RUN_PRUNE_MAX_DIRS = 2000
MAX_FILES_PER_RUN = 50000
BUDGET_SECONDS = 30.0
TERMINAL_THIN_SECONDS = 86400
#: Top-level files a thinned terminal run keeps (with `CROSS_BOX_RECORD_FILES` and the keep markers).
THIN_KEEP_FILES = frozenset({
    "run.json", "requirements.md", "pm-intent.md", "ask.md", "relayed-ask.md",
    "halted.json", "landed.json", "run-outcome.json", "kept.json", "withheld-own-delta.json",
})
#: Top-level name prefixes a thinned run also keeps; the `state/warp` ignore block re-includes `halted*` and `landed*`.
THIN_KEEP_PREFIXES = ("halted", "landed")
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


def _doomed(
    run_dir: Path, rel_prefix: str, files: list, tracked: frozenset, keep: frozenset, keep_prefixes: tuple = ()
) -> list:
    """Untracked files of a run that are not top-level `keep` names or `keep_prefixes` matches."""
    out = []
    for path in files:
        if path.parent == run_dir and (path.name in keep or (keep_prefixes and path.name.startswith(keep_prefixes))):
            continue
        if f"{rel_prefix}/{path.relative_to(run_dir).as_posix()}" in tracked:
            continue
        out.append(path)
    return out


def census(repo_root) -> dict:
    """`{repo_root, runs, untracked_files, untracked_bytes}` for the untracked files under `state/warp/`.

    One `git ls-files`, then a symlink-skipping `os.scandir` walk. Never raises; an answer git or the
    disk could not give adds an `error` key and leaves the counts it could not take at zero."""
    out: dict = {"repo_root": str(repo_root), "runs": 0, "untracked_files": 0, "untracked_bytes": 0}
    try:
        from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

        root = Path(repo_root)
        base = root / RECORD_DIR_ROOT
        if not base.is_dir():
            return out
        tracked = _tracked(root, RECORD_DIR_ROOT)
        if tracked is None:
            out["error"] = "git ls-files failed"
            return out
        pending = [base]
        while pending:
            cur = pending.pop()
            try:
                with os.scandir(cur) as it:
                    for entry in it:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            if cur == base:
                                out["runs"] += 1
                            pending.append(Path(entry.path))
                        elif entry.is_file(follow_symlinks=False):
                            rel = Path(entry.path).relative_to(root).as_posix()
                            if rel not in tracked:
                                out["untracked_files"] += 1
                                out["untracked_bytes"] += entry.stat(follow_symlinks=False).st_size
            except OSError:
                out["error"] = "unreadable directory"
    except Exception as exc:  # noqa: BLE001 -- a census never fails loud
        out["error"] = repr(exc)
    return out


def prune(
    repo_root,
    now: "Optional[float]" = None,
    apply: bool = True,
    max_dirs: "Optional[int]" = None,
    budget_seconds: "Optional[float]" = None,
) -> dict:
    """Delete untracked files of ended run dirs; returns `{"files": n, "runs": m}`.

    An ended run idle past `STATE_RUN_RETENTION_SECONDS` loses every untracked file but the
    cross-box records; an ended run (terminal, or absent from the live index) idle past `TERMINAL_THIN_SECONDS` loses its untracked scratch
    and keeps `THIN_KEEP_FILES`. `max_dirs` and `budget_seconds` default to the detached-leg
    drain bounds; a caller on a latency-sensitive path passes smaller ones. `budget_seconds` bounds
    the scan phase and the delete phase each, so one pass can take up to twice it.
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
        thin_cutoff = now - TERMINAL_THIN_SECONDS
        keep_full = frozenset(CROSS_BOX_RECORD_FILES)
        keep_thin = keep_full | THIN_KEEP_FILES
        dir_cap = STATE_RUN_PRUNE_MAX_DIRS if max_dirs is None else max_dirs
        budget = BUDGET_SECONDS if budget_seconds is None else budget_seconds
        record_root = RECORD_DIR_ROOT
        names = _candidates(root, record_root)
        if not names:
            return result
        tracked = _tracked(root, record_root)
        if tracked is None:
            return result
        starts = _live_starts(root)
        floor = _floor(root, record_root, starts) if starts else float("inf")
        deadline = time.monotonic() + budget
        scanned = 0
        eligible = []
        for name in names:
            if scanned >= dir_cap or time.monotonic() > deadline:
                break
            run_dir = root / record_root / name
            if any(os.path.lexists(run_dir / keep) for keep in _KEEP_MARKERS):
                continue
            files, dirs, newest = _walk(run_dir)
            if not files or newest >= thin_cutoff:
                scanned += 1
                continue
            full = newest < cutoff
            if not _ended(root, record_root, name, newest, starts, floor):
                scanned += 1
                continue
            doomed = _doomed(
                run_dir, f"{record_root}/{name}", files, tracked,
                keep_full if full else keep_thin, () if full else THIN_KEEP_PREFIXES,
            )
            if not doomed:
                continue
            scanned += 1
            eligible.append((name, run_dir, doomed, dirs, cutoff if full else thin_cutoff))
        if not eligible:
            return result
        cited = _cited(root, frozenset(item[0] for item in eligible))
        if cited is None:
            return result
        unharvested = _unharvested(root)
        if unharvested is None:
            return result
        delete_deadline = time.monotonic() + budget
        for name, run_dir, doomed, dirs, run_cutoff in eligible:
            if name in cited or name in unharvested:
                continue
            if time.monotonic() > delete_deadline:
                break
            removed = 0
            for path in doomed:
                try:
                    if os.lstat(path).st_mtime >= run_cutoff:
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
