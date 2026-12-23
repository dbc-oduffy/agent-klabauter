"""warp.consumed_cleanup — remove state/warp run records that distill has consumed.

A run is removable only when it is terminal (``warp_consumed.classify_runs``, not parked) and the
canonical distillation log carries a DISTILLED, PROMOTE or EPHEMERAL row naming the run directory
or a path under it. Every other run is kept with a reason: ``not-terminal``, ``not-consumed``,
``preserved`` (only PRESERVE/SKIP rows name it), or, from ``run_clearable.clearable_runs``,
``holds-unlanded-work`` or ``not-ended``; also ``link-or-outside-repo`` (with ``path``),
``box-unreadable`` and ``foreign-box`` (an unlanded halt written on another box). A linked or junctioned warp
home blocks the whole call. Fail-closed to keep: an unreadable tracked index,
log or clearable check deletes nothing. A non-dry-run delete runs only after ``verify_drain_ordering`` accepts the
harvest sha (DR-228 § D2b(vii)). Tracked files leave in scoped git-rm commits, untracked ones
through ``cruft_sweep._delete_paths_batch``. ``PERMANENT_RUN_FILES`` are never removed; a consumed
run reduced to them reports ``already_deleted``.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from coordinator_core.distill.warp_consumed import (
    CANONICAL_LOG_RELPATH,
    CONSUMING_DISPOSITIONS,
    classify_runs,
    consumed_run_names,
    read_log_rows,
    removal_targets,
)
from coordinator_core.group_em import box_registry
from coordinator_core.ipc import register_op
from coordinator_core.ops._distill_containment import is_link, unsafe_path
from coordinator_core.ops.state_commit_policy import is_permanent_run_file
from coordinator_core.session.record_homes import home_dir

_RUN_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_PATHSPEC_BYTES_PER_COMMIT = 200_000
_UNSAFE = "link-or-outside-repo"
#: Answered in every result; DoE's /distill text tests it to tell this op checks before it deletes.
_CHECKS = ("containment", "box")


@dataclass
class CleanupPlan:
    """Classification of the warp runs. ``blocked`` is a reason when nothing may be deleted."""

    removable: list[str] = field(default_factory=list)
    kept: list[dict[str, str]] = field(default_factory=list)
    already_deleted: list[str] = field(default_factory=list)
    blocked: str | None = None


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
    return None if box_registry.same_box(box, box_registry.local_box_id()) else "foreign-box"


def _is_parked(run_dir: str) -> bool:
    from coordinator_core.ops.dispatch_emit.ask_contract import HALT_PARKED, _read_json_object

    record = _read_json_object(Path(run_dir) / "halted.json") or {}
    return record.get("halted") == HALT_PARKED


def plan_cleanup(
    worktree_root: Path, runs: list[str] | None = None, *, check_index: bool = True
) -> CleanupPlan:
    """Classify the warp runs (all, or the explicitly named ones). Reads the log and the tracked
    index in process; spawns nothing and writes nothing."""
    from coordinator_core.ops.cruft_sweep import _tracked_warp_run_names

    plan = CleanupPlan()
    rows = read_log_rows(worktree_root)
    if rows is None:
        plan.blocked = f"{CANONICAL_LOG_RELPATH} unreadable; nothing deleted"
        return plan
    if bad := unsafe_path(worktree_root, Path(home_dir(str(worktree_root), "warp"))):
        plan.blocked = f"{bad} is a link, a junction or outside the repo; nothing deleted"
        return plan
    if check_index and _tracked_warp_run_names(worktree_root) is None:
        plan.blocked = "git index unreadable; nothing deleted"
        return plan

    consuming = [r for r in rows if r.disposition in CONSUMING_DISPOSITIONS]
    classes = classify_runs(str(worktree_root), consuming)
    preserved_names = consumed_run_names(r for r in rows if r.disposition not in CONSUMING_DISPOSITIONS)
    warp_root = home_dir(str(worktree_root), "warp")
    if runs is None:
        # classify_runs skips symlinked folders; they are still named in ``kept``.
        names = os.listdir(warp_root) if os.path.isdir(warp_root) else []
        wanted = sorted(set(classes) | {n for n in names if is_link(os.path.join(warp_root, n))})
    else:
        wanted = sorted(set(runs))
    consumed_names = consumed_run_names(consuming)

    for name in wanted:
        if not _RUN_NAME_RE.match(name):
            plan.kept.append({"run": name, "reason": "invalid-run-name"})
            continue
        run_dir = os.path.join(warp_root, name)
        if os.path.lexists(run_dir) and (bad := unsafe_path(worktree_root, Path(run_dir))):
            plan.kept.append({"run": name, "reason": _UNSAFE, "path": bad})
            continue
        if name in consumed_names and os.path.isdir(run_dir) and not removal_targets(run_dir):
            plan.already_deleted.append(name)
            continue
        cls = classes.get(name)
        if cls is None:
            if runs is not None and not os.path.isdir(os.path.join(warp_root, name)):
                plan.already_deleted.append(name)
            continue
        if cls == "consumed" and _is_parked(os.path.join(warp_root, name)):
            plan.kept.append({"run": name, "reason": "not-terminal"})
        elif cls == "consumed" and (bad := unsafe_path(worktree_root, Path(run_dir), deep=True)):
            plan.kept.append({"run": name, "reason": _UNSAFE, "path": bad})
        elif cls == "consumed" and (hold := _box_hold(Path(run_dir))):
            plan.kept.append({"run": name, "reason": hold})
        elif cls == "consumed":
            plan.removable.append(name)
        elif cls == "not-consumed" and name in preserved_names:
            plan.kept.append({"run": name, "reason": "preserved"})
        else:
            plan.kept.append({"run": name, "reason": cls})
    _keep_unclearable(worktree_root, plan)
    return plan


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

    warp_rel = os.path.relpath(home_dir(str(worktree_root), "warp"), str(worktree_root)).replace(os.sep, "/")
    prefix = warp_rel + "/"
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
    chunks: list[list[str]] = []
    current: list[str] = []
    size = 0
    for run in sorted(by_run):
        run_size = sum(len(p) + 1 for p in by_run[run])
        if current and size + run_size > _PATHSPEC_BYTES_PER_COMMIT:
            chunks.append(current)
            current, size = [], 0
        current.append(run)
        size += run_size
    if current:
        chunks.append(current)
    return chunks


def _empty_result(dry_run: bool, plan: CleanupPlan, explicit: bool) -> dict[str, Any]:
    refused = list(plan.kept) if explicit else []
    return {
        "dry_run": dry_run,
        "removable": list(plan.removable),
        "kept": list(plan.kept),
        "refused": refused,
        "already_deleted": list(plan.already_deleted),
        "blocked": plan.blocked,
        "removed_tracked": [],
        "removed_untracked": [],
        "removed_paths": [],
        "failed": [],
        "checks": list(_CHECKS),
    }


def _drop_unsafe(
    worktree_root: Path, runs: list[str], by_run: dict[str, list[str]], result: dict[str, Any]
) -> list[str]:
    """``runs`` without those whose folder or tracked files are unsafe to delete; each goes to
    ``failed`` with the offending path."""
    warp_root = Path(home_dir(str(worktree_root), "warp"))
    safe = []
    for run in runs:
        bad = unsafe_path(worktree_root, warp_root / run, deep=True) or next(
            filter(None, (unsafe_path(worktree_root, worktree_root / p) for p in by_run.get(run, ()))), None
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
    explicitly), already_deleted, blocked, removed_tracked, removed_untracked, removed_paths
    (repo-relative tracked files that landed in a commit), failed ([{path, reason}]), checks (the
    pre-delete checks this op runs: ``containment``, ``box``).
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

    plan = plan_cleanup(worktree_root, runs, check_index=not dry_run)
    result = _empty_result(dry_run, plan, explicit)
    if dry_run or plan.blocked or not plan.removable:
        return result

    warp_root = home_dir(str(worktree_root), "warp")
    by_run = _tracked_files_by_run(worktree_root, set(plan.removable))
    if by_run is None:
        result["blocked"] = "git index unreadable; nothing deleted"
        return result

    from coordinator_core.ops.cruft_sweep import _delete_paths_batch

    by_run = {
        run: files
        for run, tracked in by_run.items()
        if (files := [p for p in tracked if not is_permanent_run_file(p)])
    }
    untracked_runs = _drop_unsafe(worktree_root, [r for r in plan.removable if r not in by_run], by_run, result)
    targets = {r: removal_targets(Path(warp_root) / r) for r in untracked_runs}
    gone = _delete_paths_batch([t for r in untracked_runs for t in targets[r]], root=worktree_root)
    for r in untracked_runs:
        if all(gone.get(str(t), False) for t in targets[r]):
            result["removed_untracked"].append(r)
        else:
            result["failed"].append({"path": f"{r}/", "reason": "delete-failed"})

    from coordinator_core.ops.distill_apply_disposal import _delete_tracked_and_append_log

    log_path = worktree_root / CANONICAL_LOG_RELPATH
    for chunk in _chunk_runs(by_run):
        chunk = _drop_unsafe(worktree_root, chunk, by_run, result)
        if not chunk:
            continue
        files = [p for r in chunk for p in by_run[r]]
        committed, _dw, _df, failed = await _delete_tracked_and_append_log(
            worktree_root,
            [worktree_root / p for p in files],
            log_path,
            [],
            f"distill: remove {len(chunk)} consumed warp run record(s)",
        )
        committed_set = set(committed)
        result["failed"].extend(failed)
        result["removed_paths"].extend(sorted(committed_set))
        leftovers: list[Path] = []
        for r in chunk:
            if all(p in committed_set for p in by_run[r]):
                result["removed_tracked"].append(r)
                if _drop_unsafe(worktree_root, [r], {}, result) and os.path.isdir(os.path.join(warp_root, r)):
                    leftovers.extend(removal_targets(Path(warp_root) / r))
        if leftovers:
            _delete_paths_batch(leftovers, root=worktree_root)
    return result


@register_op("warp.consumed_cleanup")
async def _handler(params: dict, repo_root: Path | None = None) -> dict:
    """warp.consumed_cleanup handler.

    Params:
        dry_run (bool, default false) — classify only; nothing is deleted or committed.
        runs (list[str], optional) — restrict to these run directory names; a named run that is
            not terminal or not consumed is refused with its reason (``refused`` in the result).
        harvest_committed_sha (str, REQUIRED unless dry_run) — drain-ordering gate: must be an
            ancestor of HEAD and touch the canonical log or the wiki tree.

    repo_root (injected by ipc.dispatch_message): git_common_dir of the originating worktree.

    Returns: dry_run, removable, kept, refused, already_deleted, blocked, removed_tracked,
    removed_untracked, removed_paths, failed, checks.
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
