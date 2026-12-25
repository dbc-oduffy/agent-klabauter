"""warp.consumed_cleanup — remove state/warp run records that distill has consumed.

A run is removable only when it is terminal (``warp_consumed.classify_runs``, not parked) and the
canonical distillation log carries a DISTILLED, PROMOTE or EPHEMERAL row naming the run directory
or its record file, as committed at the harvest sha. Every other run is kept with a reason:
``not-terminal``, ``not-consumed``, ``preserved``, ``record-stale`` (a file to be wiped differs from what
the record was built from), ``no-wiki-page``,
``wiki-page-uncommitted``, ``successor-reads-notes``, ``requirements-uncommitted``, or, from
``run_clearable.clearable_runs``, ``holds-unlanded-work`` or ``not-ended``; ``kept-by-run-list``; also
``link-or-outside-repo`` (with ``path``), ``box-unreadable`` and ``foreign-box`` (an unlanded halt
written on another box). A linked or junctioned warp home blocks the whole call. Fail-closed to
keep: an unreadable tracked index, log, clearable check or ask index deletes nothing. A non-dry-run delete runs only
after ``verify_drain_ordering`` accepts the harvest sha (DR-228 § D2b(vii)).

``PERMANENT_RUN_FILES`` are never removed; ``requirements.md`` is replaced by a shell, only when its
bytes equal the HEAD blob. Each chunk's ask-index rows, shells and tracked deletions land in one
commit or none; a run's untracked files go only after that commit. A run reports
``already_deleted`` once nothing removable is left, its requirements.md is a shell or absent, and
its day index holds its row.
"""

from __future__ import annotations

import json
import os
import re
import stat
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from coordinator_core.distill.run_shell import (
    gather_facts,
    index_file_for,
    indexed_runs,
    is_shell,
    render_index_line,
    render_shell,
)
from coordinator_core.distill.warp_consumed import (
    CANONICAL_LOG_RELPATH,
    CONSUMING_DISPOSITIONS,
    check_wiki_pages,
    classify_runs,
    consumed_run_names,
    held_run_names,
    own_rows,
    read_committed_log_rows,
    read_by_successor,
    read_log_rows,
    record_matches,
    removal_targets,
    wiki_pages,
)
from coordinator_core.atomic_replace import atomic_write_bytes
from coordinator_core.git.git_state import head_blobs
from coordinator_core.group_em import box_registry
from coordinator_core.ipc import register_op
from coordinator_core.locked_write import LockTimeout, held_lock
from coordinator_core.ops._distill_containment import is_link, unsafe_path
from coordinator_core.ops.deletion_journal import DeletionJournal
from coordinator_core.ops.dispatch_emit.kept_work import blob_sha
from coordinator_core.ops.state_commit_policy import is_permanent_run_file
from coordinator_core.session.record_homes import home_dir, home_rel
from coordinator_core.wire_paths import rel_id

_RUN_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_SHELL_STARTED_RE = re.compile(r"^- started: (.+)$", re.MULTILINE)
_PATHSPEC_BYTES_PER_COMMIT = 200_000
_PATHSPEC_BYTES_PER_WRITE = 200
_REQUIREMENTS = "requirements.md"
_UNSAFE = "link-or-outside-repo"
#: Answered in every result; DoE's /distill text tests it to tell this op checks before it deletes.
_CHECKS = ("containment", "box")


@dataclass
class CleanupPlan:
    """Classification of the warp runs. ``blocked`` is a reason when nothing may be deleted;
    ``would_shell`` maps each removable run that gets a shell to its requirements.md HEAD blob."""

    removable: list[str] = field(default_factory=list)
    kept: list[dict[str, str]] = field(default_factory=list)
    already_deleted: list[str] = field(default_factory=list)
    blocked: str | None = None
    would_shell: dict[str, str] = field(default_factory=dict)
    kept_runs_unmatched: list[str] = field(default_factory=list)


def _box_hold(run_dir: Path) -> str | None:
    """``foreign-box`` for a halt another box wrote that has not landed, else None: that box may still hold
    its edits, which no check here can see. A finished run of another box is removed like a local one."""
    records = []
    for name in ("halted.json", "run.json"):
        try:
            data = json.loads((run_dir / name).read_text(encoding="utf-8"))
        except FileNotFoundError:
            data = None
        except (OSError, ValueError):
            return "box-unreadable"
        records.append(data if isinstance(data, dict) else {})
    halt, run = records
    if not halt or halt.get("status") == "landed":
        return None
    box = halt.get("writer_box") or run.get("box_id")
    if not isinstance(box, str) or not box or box_registry.same_box(box, box_registry.LOCAL_BOX_ID):
        return None
    return None if box_registry.is_own_box_id(box) else "foreign-box"


def _is_parked(run_dir: str) -> bool:
    from coordinator_core.ops.dispatch_emit.ask_contract import HALT_PARKED, _read_json_object

    record = _read_json_object(Path(run_dir) / "halted.json") or {}
    return record.get("halted") == HALT_PARKED


def _requirements_bytes(run_dir: str) -> bytes | None:
    try:
        with open(os.path.join(run_dir, _REQUIREMENTS), "rb") as fh:
            return fh.read()
    except FileNotFoundError:
        return None


def _uncommitted(worktree_root: Path, rels: list[str]) -> list[str]:
    """Those of ``rels`` whose bytes on disk are not the HEAD blob."""
    head = head_blobs(worktree_root, rels)
    return [
        rel for rel in rels
        if rel not in head or head[rel][1] != blob_sha((worktree_root / rel).read_bytes())
    ]


def _is_settled(worktree_root: Path, name: str, run_dir: str, days: dict[str, set[str]]) -> bool:
    """Nothing left to do: no removable file, a committed shell (or no requirements.md) and index row.
    Raises OSError/UnicodeDecodeError when a file it needs is unreadable."""
    if removal_targets(run_dir):
        return False
    data = _requirements_bytes(run_dir)
    if data is None:
        day = gather_facts(worktree_root, name, ()).started
        # An undated run without requirements.md lost its date source to an earlier cleanup.
        if day == "unknown":
            return True
    else:
        if not is_shell(data):
            return False
        match = _SHELL_STARTED_RE.search(data.decode("utf-8", errors="replace"))
        day = match.group(1).strip() if match else "unknown"
    if day not in days:
        days[day] = indexed_runs(worktree_root, day)
    if name not in days[day]:
        return False
    if not (worktree_root / ".git").exists():
        return True
    rels = [_part_holding(worktree_root, day, name)]
    if data is not None:
        rels.append(f"{_warp_rel(worktree_root)}/{name}/{_REQUIREMENTS}")
    return not _uncommitted(worktree_root, rels)


def _warp_rel(worktree_root: Path) -> str:
    return os.path.relpath(home_dir(str(worktree_root), "warp"), str(worktree_root)).replace(os.sep, "/")


def _hold_uncommitted(worktree_root: Path, plan: CleanupPlan) -> None:
    """Fill ``would_shell``; keep a run whose unshelled requirements.md differs from HEAD."""
    warp_root = home_dir(str(worktree_root), "warp")
    warp_rel = _warp_rel(worktree_root)
    pending: dict[str, bytes | None] = {}
    for name in plan.removable:
        try:
            data = _requirements_bytes(os.path.join(warp_root, name))
        except OSError:
            pending[name] = None
            continue
        if data is not None and not is_shell(data):
            pending[name] = data
    if not pending:
        return
    head = head_blobs(worktree_root, [f"{warp_rel}/{n}/{_REQUIREMENTS}" for n in pending])
    for name, data in pending.items():
        entry = head.get(f"{warp_rel}/{name}/{_REQUIREMENTS}")
        if data is not None and entry is not None and entry[1] == blob_sha(data):
            plan.would_shell[name] = entry[1]
        else:
            plan.removable.remove(name)
            plan.kept.append({"run": name, "reason": "requirements-uncommitted"})


def plan_cleanup(
    worktree_root: Path, runs: list[str] | None = None, *, check_index: bool = True,
    harvest_sha: str | None = None,
) -> CleanupPlan:
    """Classify the warp runs (all, or the explicitly named ones). Reads the log, the tracked index
    and HEAD in process; spawns nothing and writes nothing."""
    from coordinator_core.ops.cruft_sweep import _tracked_warp_run_names

    plan = CleanupPlan()
    rows = read_committed_log_rows(worktree_root, harvest_sha)
    on_disk = read_log_rows(worktree_root)
    if rows is None or on_disk is None:
        plan.blocked = f"{CANONICAL_LOG_RELPATH} unreadable; nothing deleted"
        return plan
    if bad := unsafe_path(worktree_root, Path(home_dir(str(worktree_root), "warp"))):
        plan.blocked = f"{bad} is a link, a junction or outside the repo; nothing deleted"
        return plan
    if check_index and _tracked_warp_run_names(worktree_root) is None:
        plan.blocked = "git index unreadable; nothing deleted"
        return plan

    consuming = [r for r in rows if r.disposition in CONSUMING_DISPOSITIONS]
    held = held_run_names([*rows, *on_disk])
    classes = classify_runs(str(worktree_root), consuming)
    preserved_names = held | consumed_run_names(r for r in on_disk if r.disposition not in CONSUMING_DISPOSITIONS)
    warp_root = home_dir(str(worktree_root), "warp")
    if runs is None:
        # classify_runs skips symlinked folders; they are still named in ``kept``.
        names = os.listdir(warp_root) if os.path.isdir(warp_root) else []
        linked = {n for n in names if is_link(os.path.join(warp_root, n))}
        wanted = sorted(set(classes) | linked)
    else:
        wanted = sorted(set(runs))
    consumed_names = {n for n in consumed_run_names(consuming) if own_rows(consuming, n)} - held
    days: dict[str, set[str]] = {}

    for name in wanted:
        if not _RUN_NAME_RE.match(name):
            plan.kept.append({"run": name, "reason": "invalid-run-name"})
            continue
        run_dir = os.path.join(warp_root, name)
        if os.path.lexists(run_dir) and (bad := unsafe_path(worktree_root, Path(run_dir))):
            plan.kept.append({"run": name, "reason": _UNSAFE, "path": bad})
            continue
        if name in consumed_names and os.path.isdir(run_dir):
            try:
                settled = _is_settled(worktree_root, name, run_dir, days)
            except (OSError, UnicodeDecodeError):
                return CleanupPlan(blocked="ask index or run record unreadable; nothing deleted")
            if settled:
                plan.already_deleted.append(name)
                continue
        cls = classes.get(name)
        if cls is None:
            if runs is not None and not os.path.isdir(os.path.join(warp_root, name)):
                plan.already_deleted.append(name)
            continue
        if cls == "consumed" and _is_parked(os.path.join(warp_root, name)):
            plan.kept.append({"run": name, "reason": "not-terminal"})
        elif cls == "consumed" and name in held:
            plan.kept.append({"run": name, "reason": "preserved"})
        elif cls == "consumed" and (bad := unsafe_path(worktree_root, Path(run_dir), deep=True)):
            plan.kept.append({"run": name, "reason": _UNSAFE, "path": bad})
        elif cls == "consumed" and (hold := _box_hold(Path(run_dir))):
            plan.kept.append({"run": name, "reason": hold})
        elif cls == "consumed" and (hold := check_wiki_pages(worktree_root, own_rows(consuming, name))[1]):
            plan.kept.append({"run": name, "reason": hold})
        elif cls == "consumed" and not record_matches(run_dir):
            plan.kept.append({"run": name, "reason": "record-stale"})
        elif cls == "consumed":
            plan.removable.append(name)
        elif cls == "not-consumed" and name in preserved_names:
            plan.kept.append({"run": name, "reason": "preserved"})
        else:
            plan.kept.append({"run": name, "reason": cls})
    _keep_listed(worktree_root, plan)
    if plan.blocked:
        return plan
    _keep_unclearable(worktree_root, plan)
    if plan.blocked:
        return plan
    _hold_uncommitted(worktree_root, plan)
    for name in sorted(read_by_successor(worktree_root, set(plan.removable), set(plan.removable))):
        plan.removable.remove(name)
        plan.would_shell.pop(name, None)
        plan.kept.append({"run": name, "reason": "successor-reads-notes"})
    return plan


def _keep_listed(worktree_root: Path, plan: CleanupPlan) -> None:
    """Move each removable run the repo's run list holds to ``kept``. A failed check blocks the plan."""
    if not plan.removable:
        return
    try:
        from coordinator_core.ops import kept_runs

        run_list = kept_runs.open_pass(worktree_root, "warp_consumed_cleanup")
        warp_root = home_dir(str(worktree_root), "warp")
        held = [n for n in plan.removable if run_list.holds(os.path.join(warp_root, n))]
        plan.kept_runs_unmatched = run_list.report()
    except Exception as exc:  # noqa: BLE001 -- invariant: an unanswered check authorises no delete
        plan.blocked = f"run-list check failed; nothing deleted: {exc!r}"
        plan.removable = []
        return
    for name in held:
        plan.removable.remove(name)
        plan.kept.append({"run": name, "reason": "kept-by-run-list"})


def _keep_unclearable(worktree_root: Path, plan: CleanupPlan) -> None:
    """Move each removable run that is not clearable to ``kept``; one bulk call. A failed check
    blocks the plan."""
    if not plan.removable:
        return
    try:
        from coordinator_core.ops.dispatch_emit import run_clearable

        verdicts = run_clearable.clearable_runs(worktree_root, plan.removable)
    except Exception as exc:  # noqa: BLE001 -- an unanswered check authorises no delete
        plan.blocked = f"clearable-run check failed; nothing deleted: {exc!r}"
        plan.removable = []
        return
    plan.removable = []
    for name, verdict in verdicts.items():
        if verdict.clearable:
            plan.removable.append(name)
            continue
        open_reasons = (run_clearable.NOT_ENDED, run_clearable.DRIVER_LIVE, run_clearable.DRIVER_UNKNOWN)
        reason = "not-ended" if verdict.reason in open_reasons else "holds-unlanded-work"
        plan.kept.append({"run": name, "reason": reason})


def _tracked_files_by_run(worktree_root: Path, runs: set[str]) -> dict[str, list[str]] | None:
    """Tracked repo-relative file paths per run, from the index in process; None when unreadable."""
    from coordinator_core.git.git_state import IndexParseError, read_index_paths

    prefix = _warp_rel(worktree_root) + "/"
    try:
        tracked = read_index_paths(worktree_root)
    except (IndexParseError, OSError):
        return None
    out: dict[str, list[str]] = {}
    for entry in tracked:
        if not entry.startswith(prefix):
            continue
        name, sep, _ = entry[len(prefix):].partition("/")
        if sep and name in runs:
            out.setdefault(name, []).append(entry)
    return out


def _chunk_runs(by_run: dict[str, list[str]]) -> list[list[str]]:
    """Runs grouped so one commit's pathspec (deletions, shell and index) stays bounded."""
    chunks: list[list[str]] = []
    current: list[str] = []
    size = 0
    for run in sorted(by_run):
        run_size = sum(len(p) + 1 for p in by_run[run]) + _PATHSPEC_BYTES_PER_WRITE
        if current and size + run_size > _PATHSPEC_BYTES_PER_COMMIT:
            chunks.append(current)
            current, size = [], 0
        current.append(run)
        size += run_size
    if current:
        chunks.append(current)
    return chunks


def _size_of(path: Path) -> int | None:
    try:
        st = os.lstat(path)
    except OSError:
        return None
    return st.st_size if stat.S_ISREG(st.st_mode) else None


def _remove_logged(journal: DeletionJournal, targets: list[Path], root: Path) -> dict:
    """``cruft_sweep._delete_paths_batch`` with a log row ahead of each deletion."""
    from coordinator_core.ops.cruft_sweep import _delete_paths_batch

    journal.before([(t, _size_of(t)) for t in targets])
    gone = _delete_paths_batch(targets, root=root)
    for t in targets:
        journal.after(t, error=None if gone.get(str(t), False) else "still on disk after delete")
    return gone


def _wiki_for(worktree_root: Path, rows: list) -> list[str] | str:
    """The wiki pages a run's content went to, else ``none: <fate>`` for a run owing none."""
    return wiki_pages(worktree_root, rows) or f"none: {rows[0].fate if rows else 'no log row'}"


def _part_holding(worktree_root: Path, day: str, run: str) -> str:
    folder = worktree_root / home_rel("records") / "ask-index" / day[:7]
    for path in sorted(folder.glob(f"{day}*.md")):
        if f"\n| {run} | " in "\n" + path.read_text(encoding="utf-8"):
            return rel_id(path, worktree_root)
    return index_file_for(worktree_root, day, 0)


def _restore(writes: dict[Path, bytes | None], added: dict[Path, list[str]]) -> None:
    """Undo this call's writes; an index part loses only the rows this call appended."""
    for path, prior in writes.items():
        if path in added:
            data = path.read_bytes() if path.exists() else b""
            for line in added[path]:
                data = data.replace(line.encode("utf-8"), b"", 1)
            if prior is None and not data:
                path.unlink(missing_ok=True)
            else:
                atomic_write_bytes(path, data)
        elif prior is None:
            path.unlink(missing_ok=True)
        else:
            atomic_write_bytes(path, prior)


def _write_chunk_records(
    worktree_root: Path,
    chunk: list[str],
    plan: CleanupPlan,
    rows_by_run: dict[str, list],
    writes: dict[Path, bytes | None],
    added_rows: dict[Path, list[str]],
) -> tuple[dict[str, list[str]], set[str], set[str]]:
    """Write the index rows, then the shells, of ``chunk``; every touched path goes into ``writes``
    with its prior bytes before it is written. Returns (rels per run, index rels, shell rels).
    Facts are gathered here, before anything of the run is deleted."""
    warp_root = home_dir(str(worktree_root), "warp")
    warp_rel = _warp_rel(worktree_root)
    run_writes: dict[str, list[str]] = {}
    lines: dict[str, list[str]] = {}
    pending: dict[str, int] = {}
    shells: list[tuple[str, str]] = []
    seen: dict[str, set[str]] = {}
    leftover_rels: set[str] = set()
    for run in chunk:
        run_dir = Path(warp_root) / run
        if not record_matches(run_dir):
            raise OSError(f"{warp_rel}/{run}/ changed since its record was built")
        wiki = _wiki_for(worktree_root, rows_by_run.get(run, []))
        facts = gather_facts(worktree_root, run, wiki)
        day = facts.started
        if day not in seen:
            seen[day] = indexed_runs(worktree_root, day)
        if run in seen[day]:
            index_rel = _part_holding(worktree_root, day, run)
            if _uncommitted(worktree_root, [index_rel]):
                run_writes.setdefault(run, []).append(index_rel)
                leftover_rels.add(index_rel)
        else:
            line = render_index_line(facts)
            size = len(line.encode("utf-8"))
            index_rel = index_file_for(worktree_root, day, size, pending)
            pending[index_rel] = pending.get(index_rel, 0) + size
            lines.setdefault(index_rel, []).append(line)
            run_writes.setdefault(run, []).append(index_rel)
        requirements = f"{warp_rel}/{run}/{_REQUIREMENTS}"
        if run in plan.would_shell:
            now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            shells.append((run, render_shell(facts, index_rel, shelled_at=now)))
        elif (run_dir / _REQUIREMENTS).is_file() and is_shell((run_dir / _REQUIREMENTS).read_bytes()):
            # A shell an interrupted cleanup wrote and never committed.
            if _uncommitted(worktree_root, [requirements]):
                run_writes.setdefault(run, []).append(requirements)
                leftover_rels.add(requirements)

    for rel, added in lines.items():
        path = worktree_root / rel
        prior = path.read_bytes() if path.exists() else None
        writes[path] = prior
        added_rows[path] = added
        path.parent.mkdir(parents=True, exist_ok=True)
        head = prior or b""
        if head and not head.endswith(b"\n"):
            head += b"\n"
        atomic_write_bytes(path, head + "".join(added).encode("utf-8"))

    shell_rels: set[str] = set()
    for run, text in shells:
        path = Path(warp_root) / run / _REQUIREMENTS
        prior = path.read_bytes()
        if blob_sha(prior) != plan.would_shell[run]:
            raise OSError(f"{warp_rel}/{run}/{_REQUIREMENTS} changed during cleanup")
        writes[path] = prior
        atomic_write_bytes(path, text.encode("utf-8"))
        rel = f"{warp_rel}/{run}/{_REQUIREMENTS}"
        shell_rels.add(rel)
        run_writes.setdefault(run, []).append(rel)
    for rel in leftover_rels:
        writes.setdefault(worktree_root / rel, (worktree_root / rel).read_bytes())
    index_rels = set(lines) | {r for r in leftover_rels if not r.endswith(_REQUIREMENTS)}
    shell_rels |= {r for r in leftover_rels if r.endswith(_REQUIREMENTS)}
    return run_writes, index_rels, shell_rels


def _empty_result(dry_run: bool, plan: CleanupPlan, explicit: bool) -> dict[str, Any]:
    refused = list(plan.kept) if explicit else []
    return {
        "dry_run": dry_run,
        "removable": list(plan.removable),
        "kept": list(plan.kept),
        "refused": refused,
        "already_deleted": list(plan.already_deleted),
        "blocked": plan.blocked,
        "would_shell": sorted(plan.would_shell) if dry_run else [],
        "shelled": [],
        "index_paths": [],
        "removed_tracked": [],
        "removed_untracked": [],
        "removed_paths": [],
        "failed": [],
        "checks": list(_CHECKS),
        "kept_runs_unmatched": list(plan.kept_runs_unmatched),
    }


def _drop_unsafe(
    worktree_root: Path, chunk: list[str], by_run: dict[str, list[str]], result: dict[str, Any]
) -> list[str]:
    """``chunk`` without the runs whose folder or tracked files are unsafe to delete; each goes to
    ``failed`` with the offending path."""
    warp_root = Path(home_dir(str(worktree_root), "warp"))
    safe = []
    for run in chunk:
        bad = unsafe_path(worktree_root, warp_root / run, deep=True) or next(
            filter(None, (unsafe_path(worktree_root, worktree_root / p) for p in by_run[run])), None
        )
        if bad is None:
            safe.append(run)
        else:
            result["failed"].append({"path": bad, "reason": _UNSAFE})
    return safe


async def cleanup_consumed_runs(
    worktree_root: Path,
    *,
    dry_run: bool,
    runs: list[str] | None = None,
    harvest_committed_sha: str | None = None,
) -> dict[str, Any]:
    """Classify, and unless ``dry_run`` remove, the consumed terminal warp runs.

    Result keys: dry_run, removable, kept ([{run, reason}]), refused (kept entries the caller named
    explicitly), already_deleted, blocked, would_shell (dry run only), shelled (run names whose
    shell landed), index_paths (ask-index files that landed), removed_tracked, removed_untracked,
    removed_paths (repo-relative tracked files whose deletion landed), failed ([{path, reason}]),
    checks (the pre-delete checks this op runs: ``containment``, ``box``).
    A non-empty journal report adds named_inputs, tracked_deleted or log_unwritable.
    Raises ValueError when a non-dry-run call lacks a verified ``harvest_committed_sha``."""
    explicit = runs is not None
    if not dry_run:
        if not harvest_committed_sha:
            raise ValueError(
                "warp.consumed_cleanup requires harvest_committed_sha unless dry_run: the sha of "
                "the harvest commit that landed the canonical-log rows (DR-228 § D2b(vii))."
            )
        from coordinator_core.ops.distill_apply_disposal import ApplyDisposalError, verify_drain_ordering

        try:
            await verify_drain_ordering(worktree_root, harvest_committed_sha)
        except ApplyDisposalError as exc:
            raise ValueError(str(exc)) from exc

    plan = plan_cleanup(
        worktree_root, runs, check_index=not dry_run, harvest_sha=None if dry_run else harvest_committed_sha
    )
    result = _empty_result(dry_run, plan, explicit)
    if dry_run or plan.blocked or not plan.removable:
        return result

    warp_root = home_dir(str(worktree_root), "warp")
    tracked_by_run = _tracked_files_by_run(worktree_root, set(plan.removable))
    log_rows = read_committed_log_rows(worktree_root, harvest_committed_sha)
    if tracked_by_run is None or log_rows is None:
        result["blocked"] = "git index or distillation log unreadable; nothing deleted"
        return result

    from coordinator_core.ops.distill_apply_disposal import _delete_tracked_and_append_log

    by_run = {
        run: [p for p in tracked_by_run.get(run, []) if not is_permanent_run_file(p)]
        for run in plan.removable
    }
    rows_by_run: dict[str, list] = {}
    for row in log_rows:
        if row.disposition in CONSUMING_DISPOSITIONS:
            for name in (n for n in consumed_run_names([row]) if own_rows([row], n)):
                rows_by_run.setdefault(name, []).append(row)

    log_path = worktree_root / CANONICAL_LOG_RELPATH
    journal = DeletionJournal(worktree_root, "warp_consumed_cleanup", roots=[os.path.relpath(warp_root, worktree_root)])
    try:
        with held_lock(worktree_root / home_rel("records") / "ask-index", holder_label="warp.consumed_cleanup", timeout=60):
            landed_runs: list[str] = []
            try:
                for chunk in _chunk_runs(by_run):
                    # Before the records are written: a shell must not be written through a link.
                    chunk = _drop_unsafe(worktree_root, chunk, by_run, result)
                    if not chunk:
                        continue
                    writes: dict[Path, bytes | None] = {}
                    added_rows: dict[Path, list[str]] = {}
                    try:
                        run_writes, index_rels, shell_rels = _write_chunk_records(
                            worktree_root, chunk, plan, rows_by_run, writes, added_rows
                        )
                    except (OSError, UnicodeDecodeError) as exc:
                        _restore(writes, added_rows)
                        result["failed"].extend(
                            {"path": f"{_warp_rel(worktree_root)}/{r}/", "reason": f"record-write-failed: {exc}"}
                            for r in chunk
                        )
                        continue
                    # Right before the delete. One unsafe run abandons the chunk: its records name every run.
                    safe = _drop_unsafe(worktree_root, chunk, by_run, result)
                    if len(safe) != len(chunk):
                        _restore(writes, added_rows)
                        result["failed"].extend(
                            {"path": f"{_warp_rel(worktree_root)}/{r}/", "reason": "chunk-abandoned"} for r in safe
                        )
                        continue
                    files = [p for r in chunk for p in by_run[r]]
                    journal.before([(worktree_root / p, _size_of(worktree_root / p)) for p in files])
                    try:
                        committed, _dw, _df, failed = await _delete_tracked_and_append_log(
                            worktree_root,
                            [worktree_root / p for p in files],
                            log_path,
                            [],
                            f"distill: remove {len(chunk)} consumed warp run record(s)",
                            extra_writes=writes,
                        )
                    except BaseException as exc:
                        for p in files:
                            if os.path.lexists(worktree_root / p):
                                journal.after(worktree_root / p, error=exc)
                        raise
                    landed = set(committed)
                    for p in files:
                        if p not in landed:
                            journal.after(worktree_root / p, error="deletion was not committed")
                    result["failed"].extend(failed)
                    result["removed_paths"].extend(sorted(landed.intersection(files)))
                    result["index_paths"] = sorted(set(result["index_paths"]) | (landed & index_rels))
                    for r in chunk:
                        own = by_run[r] + run_writes.get(r, [])
                        if not all(p in landed for p in own):
                            continue
                        if any(p in shell_rels for p in own):
                            result["shelled"].append(r)
                        if by_run[r]:
                            result["removed_tracked"].append(r)
                        landed_runs.append(r)
            finally:
                # Checked after the last commit: a revision or note arriving during any commit keeps
                # the run's untracked files.
                leftovers: dict[str, list[Path]] = {}
                for r in landed_runs:
                    run_dir = Path(warp_root) / r
                    if not os.path.lexists(run_dir):
                        continue
                    # The run folder is checked before anything lists through it.
                    bad = unsafe_path(worktree_root, run_dir, deep=True)
                    if bad is None and os.path.isdir(run_dir) and record_matches(run_dir):
                        targets = removal_targets(run_dir)
                        bad = next(filter(None, (unsafe_path(worktree_root, t) for t in targets)), None)
                        if bad is None:
                            leftovers[r] = targets
                    if bad is not None:
                        result["failed"].append({"path": bad, "reason": _UNSAFE})
                gone = _remove_logged(journal, [t for targets in leftovers.values() for t in targets], root=worktree_root)
                for r, targets in leftovers.items():
                    if by_run[r] or not targets:
                        continue
                    if all(gone.get(str(t), False) for t in targets):
                        result["removed_untracked"].append(r)
                    else:
                        result["failed"].append({"path": f"{r}/", "reason": "delete-failed"})
    except LockTimeout as exc:
        result["failed"].append({"path": f"{home_rel('records')}/ask-index", "reason": f"locked: {exc}"})
    finally:
        result.update({k: v for k, v in journal.finish().items() if v})
    return result


@register_op("warp.consumed_cleanup")
async def _handler(params: dict, repo_root: Path | None = None) -> dict:
    """warp.consumed_cleanup handler.

    Params:
        dry_run (bool, default false) — classify only; nothing is written, deleted or committed.
        runs (list[str], optional) — restrict to these run directory names; a named run that is
            not terminal or not consumed is refused with its reason (``refused`` in the result).
        harvest_committed_sha (str, REQUIRED unless dry_run) — drain-ordering gate: must be an
            ancestor of HEAD and touch the canonical log or the wiki tree.

    repo_root (injected by ipc.dispatch_message): git_common_dir of the originating worktree.

    Returns: dry_run, removable, kept, refused, already_deleted, blocked, would_shell, shelled,
    index_paths, removed_tracked, removed_untracked, removed_paths, failed, checks.
    """
    if repo_root is None:
        raise ValueError(
            "warp.consumed_cleanup requires a per-repo dispatch key (_origin_worktree); "
            "repo_root is None. No silent fallback to meta-repo."
        )
    from coordinator_core.ops.fleet._common import main_worktree_root

    runs = params.get("runs")
    if runs is not None and (not isinstance(runs, list) or not all(isinstance(r, str) for r in runs)):
        raise ValueError("warp.consumed_cleanup 'runs' must be a list of run directory names")
    return await cleanup_consumed_runs(
        main_worktree_root(repo_root),
        dry_run=bool(params.get("dry_run", False)),
        runs=runs,
        harvest_committed_sha=params.get("harvest_committed_sha"),
    )
