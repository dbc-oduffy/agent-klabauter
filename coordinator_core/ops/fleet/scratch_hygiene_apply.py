"""Apply executor for ``fleet.scratch_hygiene``: delete the planned would-delete set, never following a link.

Deletion is in-process ``os.unlink``/``os.rmdir`` only; a ``journal``, when given, may spawn one
``git grep``. Each entry is re-gated immediately before deletion, so one that became young, live or
linked since planning is left in place.
"""

from __future__ import annotations

import os
import sys
from contextlib import nullcontext
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from coordinator_core.install.junction import is_junction, remove_junction
from coordinator_core.ops.deletion_journal import DeletionJournal
from coordinator_core.owner_safe_rmtree import make_removable
from coordinator_core.ops.fleet.scratch_hygiene_plan import (
    _is_link,
    _root_refusal,
    is_mirror_entry,
    mirror_lock,
    throwaway_roots,
)
from coordinator_core.ops.fleet.scratch_hygiene_records import purge_record
from coordinator_core.temp_layout import FLEET_DIRNAME, coordinator_temp_root

Recheck = Callable[[Path], Mapping[str, Any]]


def _log_stderr(line: str) -> None:
    print(line, file=sys.stderr, flush=True)


def _unlink_link(path: Path) -> None:
    if is_junction(path):
        remove_junction(path)
        return
    try:
        os.unlink(path)
    except OSError:
        os.rmdir(path)


def _unlink_file(path: Path) -> None:
    try:
        os.unlink(path)
    except PermissionError:
        make_removable(path)
        os.unlink(path)


def remove_tree_no_follow(path: Path) -> None:
    """Remove ``path`` and its contents; a link met anywhere is unlinked as a link and never entered."""
    if _is_link(path):
        _unlink_link(path)
        return
    if not os.path.isdir(path):
        _unlink_file(path)
        return
    stack: list[tuple[Path, bool]] = [(path, False)]
    while stack:
        current, visited = stack.pop()
        if visited:
            try:
                os.rmdir(current)
            except PermissionError:
                make_removable(current)
                os.rmdir(current)
            continue
        stack.append((current, True))
        with os.scandir(current) as it:
            children = list(it)
        for child in children:
            child_path = Path(child.path)
            if _is_link(child_path):
                _unlink_link(child_path)
            elif child.is_dir(follow_symlinks=False):
                stack.append((child_path, False))
            else:
                _unlink_file(child_path)


def _contained_roots(repo_root: Path) -> tuple[Path, ...]:
    throwaway = (
        r for r in throwaway_roots(repo_root)
        if _root_refusal(r, repo_root if r.is_relative_to(repo_root) else r.parents[1]) is None
    )
    return (repo_root / "scratch", repo_root / "state" / "scratch", coordinator_temp_root(repo_root), *throwaway)


def _is_under(child: Path, root: Path) -> bool:
    try:
        child.relative_to(root)
    except ValueError:
        return False
    return child != root


def refusal(repo_root: Path, entry: Path) -> str | None:
    """Reason ``entry`` may not be deleted, or None. Compared lexically after resolving the parent only."""
    if not entry.is_absolute() or ".." in entry.parts:
        return "refused:not-normalized"
    parent = Path(os.path.realpath(entry.parent))
    candidate = parent / entry.name
    for root in _contained_roots(repo_root):
        real_root = Path(os.path.realpath(root))
        if _is_under(candidate, real_root):
            if FLEET_DIRNAME in candidate.relative_to(real_root).parts:
                return "refused:fleet"
            return None
    return "refused:outside-roots"


def _entry_path(repo_root: Path, rec: Mapping[str, Any]) -> Path:
    p = Path(str(rec["path"]))
    return p if p.is_absolute() else repo_root / p


def apply_purge(
    repo_root: Path | str,
    records: Iterable[Mapping[str, Any]],
    *,
    recheck: Recheck,
    log: Callable[[str], None] | None = None,
    journal: DeletionJournal | None = None,
) -> list[dict[str, Any]]:
    """Return one purge record per input purge record; ``would-delete`` entries become ``deleted``.

    ``log(line)`` is called with the entry's path and bytes immediately before its deletion starts
    (default: flushed to stderr), so a crash mid-delete still leaves the name on record.
    ``journal`` records each deletion before it starts and its failure after; it never stops one.

    ``recheck(entry_path)`` returns the planner's current record for the entry; any action other than
    ``would-delete`` is reported as given and the entry is left in place. A refused path or a failed
    deletion is reported ``skipped-live`` with a ``refused:*`` or ``delete-failed:*`` reason.
    """
    root = Path(repo_root)
    repo = root.name
    out: list[dict[str, Any]] = []
    for rec in records:
        if rec.get("kind") != "purge" or rec.get("action") != "would-delete":
            if rec.get("kind") == "purge":
                out.append(dict(rec))
            continue
        entry = _entry_path(root, rec)
        sizes = {
            "bytes": int(rec.get("bytes", 0)),
            "files": int(rec.get("files", 0)),
            "age_days": float(rec.get("age_days", 0.0)),
        }

        def emit(action: str, reason: str = "", _entry: Path = entry, _sizes: dict = sizes) -> dict[str, Any]:
            return purge_record(repo, _entry, action, reason=reason, repo_root=root, **_sizes)

        why = refusal(root, entry)
        if why is not None:
            out.append(emit("skipped-live", why))
            continue
        if not os.path.lexists(entry):
            out.append(emit("deleted", "already-gone"))
            continue
        if _is_link(entry):
            out.append(emit("skipped-link", "top-level-link"))
            continue
        now = recheck(entry)
        action = str(now.get("action", ""))
        if action != "would-delete":
            out.append(emit(action or "skipped-live", str(now.get("reason", ""))))
            continue
        # A mirror folder is removed holding its lock; the lock file itself cannot be held while unlinked on Windows.
        holds = is_mirror_entry(entry) and entry.suffix != ".lock"
        try:
            with mirror_lock(entry) if holds else nullcontext(True) as free:
                if not free:
                    out.append(emit("skipped-live", "mirror-lock-held"))
                    continue
                if journal is not None:
                    journal.before([(entry, sizes["bytes"])])
                (log or _log_stderr)(f"scratch-hygiene: deleting {entry} bytes={sizes['bytes']}")
                remove_tree_no_follow(entry)
        except OSError as exc:
            if journal is not None:
                journal.after(entry, error=exc)
            out.append(emit("skipped-live", f"delete-failed:{exc.errno}"))
            continue
        if journal is not None:
            journal.after(entry)
        out.append(emit("deleted"))
    return out
