"""Engine-side `halted.json` for a finished ask run whose script returned `halted_by` unrecorded.

The script's halt-record commit is token-gated and skipped on some exits, so the run finishes with
`halted_by` returned and the record dir still at stage `minted`. The watcher that sees the finished
run lands the marker itself, as `usage_limit_halt` does. File reads and one atomic write; no spawn.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

from coordinator_core.ops.dispatch_emit import halted_run
from coordinator_core.ops.dispatch_emit.ask_contract import HALT_BLOCKING_FIELD, HALT_BLOCKING_ITEMS_FIELD, HALT_PLAN_FIELD


def _str(value: object) -> Optional[str]:
    return value if isinstance(value, str) and value else None


def _persist_owed(record_dir: Path, halted_by: dict) -> None:
    """Persist `record_dir/manifest.json` `owed[]` through `write_owed_legs` (idempotent; absent or
    unreadable manifest and a write failure are tolerated). Runs before the marker gates so a halt
    already recorded by the script still leaves its owed legs."""
    try:
        manifest = json.loads((record_dir / "manifest.json").read_text(encoding="utf-8"))
        owed = [row for row in manifest.get("owed") or [] if isinstance(row, dict)]
        if not owed:
            return
        from coordinator_core.ops.dispatch_emit.owed_leg_queue import write_owed_legs

        plan = _str(halted_by.get(HALT_PLAN_FIELD)) or _str(manifest.get("plan")) or ""
        write_owed_legs(record_dir.parents[2], record_dir.name, plan, owed)
    except Exception:
        return


def land_returned_halt(record_dir: Path, result: dict, *, launched_at: float) -> Optional[Path]:
    """Persist returned halts and return the new marker, if any, for the watcher's selected run."""
    try:
        if not isinstance(result, dict):
            return None
        rd = Path(record_dir)
        if isinstance(result.get("parent_id"), str) and isinstance(result.get("runs"), list):
            return _land_launcher_halts(rd, result["runs"], launched_at)
        if isinstance(result.get("launchers"), list):
            return _land_multi_repo_halts(rd, result["launchers"], launched_at)
        return _land_one(rd, result, launched_at)
    except Exception:
        return None


def _land_multi_repo_halts(record_dir: Path, launchers: list, launched_at: float) -> Optional[Path]:
    """Land each repo's halted runs in that repo; a multi-repo result never reaches `_land_one` at its top level.
    Returns the selected run's marker, if any. An entry that is malformed or fails is skipped."""
    marker = None
    for entry in launchers:
        try:
            result = entry.get("result") if isinstance(entry, dict) else None
            repo = _str(entry.get("repo")) if isinstance(entry, dict) else None
            if repo is None or not isinstance(result, dict) or not isinstance(result.get("runs"), list):
                continue
            landed = _land_launcher_halts(record_dir, result["runs"], launched_at, root=Path(repo))
            marker = marker or landed
        except Exception:
            continue
    return marker


def _same_root(a: Path, b: Path) -> bool:
    try:
        return a.resolve() == b.resolve()
    except OSError:
        return False


def _land_launcher_halts(
    record_dir: Path, runs: list, launched_at: float, *, root: Optional[Path] = None
) -> Optional[Path]:
    """Land the halted `runs` of one launcher under `root` (default: the root of `record_dir`).

    The selected run is read from `record_dir`'s own root; a run whose repo is another root lands only when its
    submission shares the selected run's `tool_use_id` and script, so no repo this submission did not reach gets a marker."""
    from coordinator_core import warp_live
    from coordinator_core.ops._path_guard import safe_id
    from coordinator_core.ops.dispatch_emit import ask_contract

    own_root = record_dir.parents[2]
    root = own_root if root is None else root
    selected = warp_live._read_json(warp_live._submission_path(own_root, record_dir.name)) or {}
    marker = None
    for entry in runs:
        if not isinstance(entry, dict) or entry.get("status") != "halted" or not isinstance(entry.get("result"), dict):
            continue
        run_id = entry.get("run_id")
        if not isinstance(run_id, str) or not safe_id(run_id):
            continue
        submission = warp_live._read_json(warp_live._submission_path(root, run_id)) or {}
        at = submission.get("submitted_at")
        if run_id == record_dir.name and _same_root(root, own_root):
            marker = _land_one(record_dir, entry["result"], launched_at, sizing_rel=_str(submission.get("sizing_rel")))
        elif (
            isinstance(at, (int, float)) and submission.get("tool_use_id") == selected.get("tool_use_id")
            and warp_live._same_path(submission.get("script_path"), selected.get("script_path"))
        ):
            _land_one(ask_contract.record_dir(root, run_id), entry["result"], at, sizing_rel=_str(submission.get("sizing_rel")))
    return marker


def _fire_id(record_dir: Path, result: dict, halted_by: dict) -> Optional[str]:
    """The fire that returned this halt: the result's own `fire_id`, else the run stage's bound fire."""
    own = _str(result.get("fire_id")) or _str(halted_by.get("fire_id"))
    if own:
        return own
    try:
        stage = json.loads((record_dir / "run-stage.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return _str(stage.get("fire_id")) if isinstance(stage, dict) else None


def _land_one(record_dir: Path, result: dict, launched_at: float, *, sizing_rel: Optional[str] = None) -> Optional[Path]:
    try:
        halted_by = result.get("halted_by")
        halted = _str(halted_by.get("halted")) if isinstance(halted_by, dict) else None
        if halted is None:
            return None
        _persist_owed(record_dir, halted_by)
        evidence = halted_run.nested_refusal_fields(halted_by)
        commit = result.get("halt_commit")
        marker = record_dir / halted_run.HALTED_FILE
        fire_id = _fire_id(record_dir, result, halted_by)
        try:
            current = halted_run.read_strict(record_dir) if marker.exists() else None
        except ValueError:
            current = None
        newer = halted_run.is_new_halt(current, halted, fire_id)
        other_fire = newer and halted_run.is_new_halt(current, current.get("halted") or "", fire_id)
        if marker.exists() and marker.stat().st_mtime >= launched_at and not other_fire:
            if evidence:
                prior = current
                if prior and prior.get("status") == halted_run.STATUS_HALTED and prior.get("halted") == halted:
                    updated = {**prior, **evidence}
                    if updated != prior:
                        halted_run._write(record_dir, updated)
            return None
        if isinstance(commit, dict) and commit.get("committed") is True and not evidence and not newer:
            return None
        blocking = halted_by.get(HALT_BLOCKING_FIELD)
        items = halted_by.get(HALT_BLOCKING_ITEMS_FIELD)
        return halted_run.write_halt_marker(
            record_dir,
            halted=halted,
            sizing_rel=sizing_rel or _str(result.get("sizing")) or _str(halted_by.get("sizing")),
            plan_rel=_str(halted_by.get(HALT_PLAN_FIELD)),
            blocking=tuple(blocking) if isinstance(blocking, list) else None,
            blocking_items=items if isinstance(items, list) else None,
            run_base_sha=_str(halted_by.get(halted_run.HALT_RUN_BASE_FIELD)),
            reason=_str(halted_by.get("reason")),
            next_action=halted_by.get("next_action") if isinstance(halted_by.get("next_action"), dict) else None,
            nested_refusal=evidence,
            fire_id=fire_id,
        )
    except Exception:
        return None
