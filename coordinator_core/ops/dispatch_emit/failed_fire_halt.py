"""A fire that exits failed leaves a halt record for every run it was driving.

Without this a Workflow that dies mid-run (a worker reply that never parses, an agent that threw) exits
1 with no ``halted.json``: nothing counts it and a resumed run's prior record stays ``resumed``.
``halt_failed_fire`` is the one writer, through ``halted_run.write_halt_marker`` (what a first-time halt
uses): a ``resumed`` marker is replaced by a ``halted`` one naming the new failure; a ``halted`` marker
is left as is; a run with no record dir is not invented. The new record is then committed by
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
#: Pre-driver record `fire_workflow` writes into the run's record dir (see `workflow_fire.fire`).
FIRE_INTAKE_FILE = "fire-intake.json"
#: A launcher-child script answered `stage_pending` to a driver that never ran its staged twin (a fire with no launcher).
HALT_STAGE_PENDING_UNRESOLVED = "stage_pending_unresolved"
HALT_DRIVER_EXITED_UNSTAGED = "driver_exited_unstaged"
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


def halt_failed_fire(repo_root: Path, run_ids: list, error: str, commits: Optional[dict] = None,
                     *, halted: str = HALT_RUN_FAILED, marker_only: bool = False,
                     fire_record: Optional[dict] = None, owner_lost: bool = False) -> list:
    """Write and commit the halt record for each run; return the ids written. *commits* receives each commit reply.

    A named *halted* cause other than `run_failed` replaces a prior halt that names a different cause: that stale record
    (an adopted `orphaned` halt a refire re-armed) says nothing of why this fire failed, and leaving it commits no halt.
    *marker_only* writes the marker and spawns nothing; `commit_written_halt` commits it later.
    A `driver_exited_unstaged` halt takes *fire_record* (the fire that exited) for its receipt, fire id, owner and sizing.
    *owner_lost* (a dead headless owner) makes a run with no resolvable sizing carry the abandon `next_action` instead of none.
    """
    written: list = []
    reason = f"fire failed: {error}"[:_REASON_MAX]
    for run_id in run_ids:
        try:
            rd = record_dir(Path(repo_root), run_id)
            if not rd.is_dir():
                continue
            prior = halted_run._read(rd) or {}
            stale = (halted != HALT_RUN_FAILED and prior.get("status") == halted_run.STATUS_HALTED
                     and prior.get("halted") != halted)
            if prior.get("status") in _KEEP_STATUSES and not stale:
                continue
            unstaged = (unstaged_context(Path(repo_root), run_id, fire_record, prior)
                        if halted == HALT_DRIVER_EXITED_UNSTAGED and fire_record else None)
            sizing_rel = ((unstaged or {}).get("sizing_rel") or prior.get("sizing_rel")
                          or _token_sizing(Path(repo_root), run_id) or _submission_sizing(rd))
            action = None
            if sizing_rel:
                from coordinator_core.ops.dispatch_emit.ask_contract import refire_next_action_for

                action = refire_next_action_for(halted, run_id=run_id, sizing_rel=sizing_rel, detail=reason)
            elif unstaged or owner_lost:
                action = _abandon_next_action(run_id, reason)
            if unstaged and not sizing_rel:
                unstaged["extra"]["sizing_rel_absent_reason"] = _SIZING_ABSENT_REASON
            halted_run.write_halt_marker(
                rd, halted=halted, sizing_rel=sizing_rel,
                plan_rel=prior.get(halted_run.HALT_PLAN_FIELD), run_base_sha=prior.get(halted_run.HALT_RUN_BASE_FIELD),
                reason=reason, next_action=action,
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


def _submission_sizing(rd: Path) -> Optional[str]:
    """The `sizing_rel` the run's `submission.json` names, else None (absent, unreadable or not a string)."""
    try:
        data = json.loads((rd / "submission.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return _str(data.get("sizing_rel")) if isinstance(data, dict) else None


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
                  or _submission_sizing(rd) or halted_run.bound_sizing_rel(repo_root, run_id))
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


def submitter_of(repo_root: Path, run_id: str) -> Optional[str]:
    """The session that submitted the run: its run-stage `submitter_session_id`, else `session_id`; None for an engine placeholder or an unsafe id."""
    from coordinator_core.ops.dispatch_emit.ask_contract import SUBMITTER_FIELD, read_run_stage

    stage = read_run_stage(Path(repo_root), run_id) or {}
    for key in (SUBMITTER_FIELD, "session_id"):
        value = stage.get(key)
        if isinstance(value, str) and value not in _ENGINE_SESSIONS and _SAFE_SESSION.match(value):
            return value
    return None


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


def _skip_reason(repo_root: Path, run_id: str, record: Optional[dict] = None) -> Optional[str]:
    """Why a fire's run owes no halt record, else None (a pure query; the caller reconciles a superseded marker): no record dir, already ended or closed out, parked or in a stage wait, still live, chained to a live or minted-unfired child run, or landed by a clean sibling fire (*record* names the failed fire)."""
    from coordinator_core.ops.dispatch_emit import minted_run, stage_wait
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage
    from coordinator_core.warm.live_runs import run_stage_live

    rd = record_dir(repo_root, run_id)
    if not rd.is_dir():
        return "no record dir"
    marker = halted_run._read(rd) or {}
    status = marker.get("status")
    if record is not None and (status is None or (status == halted_run.STATUS_HALTED and marker.get("halted") == HALT_RUN_FAILED)):
        sibling = superseding_fire(repo_root, record)
        if sibling:
            return f"{_SUPERSEDED_PREFIX}{sibling}"
    if status in _KEEP_STATUSES:
        return f"marker already {status}"
    if (read_run_stage(repo_root, run_id) or {}).get("stage") in ("landed", "complete"):
        return "run-stage landed"
    if stage_wait.read(repo_root, run_id) is not None:
        return "recorded stage wait"
    if run_stage_live(repo_root, run_id):
        return "run-stage live"
    child = minted_run.pending_chained_child(repo_root, run_id)
    if child:
        return f"chained child {child}"
    return None


def halt_unlanded_fire(record: dict) -> dict:
    """Halt the run a fire that ended without landing was driving; return the `unlanded_halt` stamp for the fire record.

    Marker only, no spawn: `start_commit` commits it. The stamp names `runs` written, `halted`, `reason` and, when
    nothing was written, `skipped` (or `error`). Never raises.
    """
    from datetime import datetime, timezone

    stamp: dict = {"at": datetime.now(timezone.utc).isoformat(), "runs": []}
    try:
        from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage

        root, run_id = Path(record["repo_root"]), record["run_id"]
        unstaged = record.get("outcome") == "not_landed" and read_run_stage(root, run_id) is None
        if unstaged and not record_dir(root, run_id).is_dir() and driver_cause(record)[0] is None:
            record_dir(root, run_id).mkdir(parents=True, exist_ok=True)
        skip = _skip_reason(root, run_id, record)
        if skip:
            stamp["skipped"] = skip
            if skip.startswith(_SUPERSEDED_PREFIX):
                rd = record_dir(root, run_id)
                marker = halted_run._read(rd) or {}
                if marker.get("status") == halted_run.STATUS_HALTED and marker.get("halted") == HALT_RUN_FAILED:
                    _reconcile_superseded(rd, marker, skip[len(_SUPERSEDED_PREFIX):])
            return stamp
        halted, said = driver_cause(record)
        halted = halted or (HALT_DRIVER_EXITED_UNSTAGED if unstaged else HALT_RUN_FAILED)
        error = f"the driver ended {record.get('outcome')} without landing: {said or record.get('outcome_basis')}"
        cause = record.get("owner_death_cause")
        owner_lost = isinstance(cause, dict) and bool(cause.get("text"))
        if owner_lost:
            error = f"{cause['text']}; {error}"
        stamp["runs"] = halt_failed_fire(root, [run_id], error, halted=halted, marker_only=True, fire_record=record,
                                       owner_lost=owner_lost)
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
