"""
coordinator_core.ops.repo_scratch_sweep -- age-based, batched sweep of ``<repo>/scratch/``.

Purpose: "move it to scratch" is the delete only if something reaps scratch.
``sweep_repo_scratch`` removes top-level ``scratch/`` entries whose newest
non-directory mtime is older than ``DEFAULT_MAX_AGE_DAYS``, at most
``DEFAULT_BATCH`` removals per call, and is called once per housekeeping cycle.

Constants, each the answer to one question:
    DEFAULT_MAX_AGE_DAYS (7) -- is this entry abandoned.
    DEFAULT_BATCH (200)      -- how much delete I/O may one cycle spend; a 9k-entry
                                rm on E: coincided with engine I/O wedges.
    run-name skip set        -- does a live run still need this: ``scratch/warp``
                                is a container, and ``scratch/warp/<run>`` is skipped
                                unless ``state/warp/<run>/run-stage.json`` reads
                                stage ``landed`` (the one terminal stage; ``halted``
                                can resume). Absent or unreadable state is live.

Negative spec:
    - Never descend a symlink or junction; a link is unlinked as a link, only when
      its own lstat mtime is aged. A young link is counted under ``skipped.link``.
    - The only process spawned is the deletion journal's one ``git grep``, on a run
      that deletes something. One scandir walk per entry, stopping at the first
      mtime inside the threshold, and a second for an entry about to go. Directory mtimes are ignored when the tree holds
      any non-directory entry: deleting children bumps the parent's mtime, which
      would make a half-swept tree look young to the next cycle.
    - Windows liveness probe: rename the aged entry to a sibling tombstone and back;
      PermissionError means held. POSIX has no probe; the mtime gate is the test.
      A tombstone whose rename-back failed is left in place and reported under
      ``tombstones``.
    - Every unlink/rmdir counts against the batch; the call stops at the cap.
    - Never remove ``RESERVED_DIRNAMES``: copies there have a maker to check, which
      only scratch hygiene and the clone helper's reaper do.
    - ``scratch/codex-home`` and ``scratch/codex-tmp`` are kept (counted under
      ``skipped.held``) while a Codex worker runs in the repo.
    - An entry with a git repository inside is ``skipped.held`` without asking git;
      ``repo_byproduct_prune`` and ``fleet.scratch_hygiene`` remove a clean, pushed one.

A real run records each entry through ``DeletionJournal`` before its first removal
and merges ``named_inputs``, ``tracked_deleted`` and ``log_unwritable`` into the result.
"""

from __future__ import annotations

import json
import os
import stat
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from coordinator_core.ops.deletion_journal import DeletionJournal, codex_scratch_in_use
from coordinator_core.ops.records_off_switch import prune_held
from coordinator_core.ops.unique_git_work import holds_repository
from coordinator_core.session import record_homes
from coordinator_core.temp_layout import THROWAWAY_DIRNAME

#: Top-level ``scratch/`` folders of throwaway copies, left to the maker-checking reapers.
RESERVED_DIRNAMES = frozenset({THROWAWAY_DIRNAME, "benchmark-clones"})

DEFAULT_MAX_AGE_DAYS = 7
DEFAULT_BATCH = 200

_SECONDS_PER_DAY = 86400.0
_WARP_DIRNAME = "warp"
_TERMINAL_RUN_STAGES = frozenset({"landed"})
_CODEX_DIRNAMES = frozenset({"codex-home", "codex-tmp"})
_IS_WINDOWS = os.name == "nt"
_REPARSE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)

_YOUNG = "young"
_HELD = "held"


def _is_link(entry_stat: os.stat_result) -> bool:
    if _IS_WINDOWS:
        return bool(getattr(entry_stat, "st_file_attributes", 0) & _REPARSE)
    return stat.S_ISLNK(entry_stat.st_mode)


def _walk_aged(root: str, root_stat: os.stat_result, cutoff: float):
    """Return ``(files, dirs)`` of an entry wholly older than *cutoff* (``files`` holds
    every non-directory leaf, links included; ``dirs`` is pre-order, root first), or
    ``_YOUNG`` at the first mtime inside the threshold, or ``_HELD`` when a directory
    cannot be read. One scandir per directory, no second walk."""
    if not stat.S_ISDIR(root_stat.st_mode) or _is_link(root_stat):
        return ([root], []) if root_stat.st_mtime <= cutoff else _YOUNG
    files: List[str] = []
    dirs: List[str] = [root]
    dir_newest = root_stat.st_mtime
    stack = [root]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                entries = list(it)
        except OSError:
            return _HELD
        for e in entries:
            try:
                st = e.stat(follow_symlinks=False)
            except OSError:
                return _HELD
            if not _is_link(st) and stat.S_ISDIR(st.st_mode):
                dirs.append(e.path)
                stack.append(e.path)
                if st.st_mtime > dir_newest:
                    dir_newest = st.st_mtime
                continue
            if st.st_mtime > cutoff:
                return _YOUNG
            files.append(e.path)
    if not files and dir_newest > cutoff:
        return _YOUNG
    return files, dirs


def _held_probe(path: str) -> Tuple[bool, Optional[str]]:
    """Windows only: ``(held, tombstone_left)``. Held means rename away failed or the
    rename back failed (the tombstone stays, named in the second slot)."""
    if not _IS_WINDOWS:
        return False, None
    tomb = f"{path}.sweep-tomb-{os.getpid()}"
    try:
        os.rename(path, tomb)
    except OSError:
        return True, None
    try:
        os.rename(tomb, path)
    except OSError:
        return True, tomb
    return False, None


def _remove(path: str, is_dir: bool) -> None:
    if is_dir:
        os.rmdir(path)
        return
    try:
        os.unlink(path)
    except PermissionError:
        os.chmod(path, stat.S_IWRITE)
        os.unlink(path)
    except IsADirectoryError:
        os.rmdir(path)


def _unlink_link(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        os.rmdir(path)


def _run_is_terminal(repo_root: str, run_id: str) -> bool:
    try:
        with open(
            os.path.join(record_homes.home_dir(repo_root, "warp"), run_id, "run-stage.json"),
            encoding="utf-8",
        ) as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return False
    return isinstance(data, dict) and data.get("stage") in _TERMINAL_RUN_STAGES


def _list_items(scratch: str) -> List[Tuple[str, Optional[str]]]:
    """Top-level entries as ``(path, run_id_or_None)``, ``scratch/warp`` expanded to
    its children (each carrying its run id)."""
    try:
        with os.scandir(scratch) as it:
            top = sorted(it, key=lambda e: e.name)
    except OSError:
        return []
    items: List[Tuple[str, Optional[str]]] = []
    for e in top:
        if e.name in RESERVED_DIRNAMES:
            continue
        if e.name == _WARP_DIRNAME:
            try:
                st = e.stat(follow_symlinks=False)
            except OSError:
                continue
            if not _is_link(st) and stat.S_ISDIR(st.st_mode):
                try:
                    with os.scandir(e.path) as it:
                        kids = sorted(it, key=lambda k: k.name)
                except OSError:
                    continue
                items.extend((k.path, k.name) for k in kids)
                continue
        items.append((e.path, None))
    return items


def _lstat_bytes(paths: List[str]) -> int:
    total = 0
    for p in paths:
        try:
            total += os.lstat(p).st_size
        except OSError:
            pass
    return total


def _open_kept(repo_root: str):
    try:
        from coordinator_core.ops import kept_runs

        return kept_runs.open_pass(repo_root, "repo_scratch_sweep")
    except Exception:  # noqa: BLE001 -- invariant: no reader, nothing goes
        return None


def _finish(result: dict, journal: Optional[DeletionJournal], run_list) -> dict:
    if run_list is not None:
        result["kept_runs_unmatched"] = run_list.report()
    if journal is not None:
        result.update(journal.finish())
    return result


def sweep_repo_scratch(
    repo_root,
    *,
    max_age_days: float = DEFAULT_MAX_AGE_DAYS,
    batch: int = DEFAULT_BATCH,
    dry_run: bool = False,
) -> dict:
    """Sweep ``<repo_root>/scratch`` once. Returns::

        {"deleted": int, "skipped": {"young", "link", "held", "run_named"},
         "remaining": int, "batch_exhausted": bool, "dry_run": bool,
         "tombstones": [path, ...], "errors": [str, ...]}

    ``deleted`` counts unlink/rmdir operations (planned ones under ``dry_run``);
    ``remaining`` counts entries not yet evaluated plus a partly deleted one. A
    missing scratch root returns the empty result."""
    repo_root = str(repo_root)
    skipped: Dict[str, int] = {"young": 0, "link": 0, "held": 0, "run_named": 0}
    result = {
        "deleted": 0,
        "skipped": skipped,
        "remaining": 0,
        "batch_exhausted": False,
        "dry_run": dry_run,
        "tombstones": [],
        "errors": [],
    }
    if prune_held(repo_root):
        return result
    scratch = os.path.join(repo_root, "scratch")
    items = _list_items(scratch)
    if not items:
        return result

    cutoff = time.time() - max_age_days * _SECONDS_PER_DAY
    budget = batch
    journal = None if dry_run else DeletionJournal(repo_root, "repo_scratch_sweep", roots=("scratch",))
    codex_live: Optional[bool] = None
    from coordinator_core.ops.fleet.scratch_hygiene_plan import kept_scratch_paths, manifest_covers

    kept = kept_scratch_paths(Path(repo_root))
    run_list = _open_kept(repo_root)

    def listed(target: str) -> bool:
        return run_list is None or run_list.holds(os.path.abspath(target))

    for idx, (path, run_id) in enumerate(items):
        if budget <= 0:
            result["batch_exhausted"] = True
            result["remaining"] = len(items) - idx
            return _finish(result, journal, run_list)
        if run_id is not None and not _run_is_terminal(repo_root, run_id):
            skipped["run_named"] += 1
            continue
        rel = os.path.relpath(path, repo_root).replace(os.sep, "/")
        if kept is None or any(manifest_covers(k, rel) for k in kept):
            skipped["held"] += 1
            continue
        if run_id is None and os.path.basename(path) in _CODEX_DIRNAMES:
            if codex_live is None:
                codex_live = codex_scratch_in_use(repo_root)
            if codex_live:
                skipped["held"] += 1
                continue
        try:
            st = os.lstat(path)
        except OSError:
            continue
        if _is_link(st):
            if st.st_mtime > cutoff:
                skipped["link"] += 1
                continue
            if listed(path):
                skipped["held"] += 1
                continue
            if journal is not None:
                journal.before([(path, st.st_size)])
                try:
                    _unlink_link(path)
                except OSError as exc:
                    journal.after(path, error=exc)
                    result["errors"].append(f"{path}: {exc}")
                    continue
                journal.after(path)
            result["deleted"] += 1
            budget -= 1
            continue
        walked = _walk_aged(path, st, cutoff)
        if walked is _YOUNG:
            skipped["young"] += 1
            continue
        if walked is _HELD:
            skipped["held"] += 1
            continue
        files, dirs = walked
        if dirs and holds_repository(path, lambda: False):
            skipped["held"] += 1
            continue
        # trap: the probe below renames the entry, so ask first.
        if listed(path):
            skipped["held"] += 1
            continue
        if not dry_run:
            held, tomb = _held_probe(path)
            if tomb:
                result["tombstones"].append(tomb)
            if held:
                skipped["held"] += 1
                continue
        ops = [(p, False) for p in files] + [(p, True) for p in reversed(dirs)]
        done = 0
        failure: Optional[OSError] = None
        if journal is not None:
            journal.before([(path, _lstat_bytes(files[:budget]))])
        for p, is_dir in ops:
            if budget <= 0:
                break
            if not dry_run:
                try:
                    _remove(p, is_dir)
                except FileNotFoundError:
                    pass
                except PermissionError as exc:
                    failure = exc
                    skipped["held"] += 1
                    break
                except OSError as exc:
                    failure = exc
                    result["errors"].append(f"{p}: {exc}")
                    break
            result["deleted"] += 1
            budget -= 1
            done += 1
        if journal is not None:
            journal.after(path, error=failure)
        if done < len(ops) and budget <= 0:
            result["batch_exhausted"] = True
            result["remaining"] = len(items) - idx
            return _finish(result, journal, run_list)
    return _finish(result, journal, run_list)
