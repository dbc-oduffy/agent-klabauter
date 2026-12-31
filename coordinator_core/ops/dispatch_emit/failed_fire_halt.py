"""A fire that exits failed leaves a halt record for every run it was driving.

Without this a Workflow that dies mid-run (a worker reply that never parses, an agent that threw) exits
1 with no ``halted.json``: nothing counts it and a resumed run's prior record stays ``resumed``.
``halt_failed_fire`` is the one writer, through ``halted_run.write_halt_marker`` (what a first-time halt
uses): a ``resumed`` marker is replaced by a ``halted`` one naming the new failure; a ``halted`` marker
is left as is; a run with no record dir is not invented, except an emitted research run. The new record is then committed by
``dispatch.terminal_commit`` given ``halted_by``, the call a first halt's next_action makes, so it lands
as the same named-path halt commit and counts in the committed halt tally. Never raises.
"""

from __future__ import annotations

import json
import re
import threading
from pathlib import Path
from typing import Callable, Optional

from coordinator_core.ops.dispatch_emit import halted_run
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

HALT_RUN_FAILED = "run_failed"
#: A research driver exited clean (`not_landed`) without ever writing a run-stage marker: nothing staged, so nothing is resumed.
HALT_DRIVER_EXITED_UNSTAGED = "driver_exited_unstaged"
#: Marker fields only the `driver_exited_unstaged` halt carries; a commit-time rewrite of the marker keeps them.
UNSTAGED_EXTRA_FIELDS = (
    "stage_reached", "exit_receipt", "sizing_rel_absent_reason", "fire_id_absent_reason",
    "owner_session", "owner_host", "owner_absent_reason",
)
#: A driver fire exited `not_landed` after its run reached `stage=staged` bound to that fire: the staged work is kept for a refire.
HALT_DRIVER_EXITED_STAGED_NOT_LANDED = "driver_exited_staged_not_landed"
#: Marker fields only the `driver_exited_staged_not_landed` halt carries; a commit-time rewrite of the marker keeps them.
STAGED_EXTRA_FIELDS = (
    "stage_reached", "staged_at", "bound_fire_id", "registration_generation", "exit_receipt", "sizing_rel_absent_reason",
)
#: Pre-driver record `fire_workflow` writes into the run's record dir (see `workflow_fire.fire`).
FIRE_INTAKE_FILE = "fire-intake.json"
#: A launcher-child script answered `stage_pending` to a driver that never ran its staged twin (a fire with no launcher).
HALT_STAGE_PENDING_UNRESOLVED = "stage_pending_unresolved"
_REASON_MAX = 600
#: A record already halted, or closed out by a landing, is never overwritten by a later failed fire.
_KEEP_STATUSES = (halted_run.STATUS_HALTED, halted_run.STATUS_LANDED, halted_run.STATUS_SUPERSEDED, halted_run.STATUS_CLOSED)


def failed_run_ids(result: object, script: Optional[str]) -> list:
    """Run ids a failed fire drove: the failed children of a launcher result, else the run a digest result names, else the run its script is named for."""
    ids: list = []
    if isinstance(result, dict) and isinstance(result.get("runs"), list):
        ids += [r["run_id"] for r in result["runs"]
                if isinstance(r, dict) and r.get("status") == "failed" and isinstance(r.get("run_id"), str)]
    if not ids and isinstance(result, dict) and isinstance(result.get("run_id"), str):
        ids.append(result["run_id"])
    if not ids and script:
        stem = Path(script).name.split(".workflow")[0].split(".launcher")[0]
        if stem.startswith("warp-"):
            ids.append(stem)
    return ids


def stage_pending_cause(result: object) -> Optional[str]:
    """The named reason a fire that returned an unanswered `stage_pending` halts with: the stage id (manifest handle) and the next action."""
    pending = result.get("stage_pending") if isinstance(result, dict) else None
    if not pending:
        return None
    handle = pending.get("handle") if isinstance(pending, dict) else None
    handle = handle if isinstance(handle, dict) else {}
    stage = f"{handle.get('path')}@{str(handle.get('sha256'))[:12]}"
    twin = pending.get("twin_path") if isinstance(pending, dict) else None
    nxt = (f"fire the staged twin {twin}" if isinstance(twin, str) and twin
           else "refire the run so its stage is restaged")
    return f"stage {stage} was still pending when the script returned; next action: {nxt}"


def landed_whole(record: object, result: object = None) -> Optional[str]:
    """The landed sha when fire *record*'s own landing committed and left no row, path or halt of its run over, else None.

    invariant: the exit criterion's verdict is not asked: landed work is never halted for it nor started again."""
    record = record if isinstance(record, dict) else {}
    landing = record.get("landing")
    result = result if isinstance(result, dict) else record.get("result")
    if not isinstance(landing, dict) or not isinstance(result, dict):
        return None
    if landing.get("committed") is not True or not _str(landing.get("sha")):
        return None
    if any(landing.get(key) for key in ("refused", "halted", "error", "withheld", "ledger_partial")):
        return None
    if any(result.get(key) for key in ("refused", "halted", "halted_by", "error", "withheld", "blocked", "stage_pending", "runs")):
        return None
    owed = {o.get("id") for o in result.get("owed") or () if isinstance(o, dict)}
    if any(row not in owed for row in result.get("incomplete") or ()):
        return None
    return landing["sha"]


def _older_halt(marker: dict, started_at: object) -> bool:
    """True when `marker` is a halt written before the fire that began at `started_at`: it says nothing of how that fire ended.

    trap: a fire of a halted run need not turn the marker to `resumed` first (a run found never dispatched, then started)."""
    from coordinator_core.ops.dispatch_emit.auto_resume_gate import _epoch

    if marker.get("status") != halted_run.STATUS_HALTED or type(started_at) not in (int, float):
        return False
    written = _epoch(marker.get(halted_run.HALTED_AT_FIELD))
    return written is not None and written < started_at


def halt_failed_fire(repo_root: Path, run_ids: list, error: str, commits: Optional[dict] = None,
                     *, halted: str = HALT_RUN_FAILED, marker_only: bool = False,
                     fire_record: Optional[dict] = None, result: object = None, started_at: Optional[float] = None) -> list:
    """Write and commit the halt record for each run; return the ids written. *commits* receives each commit reply.

    A named *halted* cause other than `run_failed` replaces a prior halt that names a different cause: that stale record
    (an adopted `orphaned` halt a refire re-armed) says nothing of why this fire failed, and leaving it commits no halt.
    So is a halt older than the fire (*started_at*, else that of *fire_record*).
    *marker_only* writes the marker and spawns nothing; `commit_written_halt` commits it later.
    A `driver_exited_unstaged` halt takes *fire_record* (the fire that exited) for its receipt, fire id, owner and sizing.
    A run with no resolvable sizing carries the abandon `next_action`; a research run's names the rerun.
    A research run whose *result* is a stage halt or a refused `research.close` gets that halt instead, with or
    without a record dir; the refused-close marker is not committed, as `research.close` leaves its own.
    Any other failure of an undelivered research run is recorded in its `state/warp` dir, created when absent,
    unless *result* is a refused close, whose record is `research.close`'s own.
    """
    from coordinator_core.ops.dispatch_emit import research_close_halt, returned_halt
    from coordinator_core.ops.workflow_fire import fire

    refused_close = isinstance(result, dict) and fire._close_refusal_reason(result) is not None
    written: list = []
    reason = f"fire failed: {error}"[:_REASON_MAX]
    for run_id in run_ids:
        try:
            if research_close_halt.record_returned_refusal(Path(repo_root), run_id, result):
                written.append(run_id)
                continue
            if (returned_halt.research_stage_halt(result, run_id)
                    and returned_halt.origin_research_run(Path(repo_root), run_id)):
                if returned_halt.write_research_stage_halt(Path(repo_root), run_id, result) is None:
                    continue
                written.append(run_id)
                if marker_only:
                    continue
                reply = commit_written_halt(Path(repo_root), run_id)
                if commits is not None:
                    commits[run_id] = reply
                continue
            research = returned_halt.research_state_dir(Path(repo_root), run_id)
            rd = research or record_dir(Path(repo_root), run_id)
            if not rd.is_dir() and (research is None or refused_close or run_delivered(Path(repo_root), run_id)):
                continue
            prior = halted_run._read(rd) or {}
            stale = (halted != HALT_RUN_FAILED and prior.get("status") == halted_run.STATUS_HALTED
                     and prior.get("halted") != halted) or _older_halt(prior, started_at or (fire_record or {}).get("started_at"))
            if prior.get("status") in _KEEP_STATUSES and not stale:
                continue
            unstaged = None
            if fire_record and halted == HALT_DRIVER_EXITED_UNSTAGED:
                unstaged = unstaged_context(Path(repo_root), run_id, fire_record, prior)
            elif fire_record and halted == HALT_DRIVER_EXITED_STAGED_NOT_LANDED:
                unstaged = staged_context(Path(repo_root), run_id, fire_record, prior)
            sizing_rel = ((unstaged or {}).get("sizing_rel") or prior.get("sizing_rel")
                          or _str(_read_intake(rd).get("sizing_rel"))
                          or _token_sizing(Path(repo_root), run_id) or _submission_sizing(Path(repo_root), run_id, rd)
                          or halted_run.bound_sizing_rel(Path(repo_root), run_id))
            origin = returned_halt.origin_research_run(Path(repo_root), run_id) if research else None
            if not sizing_rel and origin and origin != run_id:
                sizing_rel = _submission_sizing(Path(repo_root), origin, record_dir(Path(repo_root), origin))
            action = None
            if sizing_rel:
                from coordinator_core.ops.dispatch_emit.ask_contract import refire_next_action_for

                action = refire_next_action_for(halted, run_id=run_id, sizing_rel=sizing_rel, detail=reason)
            elif research:
                action = _rerun_next_action(run_id, reason)
            else:
                action = _abandon_next_action(run_id, reason)
            if unstaged and not sizing_rel:
                unstaged["extra"]["sizing_rel_absent_reason"] = _SIZING_ABSENT_REASON
            halted_run.write_halt_marker(
                rd, halted=halted, sizing_rel=sizing_rel,
                plan_rel=prior.get(halted_run.HALT_PLAN_FIELD), run_base_sha=prior.get(halted_run.HALT_RUN_BASE_FIELD),
                reason=reason, next_action=action, marker_only=halted == HALT_DRIVER_EXITED_STAGED_NOT_LANDED,
                **({"fire_id": unstaged["fire_id"], "extra": unstaged["extra"]} if unstaged else {}),
            )
            written.append(run_id)
            if marker_only:
                continue
            reply = _commit(Path(repo_root), run_id, prior, reason, halted, action)
        except Exception as exc:
            reply = {"committed": False, "error": f"{type(exc).__name__}: {exc}"}
        if commits is not None and run_id in written:
            commits[run_id] = reply
    return written


def _token_sizing(repo_root: Path, run_id: str) -> Optional[str]:
    """The sizing the run's token record was minted for, else None."""
    from coordinator_core.ops.dispatch_emit import run_token

    rel = (run_token._read_rec(repo_root, run_id) or {}).get("sizing_rel")
    return rel if isinstance(rel, str) and rel else None


def _submission_sizing(repo_root: Path, run_id: str, rd: Path) -> Optional[str]:
    """The `sizing_rel` the run's `submission.json` names, else None (absent, unreadable or not a string).

    Trap: a research pipeline writes it under `scratch/warp/<run>` while `record_dir` resolves `state/warp/<run>`
    (no record file selects scratch), so both dirs are read, the record dir first.
    """
    from coordinator_core.ops.dispatch_emit.pipeline_contract import RUN_DIR_ROOT

    for base in (rd, Path(repo_root) / RUN_DIR_ROOT / run_id):
        try:
            data = json.loads((base / "submission.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        sizing = _str(data.get("sizing_rel")) if isinstance(data, dict) else None
        if sizing:
            return sizing
    return None


_SIZING_ABSENT_REASON = (
    "no sizing_rel in fire-intake.json, the prior halt marker, the run token, the run's submission.json "
    "or the run's run.json"
)


def _str(value: object) -> Optional[str]:
    return value if isinstance(value, str) and value else None


def _read_intake(rd: Path) -> dict:
    """The run's `fire-intake.json` as a dict; `{}` when absent or unreadable."""
    try:
        data = json.loads((rd / FIRE_INTAKE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _rerun_next_action(run_id: str, reason: str) -> dict:
    """The exit action of a research run with no sizing to refire: re-emit it through `research.rerun_emit`."""
    from coordinator_core.ops.dispatch_emit import halt_refire

    return halt_refire.exit_next_action(
        reason=reason,
        route=halt_refire.ROUTE_RESUME,
        call=f"coordinator-invoke research.rerun_emit '{json.dumps({'run_id': run_id})}'",
    )


def _abandon_next_action(run_id: str, reason: str) -> dict:
    """The exit action of an unstaged halt with no sizing to refire: close the run through `dispatch.emit abandon_run`."""
    from coordinator_core.ops.dispatch_emit import halt_refire

    return halt_refire.exit_next_action(
        reason=f"no sizing resolves for the run, so it cannot be refired: {reason}"[:_REASON_MAX],
        route=halt_refire.ROUTE_ABANDON,
        call=f"coordinator-invoke dispatch.emit '{json.dumps({'abandon_run': run_id})}'",
    )


def unstaged_context(repo_root: Path, run_id: str, fire_record: dict, prior: dict) -> dict:
    """What a `driver_exited_unstaged` halt records for *run_id*: `{sizing_rel, fire_id, extra}`.

    `fire-intake.json` is read first for sizing, fire id, caller session and host; the fire record backs each.
    The owner is the firing session, never this process's environment; an absent value is named, not invented.
    """
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage

    rd = record_dir(repo_root, run_id)
    intake = _read_intake(rd)
    stage = read_run_stage(repo_root, run_id) or {}
    fire_id = _str(intake.get("fire_id")) or _str(fire_record.get("fire_id"))
    sizing_rel = (_str(intake.get("sizing_rel")) or _str(prior.get("sizing_rel")) or _token_sizing(repo_root, run_id)
                  or _submission_sizing(repo_root, run_id, rd) or halted_run.bound_sizing_rel(repo_root, run_id))
    extra: dict = {
        "stage_reached": _str(stage.get("stage")) or "none",
        "exit_receipt": {
            "fire_id": fire_id, "exit_code": fire_record.get("exit_code"),
            "outcome_basis": fire_record.get("outcome_basis"), "driver_session_id": fire_record.get("driver_session_id"),
        },
    }
    if not fire_id:
        extra["fire_id_absent_reason"] = "neither the fire record nor fire-intake.json names a fire_id"
    owner = _str(intake.get("caller_session_id")) or _str(fire_record.get("caller_session_id"))
    if owner:
        extra["owner_session"] = owner
        host = _str(intake.get("caller_host")) or _str(fire_record.get("caller_host"))
        if host:
            extra["owner_host"] = host
    else:
        extra["owner_absent_reason"] = (_str(intake.get("caller_absent_reason"))
                                        or "neither the fire record nor fire-intake.json names a caller_session_id")
    return {"sizing_rel": sizing_rel, "fire_id": fire_id, "extra": extra}


def staged_context(repo_root: Path, run_id: str, fire_record: dict, prior: dict) -> dict:
    """What a `driver_exited_staged_not_landed` halt records for *run_id*: `{sizing_rel, fire_id, extra}`.

    The fire is the one the run-stage binds; the exit code is kept as recorded (`None` stays `None`).
    """
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage

    rd = record_dir(repo_root, run_id)
    stage = read_run_stage(repo_root, run_id) or {}
    fire_id = _str(stage.get("fire_id")) or _str(fire_record.get("fire_id"))
    sizing_rel = (_str(_read_intake(rd).get("sizing_rel")) or _str(prior.get("sizing_rel")) or _token_sizing(repo_root, run_id)
                  or _submission_sizing(repo_root, run_id, rd) or halted_run.bound_sizing_rel(repo_root, run_id))
    extra: dict = {
        "stage_reached": _str(stage.get("stage")) or "staged",
        "staged_at": stage.get("staged_at"),
        "bound_fire_id": fire_id,
        "exit_receipt": {
            "fire_id": _str(fire_record.get("fire_id")), "exit_code": fire_record.get("exit_code"),
            "outcome_basis": fire_record.get("outcome_basis"), "driver_session_id": fire_record.get("driver_session_id"),
        },
    }
    generation = _str(stage.get("registration_generation"))
    if generation:
        extra["registration_generation"] = generation
    return {"sizing_rel": sizing_rel, "fire_id": fire_id, "extra": extra}


def staged_not_landed_refusal(repo_root: Path, run_id: str, record: dict) -> Optional[str]:
    """Why *record* (a fire record) does not own a staged, unhalted, unlanded run, else None (a pure query).

    Refuses, in order: the fire is not exited; its outcome is not `not_landed`; exit code 0 (never inferred from an
    absent code, which is admitted); the run-stage is absent or not `staged`; the run-stage binds no fire or another
    one; the marker is already halted or landed; the run has landed products; a different fire of the run is live.
    """
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage
    from coordinator_core.ops.workflow_fire import fire

    if record.get("state") != "exited":
        return "fire not exited"
    if record.get("outcome") != "not_landed":
        return f"outcome {record.get('outcome')} is not not_landed"
    if record.get("exit_code") == 0:
        return "exit code 0 is never halted as a staged failure"
    stage = read_run_stage(repo_root, run_id)
    if not stage or stage.get("stage") != "staged":
        return "run-stage is not staged"
    bound = stage.get("fire_id")
    if not isinstance(bound, str) or not bound:
        return "run-stage binds no fire"
    if bound != record.get("fire_id"):
        return f"run-stage is bound to fire {bound}, not this fire"
    status = (halted_run._read(record_dir(repo_root, run_id)) or {}).get("status")
    if status in _KEEP_STATUSES:
        return f"marker already {status}"
    if _run_has_landed_products(repo_root, run_id):
        return "run landed"
    for other in fire._list_records(fire._registry_dir(str(repo_root))):
        if other.get("run_id") == run_id and other.get("fire_id") != bound and other.get("state") != "exited":
            return f"a newer fire {other.get('fire_id')} of the run is live"
    return None


def _commit(repo_root: Path, run_id: str, prior: dict, reason: str, halted: str = HALT_RUN_FAILED,
            action: Optional[dict] = None) -> dict:
    """Commit the run's halt record through the first-halt route (`dispatch.terminal_commit` + `halted_by`)."""
    from coordinator_core.lifecycle import git_common_dir
    from coordinator_core.ops.dispatch_emit import terminal_commit
    from coordinator_core.ops.dispatch_emit.ask_contract import HALTED_RECORD_PARAM

    halted_by = {"halted": halted, "reason": reason, **({"next_action": action} if action else {})}
    plan = prior.get(halted_run.HALT_PLAN_FIELD)
    if isinstance(plan, str) and plan:
        halted_by[halted_run.HALT_PLAN_FIELD] = plan
    return terminal_commit._handler({"run_id": run_id, HALTED_RECORD_PARAM: halted_by}, repo_root=git_common_dir(repo_root))


UNLANDED_OUTCOMES = ("not_landed", "failed", "denied", "truncated")
COMMIT_FREE_ATTEMPTS = 2
COMMIT_BACKOFF_BASE_SECS = 30.0
COMMIT_BACKOFF_MAX_SECS = 900.0
COMMIT_NOTICE_PERIOD_SECS = 900.0


def commit_backoff_secs(attempts: int) -> float:
    """Seconds a failed halt commit waits before its next try: none for the first `COMMIT_FREE_ATTEMPTS`, then doubling to `COMMIT_BACKOFF_MAX_SECS`; never a stop."""
    extra = int(attempts) - COMMIT_FREE_ATTEMPTS
    if extra <= 0:
        return 0.0
    return min(COMMIT_BACKOFF_BASE_SECS * (2.0 ** min(extra - 1, 20)), COMMIT_BACKOFF_MAX_SECS)

_ENGINE_SESSIONS = frozenset({"pending-oracle", "stranded-wait", "unlanded-ask"})
_SAFE_SESSION = re.compile(r"^[A-Za-z0-9._-]+$")
_HALTED_TOKEN = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
_HALTED_PROSE = re.compile(r"halted_by[`'\":=\s]+([a-z][a-z0-9_-]*)")
_REASON_PROSE = re.compile(r"halt reason is [`']([^`'\n]+)[`']")

_inflight: dict = {}
_inflight_lock = threading.Lock()


def _halt_minted_stage(stage: dict) -> bool:
    """True when a run-stage record was created by its own `halted` stamp (never minted or staged): the session it names is the halt writer's process, not a submitter."""
    return (stage.get("stage") == "halted" and "staged_at" not in stage and "warp_run" not in stage
            and stage.get("started_at") == stage.get("last_activity_at"))


def _usable_session(value: object) -> Optional[str]:
    return value if isinstance(value, str) and value not in _ENGINE_SESSIONS and _SAFE_SESSION.match(value) else None


def submitter_of(repo_root: Path, run_id: str) -> Optional[str]:
    """The session that submitted the run, else None.

    The `caller_session_id` the run's own `fire-intake.json` names comes first (`submission.json` records no
    session); only without one is the run-stage `submitter_session_id`, else `session_id`, read, and never when a
    halt writer created that run-stage (`_halt_minted_stage`). A later halt writer's rewrite of the run-stage
    never retargets the result. None for an engine placeholder or an unsafe id.
    """
    from coordinator_core.ops.dispatch_emit.ask_contract import SUBMITTER_FIELD, read_run_stage
    from coordinator_core.ops.dispatch_emit.pipeline_contract import RUN_DIR_ROOT

    for base in (record_dir(Path(repo_root), run_id), Path(repo_root) / RUN_DIR_ROOT / run_id):
        if found := _usable_session(_read_intake(base).get("caller_session_id")):
            return found
    stage = read_run_stage(Path(repo_root), run_id) or {}
    if not _halt_minted_stage(stage):
        for key in (SUBMITTER_FIELD, "session_id"):
            if found := _usable_session(stage.get(key)):
                return found
    return None


def run_delivered(repo_root: Path, run_id: str) -> bool:
    """True when a research run delivered: `research_finished`, or finished (`finished.md`) with no `ledger-gate.json` at all (a gate not reading ok:true stays undelivered). Never raises."""
    from coordinator_core.ops.dispatch_emit import pipeline_run
    from coordinator_core.ops.dispatch_emit.pipeline_contract import RUN_DIR_ROOT

    try:
        if pipeline_run.research_finished(Path(repo_root), run_id):
            return True
        if pipeline_run.pipeline_run_state(Path(repo_root), run_id) != "finished":
            return False
        run_dir = Path(repo_root) / RUN_DIR_ROOT / run_id
        return not (run_dir / pipeline_run.LEDGER_GATE_NAME).exists()
    except (OSError, ValueError):
        return False


def _json_objects(text: str) -> list:
    found: list = []
    candidates = [text.strip(), *(ln.strip() for ln in text.splitlines() if ln.strip().startswith("{"))]
    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            found.append(parsed)
    return found


def driver_cause(record: dict) -> tuple:
    """`(halted, reason)` the driver's result envelope names for its run, each None when it names none.

    A result that parses as JSON names them as `halted_by` (a token, or `{halted, reason}`) and `reason`; prose
    result text is read for a `halted_by` token and a ``halt reason is `...` `` phrase.
    """
    from coordinator_core.ops.workflow_fire import fire

    text = fire._read_log_window(record.get("log_path") or "")
    envelope = fire._terminal_envelope(text) if text else None
    result = envelope.get("result") if envelope else None
    if not isinstance(result, str):
        return None, None
    halted = reason = None
    for blob in _json_objects(result):
        by = blob.get("halted_by", blob.get("halted"))
        if isinstance(by, dict):
            reason = reason or by.get("reason")
            by = by.get("halted")
        halted = halted or (by if isinstance(by, str) else None)
        reason = reason or blob.get("reason") or blob.get("halt_reason")
    if halted is None and (found := _HALTED_PROSE.search(result)):
        halted = found.group(1)
    if reason is None and (found := _REASON_PROSE.search(result)):
        reason = found.group(1)
    halted = halted if isinstance(halted, str) and _HALTED_TOKEN.match(halted) else None
    return halted, (reason.strip() if isinstance(reason, str) and reason.strip() else None)


SUPERSEDED_BY_FIRE = "superseded-by-fire"


def _run_has_landed_products(repo_root: Path, run_id: str) -> bool:
    """True when the run's run-stage reads landed or complete, or a commit carries its `Run-Id:` trailer."""
    from coordinator_core.git.run import run_git
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage

    if (read_run_stage(repo_root, run_id) or {}).get("stage") in ("landed", "complete"):
        return True
    proc = run_git(["log", "-1", "--format=%H", "--fixed-strings", f"--grep=Run-Id: {run_id}"], cwd=str(repo_root))
    return proc.returncode == 0 and bool(proc.stdout.strip())


def superseding_fire(repo_root: Path, record: dict) -> Optional[str]:
    """The id of a sibling fire of the same run that exited clean while the run shows landed products, else None.

    One fire record is one driver attempt; the run is the parent request. A failed attempt's halt is
    superseded by a clean sibling attempt only when the run's durable products landed.
    """
    from coordinator_core.ops.workflow_fire import fire

    run_id, own = record.get("run_id"), record.get("fire_id")
    if not run_id:
        return None
    siblings = [r for r in fire._list_records(fire._registry_dir(str(repo_root)))
                if r.get("run_id") == run_id and r.get("fire_id") != own and r.get("state") == "exited"
                and r.get("outcome") == "clean"]
    if not siblings or not _run_has_landed_products(repo_root, run_id):
        return None
    return str(sorted(siblings, key=lambda r: str(r.get("fire_id")))[0].get("fire_id"))


def _reconcile_superseded(rd: Path, marker: dict, fire_id: str) -> None:
    """Rewrite a `run_failed` halt through `halted_run.mark_superseded`, recording the sibling fire that landed the run."""
    from datetime import datetime, timezone

    evidence = {"kind": SUPERSEDED_BY_FIRE, "fire_id": fire_id, "at": datetime.now(timezone.utc).isoformat(), "kept_credit": False}
    halted_run.mark_superseded(rd, marker, evidence)


_SUPERSEDED_PREFIX = "superseded by fire "


def _source_only_drained(repo_root: Path, run_id: str, record: dict) -> bool:
    """True when *record* fired the run's source-only source script and the run holds a readable result."""
    from coordinator_core.ops.dispatch_emit import source_only_contract as contract

    fired = record.get("script_path")
    held = contract.read_record(repo_root, run_id).record
    if held is None or not isinstance(fired, str) or not fired:
        return False
    source = held.get("source_script_path") or (None if "source_script_sha256" in held else held["script_path"])
    if not isinstance(source, str) or (Path(repo_root) / fired).resolve() != (Path(repo_root) / source).resolve():
        return False
    try:
        return contract.read_result(repo_root, run_id) is not None
    except contract.SourceOnlyUnreadable:
        return False


def _skip_reason(repo_root: Path, run_id: str, record: Optional[dict] = None, check_live: bool = True) -> Optional[str]:
    """Why a fire's run owes no halt record, else None (a pure query; the caller reconciles a superseded marker): no record dir, already ended or closed out, parked or in a stage wait, still live, chained to a live or minted-unfired child run, or landed by a clean sibling fire (*record* names the failed fire)."""
    from coordinator_core.ops.dispatch_emit import minted_run, stage_wait
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage
    from coordinator_core.warm.live_runs import run_stage_live

    from coordinator_core.ops.dispatch_emit import returned_halt

    rd = record_dir(repo_root, run_id)
    if not rd.is_dir() and returned_halt.research_state_dir(repo_root, run_id) is None:
        return "no record dir"
    if record is not None and _source_only_drained(repo_root, run_id, record):
        return "source-only drained, landing owed"
    marker = halted_run._read(rd) or {}
    status = marker.get("status")
    if record is not None and (status is None or (status == halted_run.STATUS_HALTED and marker.get("halted") == HALT_RUN_FAILED)):
        sibling = superseding_fire(repo_root, record)
        if sibling:
            return f"{_SUPERSEDED_PREFIX}{sibling}"
    if status in _KEEP_STATUSES and not _older_halt(marker, (record or {}).get("started_at")):
        return f"marker already {status}"
    if run_delivered(repo_root, run_id):
        return "research finished"
    stage = read_run_stage(repo_root, run_id) or {}
    if stage.get("stage") in ("landed", "complete"):
        return "run-stage landed"
    if stage_wait.read(repo_root, run_id) is not None:
        return "recorded stage wait"
    # A recent mint belongs to the submitter. It does not keep its exited driver alive.
    if (check_live and record and record.get("state") == "exited" and record.get("execution_started")
            and record.get("fire_id") and stage.get("fire_id")):
        from coordinator_core.ops.workflow_fire import fire

        if stage["fire_id"] != record["fire_id"]:
            return "run-stage bound to another fire"
        if halted_run.fire_live(repo_root, run_id) or fire.live_em_driver(repo_root, run_id):
            return "another driver of the run is live"
    elif check_live and run_stage_live(repo_root, run_id):
        return "run-stage live"
    child = minted_run.pending_chained_child(repo_root, run_id)
    if child:
        return f"chained child {child}"
    return None


def _close_research_parents(root: Path, run_id: str) -> dict:
    """The `close_parent_on_research` result for a `research_finished` run (`{}` for a merely delivered one); never raises."""
    try:
        from coordinator_core.ops.dispatch_emit import pipeline_run, research_parent_close
        from coordinator_core.ops.warp_run_deliverable import record_sizing_rel

        if not pipeline_run.research_finished(root, run_id):
            return {}
        sizing = _submission_sizing(root, run_id, record_dir(root, run_id)) or record_sizing_rel(root, run_id)
        return research_parent_close.close_parent_on_research(root, run_id, sizing) if sizing else {}
    except Exception:  # noqa: BLE001
        return {}


def _driver_result(record: dict) -> dict:
    """The return value a driver fire's log envelope carries, else the record's own `segment_halts`."""
    from coordinator_core.ops.workflow_fire import fire

    text = fire._read_log_window(record.get("log_path") or "")
    result = fire._result_object(fire._terminal_envelope(text) if text else None)
    if result.get("segment_halts") or result.get("halted"):
        return result
    return {"segment_halts": record.get("segment_halts")}


def halt_unlanded_fire(record: dict) -> dict:
    """Halt the run a fire that ended without landing was driving; return the `unlanded_halt` stamp for the fire record.

    Marker only, no spawn: `start_commit` commits it. The stamp names `runs` written, `halted`, `reason` and, when
    nothing was written, `skipped` (or `error`). Never raises.
    """
    from datetime import datetime, timezone

    stamp: dict = {"at": datetime.now(timezone.utc).isoformat(), "runs": []}
    try:
        from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage

        from coordinator_core.ops.dispatch_emit import returned_halt

        root, run_id = Path(record["repo_root"]), record["run_id"]
        if record.get("outcome") == "halted" and returned_halt.research_run_id(run_id):
            result = _driver_result(record)
            # Any other `halted` cause already has its own marker and is no failed-fire kind.
            if not returned_halt.research_stage_halt(result, run_id):
                stamp["skipped"] = "no research stage halt"
                return stamp
            stamp["runs"] = halt_failed_fire(root, [run_id], "halted", marker_only=True, result=result)
            if stamp["runs"]:
                marker = halted_run._read(record_dir(root, run_id)) or {}
                stamp["halted"], stamp["reason"] = marker.get("halted"), marker.get(halted_run.HALT_REASON_FIELD)
            else:
                stamp["skipped"] = "no halt written"
            return stamp
        if record.get("outcome") == "failed" and returned_halt.research_run_id(run_id):
            from coordinator_core.ops.dispatch_emit import research_close_halt
            from coordinator_core.ops.workflow_fire import fire

            text = fire._read_log_window(record.get("log_path") or "")
            returned = fire._result_object(fire._terminal_envelope(text) if text else None)
            if research_close_halt.record_returned_refusal(root, run_id, returned):
                # No `runs`: a halt commit would rewrite the marker without its `failed_close` field.
                stamp["halted"] = research_close_halt.HALT_RESEARCH_CLOSE_FAILED
                stamp["skipped"] = "research.close halt recorded"
                return stamp
        if run_delivered(root, run_id) and not (halted_run._read(record_dir(root, run_id)) or {}).get("status"):
            stamp["skipped"] = "research finished"
            stamp["parents_closed"] = _close_research_parents(root, run_id)
            return stamp
        unstaged = record.get("outcome") == "not_landed" and read_run_stage(root, run_id) is None
        if unstaged and not record_dir(root, run_id).is_dir() and driver_cause(record)[0] is None:
            record_dir(root, run_id).mkdir(parents=True, exist_ok=True)
        staged = (record.get("outcome") == "not_landed"
                  and (read_run_stage(root, run_id) or {}).get("stage") == "staged")
        skip = staged_not_landed_refusal(root, run_id, record) if staged else None
        skip = skip or _skip_reason(root, run_id, record, check_live=not staged)
        if skip:
            stamp["skipped"] = skip
            if skip.startswith(_SUPERSEDED_PREFIX):
                rd = record_dir(root, run_id)
                marker = halted_run._read(rd) or {}
                if marker.get("status") == halted_run.STATUS_HALTED and marker.get("halted") == HALT_RUN_FAILED:
                    _reconcile_superseded(rd, marker, skip[len(_SUPERSEDED_PREFIX):])
            return stamp
        halted, said = driver_cause(record)
        if record.get("failure_subtype") == "login_required":
            from coordinator_core.ops.dispatch_emit.auto_resume_gate import LOGIN_CAUSE

            halted, said = LOGIN_CAUSE, "Claude login required"
        halted = halted or (HALT_DRIVER_EXITED_UNSTAGED if unstaged
                            else HALT_DRIVER_EXITED_STAGED_NOT_LANDED if staged else HALT_RUN_FAILED)
        error = f"the driver ended {record.get('outcome')} without landing: {said or record.get('outcome_basis')}"
        cause = record.get("owner_death_cause")
        owner_lost = isinstance(cause, dict) and bool(cause.get("text"))
        if owner_lost:
            error = f"{cause['text']}; {error}"
        stamp["runs"] = halt_failed_fire(root, [run_id], error, halted=halted, marker_only=True, fire_record=record)
        stamp["halted"] = halted
        if stamp["runs"]:
            stamp["reason"] = (halted_run._read(record_dir(root, run_id)) or {}).get(halted_run.HALT_REASON_FIELD)
        else:
            stamp["skipped"] = "no halt written"
    except Exception as exc:
        stamp["error"] = f"{type(exc).__name__}: {exc}"
    return stamp


def commit_written_halt(repo_root: Path, run_id: str) -> dict:
    """Commit the halt marker already on disk for the run through `_commit`; never raises."""
    try:
        marker = halted_run._read(record_dir(Path(repo_root), run_id)) or {}
        if marker.get("status") != halted_run.STATUS_HALTED:
            return {"committed": False, "error": "no halted marker to commit"}
        return _commit(Path(repo_root), run_id, marker, marker.get(halted_run.HALT_REASON_FIELD) or "",
                       marker.get("halted") or HALT_RUN_FAILED, marker.get(halted_run.HALT_NEXT_ACTION_FIELD))
    except Exception as exc:
        return {"committed": False, "error": f"{type(exc).__name__}: {exc}"}


def start_commit(key: str, repo_root: Path, run_ids: list, stamp: Callable[[dict], None]) -> bool:
    """Commit the runs' halt markers on one daemon thread per *key*; *stamp* receives `{committed, runs, error}`. False when *key* already has one in flight."""
    with _inflight_lock:
        if key in _inflight:
            return False

        def work() -> None:
            try:
                replies = {rid: commit_written_halt(repo_root, rid) for rid in run_ids}
                summary = {
                    "committed": all(r.get("committed") for r in replies.values()),
                    "runs": {rid: {f: r.get(f) for f in ("committed", "sha", "error") if f in r} for rid, r in replies.items()},
                    "error": next((r.get("error") for r in replies.values() if r.get("error")), None),
                }
                stamp(summary)
            except Exception as exc:
                try:
                    stamp({"committed": False, "runs": {}, "error": f"{type(exc).__name__}: {exc}"})
                except Exception:
                    pass
            finally:
                with _inflight_lock:
                    _inflight.pop(key, None)

        _inflight[key] = threading.Thread(target=work, daemon=True, name=f"halt-commit-{key}")
        _inflight[key].start()
    return True


def join_commits(timeout: float = 10.0) -> None:
    """Wait for in-flight commit threads (a test seam)."""
    with _inflight_lock:
        threads = list(_inflight.values())
    for thread in threads:
        thread.join(timeout)
