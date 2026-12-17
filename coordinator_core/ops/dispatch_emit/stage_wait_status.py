"""
coordinator_core.ops.dispatch_emit.stage_wait_status -- ``dispatch.stage_wait_status``, the read-only
view of one parked run's typed blockers and how its wait ended or stands.

Params: ``{run_id}`` xor ``{spool_id}``. A ``spool_id`` names a queued ask-spool entry and replies
``{exit_code, applied: false, spool_id, status: held|ready|fired|attention, blockers: [{kind, ref, state}],
held_s, run_id, fire_id, fire_attempts, fire_failed, flag, on_blocker_dead}``: ``held`` while a blocker lives,
``ready`` once the engine may release it (or has minted it and owes the launch), ``fired`` once the launch
landed, ``attention`` for a never-clearing blocker held for the PM (``flag`` names the PM flag once written).
A withdrawn entry replies ``{exit_code: 0, applied: false, spool_id, status: withdrawn, reason}``.
A ``run_id`` reply is
``{exit_code, applied: false, run_id, status: waiting|resumed|attention|
expired, blockers: [{kind, ref, state}], resumed_by, session, action, sha, waited_s, flag, resume_action,
on_blocker_dead}``. ``resumed_by`` is ``engine`` for a wake or sweep resume (``session`` null, no session
involved) and ``pm`` for a resume after the PM answered an attention flag; ``sha`` is the landed-marker sha
of a ``close_landed`` resume. ``attention`` is a park held for the PM: a dead blocker under
``on_blocker_dead: surface``, never proceeded past. ``expired`` is ``stage_wait.expired`` for an unstarted
wait that is not held for the PM.

Negative-spec:
  - Writes no file: no wake, no sweep, no flag, no spool entry.
  - Unknown or unsafe run id, or a run with no wait record, is a refusal, never a guess; so is a spool id
    that is unsafe, unknown, or a pending entry that was never queued.
  - A dead blocker is reported, never flagged: the PM flag is the drain's write, not this read's.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Optional

from coordinator_core.ipc import register_op
from coordinator_core.ops._path_guard import safe_id
from coordinator_core.ops.dispatch_emit import stage_wait

STAGE_WAIT_STATUS_OP = "dispatch.stage_wait_status"

_STATES = ("live", "cleared", "dead", "pending")


def _err(msg: str) -> dict:
    return {"exit_code": 1, "applied": False, "error": msg}


def _verdict(root: Path, blocker: dict) -> tuple[str, Any]:
    """`blocker_check.evaluate`'s `(state, payload)`; an absent evaluator or a failing check reads `pending`."""
    try:
        from coordinator_core.ops.dispatch_emit import blocker_check

        verdict = blocker_check.evaluate(root, blocker)
    except Exception:  # noqa: BLE001
        return "pending", None
    if isinstance(verdict, tuple) and len(verdict) == 2:
        state, payload = verdict
    elif isinstance(verdict, dict):
        state, payload = verdict.get("state"), verdict.get("payload")
    else:
        state, payload = getattr(verdict, "state", None), getattr(verdict, "payload", None)
    return (state if state in _STATES else "pending"), payload


def _payload_sha(payload: Any) -> Optional[str]:
    sha = payload.get("sha") if isinstance(payload, dict) else payload
    return sha if isinstance(sha, str) and len(sha) == 40 else None


def _running(root: Path, run_id: str) -> bool:
    """True when the run holds a live token or escrow, or its marker no longer reads `halted`; never raises."""
    try:
        from coordinator_core.ops.dispatch_emit import halted_run, run_token
        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

        if run_token.escrowed(root, run_id) is not None:
            return True
        for rec in run_token.live_records(root):
            if rec.get("run_id") == run_id and not run_token._predates_halt(root, rec):
                return True
        marker = halted_run.read_strict(record_dir(root, run_id))
        return isinstance(marker, dict) and marker.get("status") != halted_run.STATUS_HALTED
    except Exception:  # noqa: BLE001
        return False


def _minted_unstarted(root: Path, run_id: str) -> bool:
    """True when the run's `run-stage.json` still reads `minted` with no `staged_at`: its token exists but no
    workflow fired. An absent or unreadable record reads False; never raises."""
    try:
        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

        stage = json.loads((record_dir(root, run_id) / "run-stage.json").read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return False
    return isinstance(stage, dict) and "staged_at" not in stage and stage.get("stage") == "minted"


def _fire_live(root: Path, run_id: str) -> bool:
    """True when the run holds a live token, escrow or non-halted marker and is not still a never-staged minted run."""
    return _running(root, run_id) and not _minted_unstarted(root, run_id)


NOT_STARTED_NOTE = "wake spooled, not started"


def _start_call(root: Path, run_id: str) -> Optional[str]:
    """The call that starts a never-fired minted run, or None when the run is not minted-unstarted."""
    if _minted_unstarted(root, run_id):
        return f"coordinator-invoke dispatch.minted_run '{{\"run_id\":\"{run_id}\",\"action\":\"start\"}}'"
    return None


def _flag_of(root: Path, record: dict) -> Optional[str]:
    flag = record.get("flag")
    if isinstance(flag, str) and flag:
        return flag
    try:
        from coordinator_core.ops.dispatch_emit import pending_oracle

        directory = pending_oracle.flag_path(root, record["run_id"], "x").parent
        found = sorted(directory.glob(f"{record['run_id']}.*.json"))
    except Exception:  # noqa: BLE001
        return None
    return str(found[0]) if found else None


def _spool_entry(base: Path, spool_id: str) -> tuple[Optional[dict], Optional[str], Optional[str]]:
    """`(header, suffix, refusal)` of the spool entry: active state first, then a terminal withdrawal."""
    from coordinator_core.ask_spool import record

    repo = str(base)
    for suffix in (
        record.MINTED_SUFFIX, record.PENDING_SUFFIX, record.CLAIMED_SUFFIX,
        record.WITHDRAWN_SUFFIX, record.LEGACY_WITHDRAWN_SUFFIX,
    ):
        try:
            return record.read_entry(record.entry_path(repo, spool_id, suffix))[0], suffix, None
        except (OSError, ValueError):
            continue
    return None, None, f"dispatch.stage_wait_status: no spool entry {spool_id}"


def _spool_held_status(base: Path, spool_id: str, header: dict, blockers: list) -> tuple[str, Optional[str]]:
    """`(held|ready|attention, flag)` of an unreleased entry, judged as `held.evaluate` does but writing no flag."""
    from coordinator_core.ask_spool import held, record

    dead = [b for b, v in blockers if v == "dead"]
    waiting = any(v not in ("cleared", "dead") for _, v in blockers)
    if dead and header.get("on_blocker_dead") != "proceed":
        flag = None
        try:
            from coordinator_core.ops.dispatch_emit import pending_oracle

            path = pending_oracle.flag_path(base, spool_id, held.FLAG_ROW)
            marker = Path(record.entry_path(str(base), spool_id, held.FLAGGED_SUFFIX))
            idents = held.dead_idents(dead)
            flagged = None
            try:
                flagged = json.loads(marker.read_text(encoding="utf-8")).get("dead")
            except (OSError, ValueError, AttributeError):
                pass
            if flagged == idents and held.flag_closed(path):
                return ("held" if waiting else "ready"), None
            flag = str(path) if path.exists() else None
        except (OSError, ValueError, KeyError):
            pass
        return "attention", flag
    return ("held" if waiting else "ready"), None


def _spool_status(spool_id: str, base: Path, moment: float) -> dict:
    """The queued entry's status: `fired` once the launch landed, `ready` when released or minted and owed its
    launch, `held` while a blocker lives, `attention` for a never-clearing blocker held for the PM."""
    from coordinator_core.ask_spool import record

    header, suffix, refusal = _spool_entry(base, spool_id)
    if header is None:
        return _err(refusal or f"dispatch.stage_wait_status: no spool entry {spool_id}")
    if suffix in (record.WITHDRAWN_SUFFIX, record.LEGACY_WITHDRAWN_SUFFIX):
        return {
            "exit_code": 0, "applied": False, "spool_id": spool_id,
            "status": "withdrawn", "reason": header.get("withdraw_reason"),
        }
    minted = suffix == record.MINTED_SUFFIX
    fire_id = header.get("fired") if minted else None
    if not minted and not header.get("queued"):
        return _err(f"dispatch.stage_wait_status: spool entry {spool_id} was never queued behind a blocker")
    from coordinator_core.ops.dispatch_emit import stage_wait

    blockers: list[dict[str, Any]] = []
    states: list = []
    for blocker in stage_wait.typed_blockers(header):
        state, _ = _verdict(base, blocker)
        blockers.append({"kind": blocker["kind"], "ref": blocker["ref"], "state": state})
        states.append((blocker, state))
    flag = None
    if minted:
        status = "fired" if header.get("fired") else "ready"
    elif header.get("released"):
        status = "ready"
    else:
        status, flag = _spool_held_status(base, spool_id, header, states)
    held_at = header.get("held_at")
    end = header.get("minted_at") if minted and isinstance(header.get("minted_at"), (int, float)) else moment
    return {
        "exit_code": 0,
        "applied": False,
        "spool_id": spool_id,
        "status": status,
        "blockers": blockers,
        "held_s": round(max(0.0, float(end) - float(held_at)), 1) if isinstance(held_at, (int, float)) else None,
        "run_id": header.get("run_id"),
        "fire_id": fire_id if isinstance(fire_id, str) and safe_id(fire_id) else None,
        "fire_attempts": int(header.get("fire_attempts") or 0),
        "fire_failed": header.get("fire_failed"),
        "flag": flag,
        "on_blocker_dead": header.get("on_blocker_dead"),
    }


def _abandoned_reply(run_id: str, view: dict) -> dict:
    """A retired (accepted) abandonment replies status ``none`` with no blockers and no remedy; a deferred reap
    replies status ``deferred`` with its ``remedy``."""
    deferred = view["abandonment"] == "deferred"
    out: dict[str, Any] = {
        "exit_code": 0, "applied": False, "run_id": run_id,
        "status": "deferred" if deferred else "none", "blockers": [],
    }
    if deferred:
        out.update({"abandonment": "deferred", "witness": view.get("witness"), "remedy": view.get("remedy")})
    return out


def stage_wait_status(params: dict, root: Path, now: Optional[float] = None) -> dict:
    """Return the parked run's status, its blockers' states and the resume the engine recorded.

    `spool_id` (xor `run_id`) answers for a queued ask-spool entry instead."""
    run_id = params.get("run_id")
    spool_id = params.get("spool_id")
    if run_id is not None and spool_id is not None:
        return _err("dispatch.stage_wait_status: give run_id or spool_id, not both")
    if spool_id is not None:
        if not isinstance(spool_id, str) or not spool_id or not safe_id(spool_id):
            return _err(f"dispatch.stage_wait_status: spool_id {spool_id!r} is not a single safe path segment")
        return _spool_status(spool_id, Path(root), time.time() if now is None else now)
    if not isinstance(run_id, str) or not run_id or not safe_id(run_id):
        return _err(f"dispatch.stage_wait_status: run_id {run_id!r} is not a single safe path segment")
    base = Path(root)
    from coordinator_core.ops.dispatch_emit import emit_status

    abandoned = emit_status.abandonment_view(base, run_id)
    record = stage_wait.read(base, run_id)
    if abandoned is not None and not (abandoned["abandonment"] == "accepted" and record is not None):
        return _abandoned_reply(run_id, abandoned)
    if record is None:
        return _err(f"dispatch.stage_wait_status: no stage wait record for run {run_id}")
    moment = time.time() if now is None else now
    woken = bool(record.get("started"))
    started = woken and (record.get("resume_action", "refire") != "refire" or _fire_live(base, run_id))
    unstarted_wake = woken and not started
    blockers: list[dict[str, Any]] = []
    sha = record.get("sha") if isinstance(record.get("sha"), str) else None
    dead = False
    for blocker in record["typed_blockers"]:
        state, payload = _verdict(base, blocker)
        blockers.append({"kind": blocker["kind"], "ref": blocker["ref"], "state": state})
        dead = dead or state == "dead"
        if sha is None and not started and state == "cleared" and blocker["kind"] == "run_landed":
            sha = _payload_sha(payload)
    held = record.get("on_blocker_dead", stage_wait.ON_BLOCKER_DEAD[0]) == stage_wait.ON_BLOCKER_DEAD[0]
    if started:
        status = "resumed"
    elif record.get("status") == "attention" or (dead and held):
        status = "attention"
    elif stage_wait.expired(base, run_id, now=moment):
        status = "expired"
    else:
        status = "waiting"
    parked_at = float(record.get("parked_at") or moment)
    ended_at = record.get("resumed_at") or record.get("started_at")
    end = float(ended_at) if started and isinstance(ended_at, (int, float)) else moment
    resumed_by = (record.get("resumed_by") or "engine") if started else None
    extra: dict[str, Any] = {}
    if unstarted_wake and status == "waiting":
        extra = {"note": NOT_STARTED_NOTE}
        call = _start_call(base, run_id)
        if call:
            extra["start_call"] = call
    return {
        **extra,
        "exit_code": 0,
        "applied": False,
        "run_id": run_id,
        "status": status,
        "blockers": blockers,
        "resumed_by": resumed_by,
        "session": None,
        "action": (record.get("action") or record.get("resume_action")) if started else None,
        "sha": sha if started or status == "attention" else None,
        "waited_s": round(max(0.0, end - parked_at), 1),
        "flag": _flag_of(base, record) if status == "attention" or record.get("flag") else None,
        "resume_action": record.get("resume_action"),
        "on_blocker_dead": record.get("on_blocker_dead"),
    }


@register_op(STAGE_WAIT_STATUS_OP)
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "dispatch.stage_wait_status" handler: `stage_wait_status` over the repo root."""
    if repo_root is None:
        return _err("dispatch.stage_wait_status: repo_root is required")
    base = Path(repo_root)
    # trap: the op's `common_dir` scope hands the handler `<repo>/.git`; blocker_check reads run markers under the worktree root.
    return stage_wait_status(params, base.parent if base.name == ".git" else base)
