"""coordinator_core.ops.state_run_prune -- prune aged, uncommitted `state/warp/<run_id>/` run dirs.

One leg of `retention_run`; `census` counts what is left. A run dir is eligible only when its newest file is older than
`TERMINAL_THIN_SECONDS`, the run is ended (terminal per `run_terminality`, or absent from
the `live_run_index` and older than every live run), and it holds no `kept.json` or `withheld-own-delta.json` (the em_rule hand land reads it), and no
ledger, doc or handoff cites its id (`cruft_sweep._cited_warp_run_ids`). Every run about to lose a file also stays
unless `run_clearable.clearable_runs` reports it clearable before the pass stops asking. Only runs in
`distill.warp_consumed.distill_read_runs` are touched, and an unreadable distillation log keeps every run.
Only files git does not track are deleted (one `git ls-files` per pass); top-level
`CROSS_BOX_RECORD_FILES` and `PERMANENT_RUN_FILES` stay on every pass. Any read error keeps
the file. Symlinks are never followed. Never raises.
"""

from __future__ import annotations

import os
import random
import time
from contextvars import ContextVar
from pathlib import Path
from typing import Optional

from coordinator_core.ops.records_off_switch import prune_held

GENERATES = []

STATE_RUN_PRUNE_MAX_DIRS = 2000
MAX_FILES_PER_RUN = 50000
BUDGET_SECONDS = 30.0
TERMINAL_THIN_SECONDS = 86400
CITATION_SCAN_SECONDS = 5.0
LS_FILES_TIMEOUT_S = 60.0
KEPT_NAME = "kept.json"
WITHHELD_OWN_DELTA_NAME = "withheld-own-delta.json"
_KEEP_MARKERS = (KEPT_NAME, WITHHELD_OWN_DELTA_NAME)
CHECK_BATCH = 64
#: `time.monotonic` value after which `_held` starts no further batch. Not a parameter of `_held`,
#: which callers may wrap by its three positional arguments.
_CHECK_DEADLINE: ContextVar = ContextVar("state_run_prune_check_deadline", default=float("inf"))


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


def _held(root: Path, record_root: str, names: list) -> set:
    """Names from `names` to keep: all but those `clearable_runs` reports clearable.

    Asks in batches of `CHECK_BATCH`, in random order so a cut-off pass does not always miss the same
    runs, and starts no batch expected to end after `_CHECK_DEADLINE`. Raises when a batch fails, so
    `prune` returns before any unlink."""
    from coordinator_core.ops.dispatch_emit.run_clearable import clearable_runs

    deadline = _CHECK_DEADLINE.get()
    order = random.sample(names, len(names))
    clear: set = set()
    last = 0.0
    for start in range(0, len(order), CHECK_BATCH):
        began = time.monotonic()
        if began + last > deadline:
            break
        verdicts = clearable_runs(root, order[start:start + CHECK_BATCH])
        clear.update(n for n, verdict in verdicts.items() if verdict.clearable)
        last = time.monotonic() - began
    return set(names) - clear


def _candidates(root: Path, record_root: str) -> list:
    """Run-dir names under the record root, in random order: kept runs stay on disk, so a fixed order
    would let them fill a bounded pass every time and starve the runs behind them."""
    from coordinator_core.ops._path_guard import safe_id

    out = []
    try:
        with os.scandir(root / record_root) as it:
            for e in it:
                if e.is_dir(follow_symlinks=False) and safe_id(e.name):
                    out.append(e.name)
    except OSError:
        return []
    return random.sample(out, len(out))


def _open_kept(root: Path):
    try:
        from coordinator_core.ops import kept_runs

        return kept_runs.open_pass(root, "state_run_prune")
    except Exception:  # noqa: BLE001 -- invariant: no reader, nothing goes
        return None


def _doomed(run_dir: Path, rel_prefix: str, files: list, tracked: frozenset, keep: frozenset) -> list:
    """Untracked files of a run that are not top-level `keep` names."""
    out = []
    for path in files:
        if path.parent == run_dir and path.name in keep:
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
    """Delete untracked files of clearable, distill-read run dirs; returns `{"files": n, "runs": m}`.

    An ended run (terminal, or absent from the live index) idle past `TERMINAL_THIN_SECONDS` and
    reported clearable loses every untracked file but the cross-box and permanent
    records. `max_dirs` and `budget_seconds` default to the detached-leg
    drain bounds; a caller on a latency-sensitive path passes smaller ones. `budget_seconds` bounds
    the scan phase, then the clearable check and delete phase together (the check gets the first half),
    so one pass can take up to twice it, plus the overrun of one check batch.
    With `apply=False` nothing is deleted and the counts are what would go. Each run folder is
    journaled before its first file goes; a non-empty journal report is merged into the result.
    A run the repo's run list holds stays; entries that match nothing are `kept_runs_unmatched`."""
    result = {"files": 0, "runs": 0}
    journal = None
    run_list = None
    try:
        from coordinator_core.distill.warp_consumed import RECORD_FILE, distill_read_runs, record_needed
        from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
        from coordinator_core.ops.state_commit_policy import (
            CROSS_BOX_RECORD_FILES,
            PERMANENT_RUN_FILES,
        )

        root = Path(repo_root)
        if prune_held(root):
            return result
        now = time.time() if now is None else now
        thin_cutoff = now - TERMINAL_THIN_SECONDS
        keep = CROSS_BOX_RECORD_FILES | PERMANENT_RUN_FILES
        dir_cap = STATE_RUN_PRUNE_MAX_DIRS if max_dirs is None else max_dirs
        budget = BUDGET_SECONDS if budget_seconds is None else budget_seconds
        record_root = RECORD_DIR_ROOT
        read = distill_read_runs(root)
        if not read:
            return result
        # Filtered before the scan so unread runs never spend the dir cap.
        names = [n for n in _candidates(root, record_root) if n in read]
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
            if any(os.path.lexists(run_dir / marker) for marker in _KEEP_MARKERS):
                continue
            files, dirs, newest = _walk(run_dir)
            if not files or newest >= thin_cutoff:
                scanned += 1
                continue
            if not _ended(root, record_root, name, newest, starts, floor):
                scanned += 1
                continue
            kept_record = {RECORD_FILE} if record_needed(run_dir) else set()
            doomed = _doomed(run_dir, f"{record_root}/{name}", files, tracked, keep | kept_record)
            if not doomed:
                continue
            scanned += 1
            eligible.append((name, run_dir, doomed, dirs))
        if not eligible:
            return result
        run_list = _open_kept(root)
        if run_list is None:
            return result
        eligible = [item for item in eligible if not run_list.holds(item[1])]
        cited = _cited(root, frozenset(item[0] for item in eligible))
        if cited is None:
            return result
        if apply:
            from coordinator_core.ops.deletion_journal import DeletionJournal

            journal = DeletionJournal(root, "state_run_prune", roots=[record_root])
        delete_deadline = time.monotonic() + budget
        token = _CHECK_DEADLINE.set(delete_deadline - budget / 2)
        try:
            held = _held(root, record_root, [item[0] for item in eligible if item[0] not in cited])
        finally:
            _CHECK_DEADLINE.reset(token)
        for name, run_dir, doomed, dirs in eligible:
            if name in cited or name in held:
                continue
            if time.monotonic() > delete_deadline:
                break
            if run_list.holds(run_dir):
                continue
            victims = []
            for path in doomed:
                try:
                    st = os.lstat(path)
                except OSError:
                    continue
                if st.st_mtime < thin_cutoff:
                    victims.append((path, st.st_size))
            if victims and journal is not None:
                journal.before([(run_dir, sum(size for _p, size in victims))])
            removed = 0
            failure = None
            for path, _size in victims:
                try:
                    # trap: the journal write sits between the first look and here; a touched file stays.
                    if os.lstat(path).st_mtime >= thin_cutoff:
                        continue
                    if apply:
                        os.unlink(path)
                    removed += 1
                except OSError as exc:
                    failure = exc
            if victims and journal is not None:
                journal.after(run_dir, error=failure)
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
    if run_list is not None:
        unmatched = run_list.report()
        if unmatched:
            result["kept_runs_unmatched"] = unmatched
    if journal is not None:
        report = journal.finish()
        # trap: a run folder keeps its tracked files, so report only those actually gone.
        gone = []
        for entry in report["tracked_deleted"]:
            if isinstance(entry["tracked"], list):
                missing = [n for n in entry["tracked"] if not os.path.lexists(os.path.join(repo_root, n))]
                if not missing:
                    continue
                entry = dict(entry, tracked=missing)
            gone.append(entry)
        report["tracked_deleted"] = gone
        result.update({k: v for k, v in report.items() if v})
    return result
