"""Cross-repo sweep of dead-pid pytest run dirs under every ``<temp base>/coordinator/*/pytest/`` (``temp_layout.pytest_sweep_roots``).

Negative spec: never deletes a run dir owned by a live pid or this process, one carrying
``PYTEST_KEPT_MARKER``, one whose name does not parse, anything under ``_fleet``, or a link.
No subprocess is spawned.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Optional, Sequence

from coordinator_core.group_em import session_registry
from coordinator_core.ops.deletion_journal import DeletionJournal
from coordinator_core.ops.fleet.scratch_hygiene_plan import _is_link
from coordinator_core.temp_layout import (
    FLEET_DIRNAME,
    PYTEST_KEPT_MARKER,
    _KEPT_MAX_AGE_S,
    parse_pytest_run_dir,
    pytest_sweep_roots,
)

_PYTEST_DIRNAME = "pytest"
REAP_DIRNAME = ".reap"


def _children(path: Path) -> list[str]:
    try:
        return sorted(os.listdir(path))
    except OSError:
        return []


def _candidates() -> list[tuple[Path, Path, int]]:
    """``(repo temp dir, run dir, owning pid)`` for every unmarked, parseable, non-link run dir."""
    found: list[tuple[Path, Path, int]] = []
    for root in pytest_sweep_roots():
        _scan_root(root, found)
    return found


def _scan_root(root: Path, found: list[tuple[Path, Path, int]]) -> None:
    for repo_name in _children(root):
        repo_dir = root / repo_name
        if repo_name == FLEET_DIRNAME or _is_link(repo_dir):
            continue
        pytest_dir = repo_dir / _PYTEST_DIRNAME
        if _is_link(pytest_dir) or not pytest_dir.is_dir():
            continue
        for run_name in _children(pytest_dir):
            pid = parse_pytest_run_dir(run_name)
            run_dir = pytest_dir / run_name
            if pid is None or _is_link(run_dir) or not run_dir.is_dir():
                continue
            if (run_dir / PYTEST_KEPT_MARKER).exists():
                continue
            found.append((repo_dir, run_dir, pid))


def _pytest_dirs(roots: Optional[Sequence[Path]]) -> list[Path]:
    """One listdir of each coordinator root, then of each repo: the pytest dirs, never their children."""
    found: list[Path] = []
    for root in pytest_sweep_roots() if roots is None else roots:
        if _is_link(root):
            continue
        for repo_name in _children(root):
            repo_dir = root / repo_name
            if repo_name == FLEET_DIRNAME or _is_link(repo_dir):
                continue
            pytest_dir = repo_dir / _PYTEST_DIRNAME
            if _is_link(pytest_dir) or not pytest_dir.is_dir():
                continue
            found.append(pytest_dir)
    return found


def _kept_fresh(run_dir: Path, now: float) -> bool:
    marker = run_dir / PYTEST_KEPT_MARKER
    if not marker.exists():
        return False
    try:
        return now - marker.stat().st_mtime < _KEPT_MAX_AGE_S
    except OSError:
        return True


def tombstone_one(path: Path) -> Optional[Path]:
    """``os.replace`` ``path`` into its parent's ``.reap`` dir. No walk. None when it did not move."""
    path = Path(path)
    try:
        if not path.exists() or path.is_symlink():
            return None
    except OSError:
        return None
    reap = path.parent / REAP_DIRNAME
    try:
        reap.mkdir(exist_ok=True)
        dest = reap / path.name
        if dest.exists():
            dest = reap / f"{path.name}-{os.getpid()}"
        os.replace(path, dest)
    except OSError:
        return None
    return dest


class TombstoneCount(int):
    """Run dirs moved into ``.reap`` (the int value); ``entries`` counts what draining them removes."""

    entries: int = 0


def _count_entries(root: str, check) -> int:
    """Entries ``_drain_tree`` removes for ``root``: itself plus every descendant. ``check()`` True stops."""
    count = 1
    stack = [root]
    while stack:
        try:
            with os.scandir(stack.pop()) as it:
                for entry in it:
                    count += 1
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(entry.path)
                    if check():
                        return count
        except OSError:
            continue
    return count


def tombstone_dead_runs(
    *,
    roots: Optional[Sequence[Path]] = None,
    now: Optional[float] = None,
    check=lambda: False,
    count_entries: bool = True,
    retain: bool = False,
) -> TombstoneCount:
    """Rename dead-pid run dirs into ``<pytest>/.reap/<name>``. One listdir per pytest dir.

    With ``retain`` only the dead runs ``retain_recent`` counts beyond retention move; the newest stay.

    The rename is no walk. With ``count_entries`` each moved dir is then counted with a scandir stack
    under ``check`` (the drain floor); ``.entries`` of the result holds the sum. ``check()`` is read after
    every child, so a pass that starts spent still moves one run. A kept marker younger than
    ``temp_layout._KEPT_MAX_AGE_S`` stays. ``.reap`` does not parse as a run dir, so other sweepers skip it.
    """
    now = time.time() if now is None else now
    own_pid = os.getpid()
    moved = TombstoneCount(0)
    entries = 0
    for pytest_dir in _pytest_dirs(roots):
        beyond = {p.name for p in _beyond_retention(pytest_dir, now)} if retain else None
        for run_name in _children(pytest_dir):
            if beyond is not None and run_name not in beyond:
                continue
            dest = _tombstone_candidate(pytest_dir, run_name, now, own_pid)
            if dest is not None:
                moved = TombstoneCount(moved + 1)
                entries += _count_entries(str(dest), check) if count_entries else 1
            if check():
                moved.entries = entries
                return moved
    moved.entries = entries
    return moved


def _tombstone_candidate(pytest_dir: Path, run_name: str, now: float, own_pid: int) -> Optional[Path]:
    if run_name.startswith("."):
        return None
    pid = parse_pytest_run_dir(run_name)
    run_dir = pytest_dir / run_name
    if pid is None or _is_link(run_dir) or not run_dir.is_dir():
        return None
    if _kept_fresh(run_dir, now) or pid == own_pid or session_registry.pid_alive(pid):
        return None
    return tombstone_one(run_dir)


DEFAULT_DRAIN_BUDGET_S = 60.0
DEFAULT_DRAIN_MAX_ENTRIES = 200_000
DEFAULT_DRAIN_FAIL_LIMIT = 200

STOP_DONE = "done"
STOP_CHECK = "check"
STOP_BUDGET = "budget"
STOP_ENTRY_CAP = "entry-cap"
STOP_NO_PROGRESS = "no-progress"


class DrainReport(int):
    """Entries removed (the int value) by one ``drain_tombstones`` pass.

    ``bytes_freed`` sums regular-file sizes unlinked; ``failed`` counts entries that would not go;
    ``stop_reason`` is ``done`` (tree empty), ``check`` (caller's check), ``budget`` (time spent),
    ``entry-cap`` (entry cap reached) or ``no-progress`` (budget or repeated failures with nothing freed).
    """

    bytes_freed: int = 0
    failed: int = 0
    stop_reason: str = STOP_DONE
    elapsed_s: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "entries_removed": int(self),
            "bytes_freed": self.bytes_freed,
            "failed": self.failed,
            "stop_reason": self.stop_reason,
            "elapsed_s": round(self.elapsed_s, 3),
        }


class _DrainState:
    """Mutable counters and the process-time/entry/failure bound shared across one drain pass."""

    def __init__(self, budget_s: Optional[float], max_entries: Optional[int], fail_limit: Optional[int]) -> None:
        self.start_wall = time.monotonic()
        self.start_cpu = time.process_time()
        self.budget_s = budget_s
        self.max_entries = max_entries
        self.fail_limit = fail_limit
        self.removed = 0
        self.bytes_freed = 0
        self.failed = 0
        self.consecutive_failed = 0
        self.reason: Optional[str] = None

    def fail(self) -> None:
        self.failed += 1
        self.consecutive_failed += 1

    def ok(self, size: int = 0) -> None:
        self.removed += 1
        self.bytes_freed += size
        self.consecutive_failed = 0

    def elapsed(self) -> float:
        return time.monotonic() - self.start_wall

    def over(self) -> bool:
        """True (and ``reason`` set) once a bound is spent; the min-entries floor never lifts these."""
        if self.reason is not None:
            return True
        if self.max_entries is not None and self.removed >= self.max_entries:
            self.reason = STOP_ENTRY_CAP
        elif self.fail_limit is not None and self.removed == 0 and self.consecutive_failed >= self.fail_limit:
            self.reason = STOP_NO_PROGRESS
        elif self.budget_s is not None and (
            self.elapsed() >= self.budget_s or time.process_time() - self.start_cpu >= self.budget_s
        ):
            self.reason = STOP_NO_PROGRESS if self.removed == 0 else STOP_BUDGET
        return self.reason is not None


def _drain_tree(
    root: str,
    check,
    *,
    keep_root: bool,
    already: int = 0,
    floor: int = 0,
    state: Optional[_DrainState] = None,
    journal=None,
) -> int:
    """Unlink or rmdir one entry at a time, children before parents.

    ``check()`` True stops once ``already`` plus this tree's removals reach ``floor``; ``state`` bounds
    the pass by time, entries and consecutive failures regardless of ``floor``.
    """
    state = state or _DrainState(None, None, None)
    removed = 0

    def stop() -> bool:
        if state.over():
            return True
        if already + removed >= floor and check():
            state.reason = STOP_CHECK
            return True
        return False

    def failed(path: str, exc: OSError) -> None:
        state.fail()
        if journal is not None and os.path.normpath(path) != os.path.normpath(root):
            top = os.path.relpath(path, root).split(os.sep, 1)[0]
            if top not in noted:
                noted.add(top)
                journal.after(os.path.join(root, top), error=exc)

    noted: set[str] = set()
    stack: list[tuple[str, bool]] = [(root, False)]
    while stack:
        if stop():
            break
        cur, seen = stack.pop()
        is_root = os.path.normpath(cur) == os.path.normpath(root)
        if journal is not None and not seen and os.path.dirname(cur) == root:
            journal.before([(cur, None)])
        if not is_root and (_is_link(cur) or not os.path.isdir(cur)):
            try:
                size = os.lstat(cur).st_size if not _is_link(cur) else 0
            except OSError:
                size = 0
            try:
                os.unlink(cur)
                removed += 1
                state.ok(size)
            except OSError as exc:
                failed(cur, exc)
            if stop():
                break
            continue
        if not seen:
            try:
                kids = [entry.path for entry in os.scandir(cur)]
            except OSError as exc:
                failed(cur, exc)
                continue
            stack.append((cur, True))
            for kid in reversed(kids):
                stack.append((kid, False))
            continue
        if keep_root and is_root:
            continue
        try:
            os.rmdir(cur)
            removed += 1
            state.ok()
        except OSError as exc:
            failed(cur, exc)
        if stop():
            break
    return removed


def drain_tombstones(
    *,
    roots: Optional[Sequence[Path]] = None,
    check=None,
    min_entries: int = 0,
    budget_seconds: Optional[float] = DEFAULT_DRAIN_BUDGET_S,
    max_entries: Optional[int] = DEFAULT_DRAIN_MAX_ENTRIES,
    fail_limit: Optional[int] = DEFAULT_DRAIN_FAIL_LIMIT,
    journal=None,
) -> DrainReport:
    """Delete ``.reap`` contents one entry at a time, bounded; returns a ``DrainReport``.

    ``check()`` True leaves the rest for the next pass, but only once ``min_entries`` entries are
    removed: a floor set to the tombstoned entry count makes a pass delete at least what it moved in.
    ``budget_seconds`` (wall and process CPU), ``max_entries`` and ``fail_limit`` (consecutive failed
    removals with nothing yet removed) always bound the pass, floor included; each defaults finite.
    ``journal`` (a ``DeletionJournal``) gets one row per direct ``.reap`` child before its first removal;
    a child drained over several passes gets a row in each.
    """
    check = check or (lambda: False)
    state = _DrainState(budget_seconds, max_entries, fail_limit)
    removed = 0
    for pytest_dir in _pytest_dirs(roots):
        if state.over():
            break
        if removed >= min_entries and check():
            state.reason = STOP_CHECK
            break
        reap = pytest_dir / REAP_DIRNAME
        if _is_link(reap) or not reap.is_dir():
            continue
        removed += _drain_tree(
            str(reap), check, keep_root=True, already=removed, floor=min_entries, state=state, journal=journal
        )
    report = DrainReport(removed)
    report.bytes_freed = state.bytes_freed
    report.failed = state.failed
    report.elapsed_s = state.elapsed()
    report.stop_reason = state.reason or STOP_DONE
    return report


KEY_BACKLOG_BAR_GIB = "pytest_reap.backlog_bar_gib"
DEFAULT_BACKLOG_BAR_GIB = 5.0
_GIB = 1024 ** 3


def backlog_bar_bytes() -> int:
    """The over-bar size from the machine-local ``pytest_reap.backlog_bar_gib`` key; 5 GiB when unset or unusable."""
    gib = DEFAULT_BACKLOG_BAR_GIB
    try:
        from coordinator_core.machine_resolver import registry_get

        raw = registry_get(KEY_BACKLOG_BAR_GIB)
        if raw is not None:
            parsed = float(raw)
            if parsed > 0:
                gib = parsed
    except (ValueError, OSError, ImportError):
        pass
    return int(gib * _GIB)


def reap_backlog(
    *, roots: Optional[Sequence[Path]] = None, check=lambda: False, bar_bytes: Optional[int] = None
) -> dict[str, Any]:
    """Sum lstat sizes under every ``.reap``: ``{bytes, bar_bytes, over, complete}``.

    ``check()`` True stops the walk (``complete`` False). A partial sum already past the bar stops it
    too and reports ``over`` True. Links are counted by their own size, never followed.
    """
    bar = bar_bytes
    total = 0
    complete = True
    for pytest_dir in _pytest_dirs(roots):
        reap = pytest_dir / REAP_DIRNAME
        if _is_link(reap) or not reap.is_dir():
            continue
        bar = backlog_bar_bytes() if bar is None else bar
        total, complete = _sum_tree(str(reap), total, bar, check)
        if not complete:
            break
    bar = backlog_bar_bytes() if bar is None else bar
    return {"bytes": total, "bar_bytes": bar, "over": total > bar, "complete": complete}


def _sum_tree(root: str, total: int, bar: int, check) -> "tuple[int, bool]":
    """Add regular-file lstat sizes (never directory or link sizes) under ``root`` to ``total``; stop early (False) on ``check()`` or once past ``bar``."""
    stack = [root]
    while stack:
        if total > bar or check():
            return total, False
        try:
            with os.scandir(stack.pop()) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total, True


def _changed_since(path: Path, since: Optional[float]) -> bool:
    if since is None:
        return True
    try:
        return path.stat().st_mtime >= since
    except OSError:
        return True


def pytest_backlog(
    *,
    roots: Optional[Sequence[Path]] = None,
    now: Optional[float] = None,
    since: Optional[float] = None,
    retain: bool = False,
) -> bool:
    """True when a pytest dir still has a ``.reap`` child or an untombstoned dead run. No walk inside.

    With ``retain`` a dead run inside ``retain_recent``'s retention is not a backlog.

    ``since`` (a stamp mtime) makes a ``.reap`` last changed before it not count: whatever a stamped
    pass left there it could not delete.
    """
    now = time.time() if now is None else now
    own_pid = os.getpid()
    for pytest_dir in _pytest_dirs(roots):
        beyond = {p.name for p in _beyond_retention(pytest_dir, now)} if retain else None
        for name in _children(pytest_dir):
            path = pytest_dir / name
            if name == REAP_DIRNAME:
                if not _is_link(path) and any(_children(path)) and _changed_since(path, since):
                    return True
                continue
            pid = parse_pytest_run_dir(name)
            if pid is None or _is_link(path) or not path.is_dir():
                continue
            if _kept_fresh(path, now) or pid == own_pid or session_registry.pid_alive(pid):
                continue
            if beyond is not None and name not in beyond:
                continue
            return True
    return False


KEY_PARTIAL_KEEP = "pytest_reap.partial_keep"
DEFAULT_PARTIAL_KEEP = 10
SUITE_TIER_MARKER = ".coordinator-suite-tier"
# Env a fast/full suite runner exports so the pytest plugin stamps the run dir it mints (`write_tier_marker`).
SUITE_TIER_ENV = "COORDINATOR_SUITE_TIER"
TIER_KEEP = 2
_COUNTED_TIERS = ("fast", "full")


def partial_keep() -> int:
    """Partial runs kept per repo: machine-local ``pytest_reap.partial_keep``; 10 when unset or unusable."""
    try:
        from coordinator_core.machine_resolver import registry_get

        raw = registry_get(KEY_PARTIAL_KEEP)
        if raw is not None:
            parsed = int(raw)
            if parsed >= 0:
                return parsed
    except (ValueError, OSError, ImportError):
        pass
    return DEFAULT_PARTIAL_KEEP


def run_tier(run_dir: Path) -> str:
    """``fast`` or ``full`` from the run's ``SUITE_TIER_MARKER`` file content; ``partial`` when absent or unreadable."""
    try:
        text = (run_dir / SUITE_TIER_MARKER).read_text(encoding="utf-8").strip().lower()
    except (OSError, UnicodeDecodeError):
        return "partial"
    return text if text in _COUNTED_TIERS else "partial"


def write_tier_marker(run_dir: Path, tier: str) -> bool:
    """Write ``SUITE_TIER_MARKER`` (``fast`` or ``full``) into ``run_dir``; False for another tier or on OSError."""
    if tier not in _COUNTED_TIERS:
        return False
    try:
        (run_dir / SUITE_TIER_MARKER).write_text(tier, encoding="utf-8")
    except OSError:
        return False
    return True


def _beyond_retention(pytest_dir: Path, now: Optional[float] = None) -> list[Path]:
    """Dead run dirs beyond the newest 2 per fast/full tier and the newest ``partial_keep()`` partial runs.

    Newest is by run-dir mtime. Live-pid, own-pid, fresh-kept-marker, link and unparsable dirs are
    never counted.
    """
    now = time.time() if now is None else now
    own_pid = os.getpid()
    by_tier: dict[str, list[tuple[float, str, Path]]] = {"fast": [], "full": [], "partial": []}
    for name in _children(pytest_dir):
        if name.startswith("."):
            continue
        pid = parse_pytest_run_dir(name)
        run_dir = pytest_dir / name
        if pid is None or _is_link(run_dir) or not run_dir.is_dir():
            continue
        if _kept_fresh(run_dir, now) or pid == own_pid or session_registry.pid_alive(pid):
            continue
        try:
            mtime = run_dir.stat().st_mtime
        except OSError:
            continue
        by_tier[run_tier(run_dir)].append((mtime, name, run_dir))
    limits = {"fast": TIER_KEEP, "full": TIER_KEEP, "partial": partial_keep()}
    beyond: list[Path] = []
    for tier, runs in by_tier.items():
        runs.sort(reverse=True)
        beyond.extend(run_dir for _mtime, _name, run_dir in runs[limits[tier]:])
    return beyond


def retain_recent(pytest_dir: Path, now: Optional[float] = None, *, apply: bool = True) -> list[Path]:
    """Tombstone dead runs beyond retention (``_beyond_retention``); returns them (with ``apply`` False, moves none)."""
    moved: list[Path] = []
    for run_dir in _beyond_retention(pytest_dir, now):
        if not apply or tombstone_one(run_dir) is not None:
            moved.append(run_dir)
    return moved


class SweepRecords(list):
    """Per-run records of ``sweep_dead_runs``; ``drain`` holds the ``DrainReport`` when a drain ran."""

    drain: Optional[DrainReport] = None


def sweep_dead_runs(
    *,
    apply: bool = True,
    quiescence_hours: float = 1.0,
    registry_dir: Optional[Path] = None,
    now: Optional[float] = None,
    budget_seconds: Optional[float] = DEFAULT_DRAIN_BUDGET_S,
) -> SweepRecords:
    """Purge records for dead-pid run dirs.

    ``apply`` tombstones the dead runs beyond ``retain_recent`` then drains within ``budget_seconds``
    (the report is ``.drain`` of the result; a dir the drain left is ``delete-failed``); the retained
    dead runs stay and are not reported.
    ``quiescence_hours`` and ``registry_dir`` are accepted and unused: liveness is the pid, not a walk.
    """
    del quiescence_hours, registry_dir
    now = time.time() if now is None else now
    records = SweepRecords()
    for pytest_dir in _pytest_dirs(None):
        for run_dir in retain_recent(pytest_dir, now, apply=apply):
            records.append({"repo": pytest_dir.parent.name, "path": str(run_dir), "action": "would-delete"})
    if apply:
        journal = DeletionJournal(None, "pytest_basetemp_sweep")
        records.drain = drain_tombstones(budget_seconds=budget_seconds, journal=journal)
        journal.finish()
        for rec in records:
            rec["action"] = "deleted" if not Path(rec["path"]).exists() else "delete-failed"
    return records


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="pytest_basetemp_sweep")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="classify only; delete nothing (default mode purges dead runs beyond the per-tier retention, keeping the newest)",
    )
    parser.add_argument(
        "--backlog",
        action="store_true",
        help="print {bytes, bar_bytes, over} for every .reap; exit 1 only when over the bar",
    )
    args = parser.parse_args(argv)
    if args.backlog:
        report = reap_backlog()
        sys.stdout.write(json.dumps({k: report[k] for k in ("bytes", "bar_bytes", "over")}) + "\n")
        return 1 if report["over"] else 0
    records = sweep_dead_runs(apply=not args.dry_run)
    for rec in records:
        sys.stdout.write(json.dumps(rec) + "\n")
    if records.drain is not None:
        sys.stdout.write(json.dumps({"drain": records.drain.as_dict()}) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
