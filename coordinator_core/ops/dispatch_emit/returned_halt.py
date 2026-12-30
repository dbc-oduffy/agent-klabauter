"""Engine-side `halted.json` for a finished run whose script returned a halt unrecorded: an ask run's
`halted_by`, or a research pipeline run's stage-gate halt.

The script's halt-record commit is token-gated and skipped on some exits, so the run finishes with
`halted_by` returned and the record dir still at stage `minted`. The watcher that sees the finished
run lands the marker itself, as `usage_limit_halt` does. File reads and one atomic write; no spawn.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Optional

from coordinator_core.ops.dispatch_emit import halted_run
from coordinator_core.ops.dispatch_emit.ask_contract import HALT_BLOCKING_FIELD, HALT_BLOCKING_ITEMS_FIELD, HALT_PLAN_FIELD


def _str(value: object) -> Optional[str]:
    return value if isinstance(value, str) and value else None


_REASON_MAX = 600
_SCRIPT_SUFFIX = ".workflow.mjs"
_ORIGIN_BRIEF = re.compile(r"(?:^|/)scratch/warp/(pipeline-research-[A-Za-z0-9-]+)/[^/]+$")


def research_run_id(run_id: object, script_path: object = None) -> Optional[str]:
    """The id of a run that can be a research run: *run_id*, or with none given the script's stem; else None.

    `pipeline-research-*` ids and the timestamped ids of a research pipeline (`pipeline-scouts-*`, the form a
    re-run emits) count. A pipeline run emitted on its own matches too; `origin_research_run` tells it apart."""
    from coordinator_core.ops import _research_contract as rc
    from coordinator_core.ops.dispatch_emit.pipeline_contract import RUN_ID_PREFIX
    from coordinator_core.ops.dispatch_emit.research_emit import REPO_COMPARE_PIPELINE

    if not run_id and script_path:
        name = Path(str(script_path)).name
        run_id = name[: -len(_SCRIPT_SUFFIX)] if name.endswith(_SCRIPT_SUFFIX) else None
    if not isinstance(run_id, str):
        return None
    if run_id.startswith(f"{RUN_ID_PREFIX}research-"):
        return run_id
    names = "|".join(map(re.escape, (*rc.PIPELINE_JOBS, rc.PREFLIGHT_PIPELINE, REPO_COMPARE_PIPELINE)))
    return run_id if re.fullmatch(rf"{RUN_ID_PREFIX}(?:{names})-\d{{8}}T\d{{6}}-[0-9a-f]+", run_id) else None


def origin_research_run(root: Path, run_id: str) -> Optional[str]:
    """The `pipeline-research-*` run that *run_id* re-runs: itself, or the run whose scratch dir holds the brief
    its emission receipt names; None for a pipeline run emitted on its own."""
    from coordinator_core.ops.dispatch_emit.pipeline_contract import RUN_DIR_ROOT, RUN_ID_PREFIX

    if research_run_id(run_id) is None:
        return None
    if run_id.startswith(f"{RUN_ID_PREFIX}research-"):
        return run_id
    try:
        path = Path(root) / RUN_DIR_ROOT / f"{run_id}{_SCRIPT_SUFFIX}.emitted.json"
        brief = json.loads(path.read_text(encoding="utf-8")).get("brief")
    except (OSError, ValueError, AttributeError):
        return None
    found = _ORIGIN_BRIEF.search(brief.replace("\\", "/")) if isinstance(brief, str) else None
    return found[1] if found else None


def research_state_dir(root: Path, run_id: str) -> Optional[Path]:
    """``state/warp/<run_id>`` of an emitted research run or re-run, existing or not; None for any other run."""
    from coordinator_core.ops.dispatch_emit import pipeline_run

    if origin_research_run(root, run_id) is None or pipeline_run.emitted_pipeline_run(Path(root), run_id) is None:
        return None
    return pipeline_run.state_run_dir(Path(root), run_id)


def research_close_delivered(result: object) -> bool:
    """True when the return value records a committed close and no `halted_by`: another leg delivered."""
    if not isinstance(result, dict) or isinstance(result.get("halted_by"), dict):
        return False
    closed = result.get("closed")
    if not isinstance(closed, dict) or closed.get("committed") is not True:
        return False
    return closed.get("exit_code") in (None, 0)


def research_stage_halt(result: object, run_id: object) -> Optional[dict]:
    """`{stage, reason}` when a research run's return value is a composed stage-gate or research-belt halt, else None.

    The composed shapes are a top-level `halted` beside `results` with `decision_required` (stage gate) or
    `research_belt` (belt), and `segment_halts` entries (a `skipped` one is not a cause). A `halted_by` return,
    a `closed` record (committed or refused) and free schema data are not stage halts.
    """
    if research_run_id(run_id) is None or not isinstance(result, dict):
        return None
    if isinstance(result.get("halted_by"), dict) or result.get("refused"):
        return None
    closed = result.get("closed")
    if isinstance(closed, dict):
        return None
    entries = result.get("segment_halts")
    belt = isinstance(result.get("research_belt"), dict)
    whole_run = isinstance(result.get("results"), list) and ("decision_required" in result or belt)
    segment = next(
        (e for e in entries if isinstance(e, dict) and not e.get("skipped") and _str(e.get("halted"))), None
    ) if isinstance(entries, list) else None
    cause = result if whole_run and (segment is None or _str(result.get("halted"))) else segment
    if cause is None:
        return None
    stage = _str(cause.get("halted"))
    if stage is None:
        return None
    decision = cause.get("decision_required") or cause.get("reason")
    if isinstance(decision, list):
        decision = "; ".join(str(d) for d in decision)
    reason = f"research stage {stage} halted: {decision or 'no decision_required text returned'}"
    return {"stage": stage, "reason": reason[:_REASON_MAX]}


def write_research_stage_halt(repo_root: Path, run_id: str, result: object) -> Optional[Path]:
    """Write `state/warp/<run_id>/halted.json` for a stage-halted research run; return its path, else None.

    None for a run that is neither a research run nor a re-run of one, is not emitted, has delivered, or whose
    marker is already halted, landed, closed or superseded. Marker only: no run-stage stamp, no resume build,
    no spawn.
    """
    stage_halt = research_stage_halt(result, run_id)
    if stage_halt is None:
        return None
    from coordinator_core.ops.dispatch_emit import failed_fire_halt, halt_refire, pipeline_run

    root = Path(repo_root)
    origin = origin_research_run(root, run_id)
    if origin is None:
        return None
    if pipeline_run.emitted_pipeline_run(root, run_id) is None or failed_fire_halt.run_delivered(root, run_id):
        return None
    record_dir = pipeline_run.state_run_dir(root, run_id)
    prior = halted_run._read(record_dir) or {}
    if prior.get("status") in (
        halted_run.STATUS_HALTED, halted_run.STATUS_LANDED, halted_run.STATUS_SUPERSEDED, halted_run.STATUS_CLOSED,
    ):
        return None
    sizing_rel = (failed_fire_halt._submission_sizing(root, run_id, record_dir)
                  or failed_fire_halt._token_sizing(root, run_id)
                  or failed_fire_halt._submission_sizing(root, origin, pipeline_run.state_run_dir(root, origin)))
    call = f"coordinator-invoke research.rerun_emit '{json.dumps({'run_id': run_id})}'"
    reason = stage_halt["reason"]
    return halted_run.write_halt_marker(
        record_dir,
        halted=stage_halt["stage"],
        sizing_rel=sizing_rel,
        reason=reason,
        next_action=halt_refire.exit_next_action(reason=reason, route=halt_refire.ROUTE_RESUME, call=call),
        marker_only=True,
    )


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
