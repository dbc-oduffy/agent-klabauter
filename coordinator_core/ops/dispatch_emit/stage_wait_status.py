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
expired, blockers: [{kind, ref, state, paths?}], resumed_by, session, action, sha, waited_s, flag, resume_action,
on_blocker_dead, note?, start_call?, start_refusal?, park_reason?}``. While the wait is not resumed, ``blockers`` also lists
every live run ``parked_overlap.held_by`` finds holding the waiter, with the overlapping ``paths`` when known.
``start_call`` is offered for a woken, unfired run only when no blocker is live or pending and the overlap read
succeeded; a ``wake spooled, not started`` reply carries exactly one of ``start_call`` and ``start_refusal``. A call
handed out within ``HANDOUT_WINDOW_S`` is not offered again: ``start_handed_out_at`` and ``start_offered_again_at`` say when.
``note`` says why a start is absent or owed. ``park_reason`` is on every waiting, expired and attention reply.
``resumed_by`` is ``engine`` for a wake or sweep resume (``session`` null, no session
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


def _launched(root: Path, run_id: str) -> bool:
    """True when a record shows the run launched since its start was asked for (the open resume request, else the halt
    marker's write): a live fire, a stage past `minted` stamped since, a run token redeemed since, or a token record
    that could not be read: it may be that redeemed one."""
    from coordinator_core.ops.dispatch_emit import halted_run, run_token
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage, record_dir

    def written(path: Optional[Path]) -> float:
        try:
            return path.stat().st_mtime if path else 0.0
        except OSError:
            return 0.0

    if halted_run.fire_live(root, run_id):
        return True
    rd = record_dir(root, run_id)
    since = halted_run._resume_requested_at(rd)
    if since is None:
        since = written(rd / halted_run.HALTED_FILE)
    stage = (read_run_stage(root, run_id) or {}).get("stage")
    if stage != "minted" and halted_run._stage_stamped_since(root, run_id, since):
        return True
    # trap: `release` renames the claim back to the live record, so a redeemed token may sit in either.
    for claimed in (True, False):
        record = run_token._read_rec(root, run_id, claimed=claimed) or {}
        if run_token.is_unreadable(record):
            return True
        at = record.get("claimed_at")
        if isinstance(at, (int, float)) and at >= since:
            return True
    spent = written(run_token._record_path(root, run_id, spent=True))
    return spent > 0 and spent >= since


def _start_owed(root: Path, run_id: str) -> bool:
    """True only on positive evidence that nothing was launched: the marker reads `halted`, or `resumed` with its resume
    request still open (`supersede_if_resume_fire_live` and `mark_resumed_executing` close it), and `_launched` finds
    nothing. A `resumed` marker with no open request is never owed a start, however quiet the run is."""
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    rd = record_dir(root, run_id)
    status = (halted_run.read_strict(rd) or {}).get("status")
    if status != halted_run.STATUS_HALTED and not (
        status == halted_run.STATUS_RESUMED and halted_run._resume_requested_at(rd) is not None
    ):
        return False
    return not _launched(root, run_id)


def _running(root: Path, run_id: str) -> bool:
    """True unless the run is owed a start (`_start_owed`); a `halted` run nobody handed a resume command also reads
    running while it holds an escrow or a token minted after its halt. A run with no marker reads by its token and
    launch records; an unreadable marker reads running. Never raises."""
    try:
        from coordinator_core.ops.dispatch_emit import halted_run, run_token
        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

        rd = record_dir(root, run_id)
        marked = halted_run.read_strict(rd) is not None
        if marked and not _start_owed(root, run_id):
            return True
        if marked and halted_run._resume_requested_at(rd) is not None:
            return False
        if run_token.escrowed(root, run_id) is not None:
            return True
        live = run_token.live_record(root, run_id)
        if live is not None and not run_token._predates_halt(root, live):
            return True
        return not marked and _launched(root, run_id)
    except Exception:  # noqa: BLE001
        return True


def _minted_unstarted(root: Path, run_id: str) -> bool:
    """True when the run's `run-stage.json` still reads `minted` with no `staged_at` and nothing shows a launch: its
    token exists but no workflow fired. An absent or unreadable record reads False; never raises."""
    try:
        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

        stage = json.loads((record_dir(root, run_id) / "run-stage.json").read_text(encoding="utf-8"))
        return (
            isinstance(stage, dict) and "staged_at" not in stage and stage.get("stage") == "minted"
            and not _launched(root, run_id)
        )
    except Exception:  # noqa: BLE001
        return False


def _fire_live(root: Path, run_id: str) -> bool:
    """True when the run holds a live token, escrow or non-halted marker and is not still a never-staged minted run."""
    return _running(root, run_id) and not _minted_unstarted(root, run_id)


NOT_STARTED_NOTE = "wake spooled, not started"
HELD_NOTE = "held by a live run, not startable"
UNREAD_NOTE = "overlap with live runs unread, not startable yet"
_HOLDING_STATES = ("live", "pending")


def _merge_holders(root: Path, run_id: str, record: dict, blockers: list[dict]) -> bool:
    """Fold `parked_overlap.held_by` rows into `blockers` by (kind, ref), adding `paths` when known.

    False when the overlap read failed."""
    from coordinator_core.ops.dispatch_emit import parked_overlap

    rows = {(row["kind"], row["ref"]): row for row in blockers}
    unread: list = []
    for holder in parked_overlap.held_by(root, run_id, record, unread=unread):
        key = (holder["kind"], holder["ref"])
        row = rows.get(key)
        if row is None:
            row = rows[key] = {"kind": holder["kind"], "ref": holder["ref"]}
            blockers.append(row)
        row["state"] = holder["state"]
        if holder["paths"]:
            row["paths"] = holder["paths"]
    return not unread


def _park_reason(record: dict, blockers: list[dict], status: str, overlap_read: bool) -> str:
    """One sentence saying why the run is still parked, from the reply's blocker rows."""
    holders = [b for b in blockers if b["state"] in _HOLDING_STATES]
    recorded = [b for b in stage_wait.recovery_blockers(record) if isinstance(b, dict) and b.get("ref")]
    overlap = "no live run overlaps the writes" if overlap_read else "the overlap with live runs could not be read"
    if holders:
        named = "; ".join(
            f"{b['ref']} ({b['state']}" + (f", overlapping {', '.join(b['paths'])}" if b.get("paths") else "") + ")"
            for b in holders
        )
        reason = f"held by {named}"
        if record.get("reason"):
            reason += f"; recorded reason: {record['reason']}"
        if not overlap_read:
            reason += f"; {overlap}"
        return reason
    if not recorded and not blockers:
        return f"no blocker is recorded and {overlap}"
    if record.get("started"):
        ended = ", ".join(sorted({b["ref"] for b in recorded}))
        return f"blockers ended ({ended}), {overlap}, the wake is spooled but not started"
    if blockers:
        states = ", ".join(f"{b['ref']} is {b['state']}" for b in blockers)
    else:
        states = ", ".join(sorted({b["ref"] for b in recorded})) + " dropped"
    unread = "" if overlap_read else f"; {overlap}"
    if status == "attention":
        return f"no live blocker ({states}){unread}; held for the PM"
    if status == "expired":
        return f"no live blocker ({states}){unread}; the wait deadline has passed"
    sweep = "the next sweep starts it" if overlap_read else "the next sweep with a good read starts it"
    return f"no live blocker ({states}){unread}; {sweep}"


def _engine_ask_call(args: dict) -> tuple[Optional[str], Optional[str]]:
    """`(call, refusal)`: the engine-ask submit of `args` as the calling host runs it."""
    from coordinator_core.ops.dispatch_emit import halt_refire
    from coordinator_core.session.caller_env import effective_caller_env

    host = halt_refire.detect_host(effective_caller_env())
    call = f'Workflow({{name: "coordinator:engine-ask", args: {json.dumps(args)}}})'
    if host is None:
        return call, None
    session = _caller_session()
    if not session:
        # `identity_refusal` reads this process's env, which in a warm server is not the caller's.
        return None, halt_refire.identity_refusal(host) or f"identity-unresolved: session_id missing for the {host} submit"
    return halt_refire.host_native_call(call, host, session), None


def _caller_session() -> Optional[str]:
    from coordinator_core.git.agent_provenance import UNKNOWN, detect_agent_provenance
    from coordinator_core.session.caller_env import effective_caller_env

    prov = detect_agent_provenance(effective_caller_env())
    return prov.session if prov is not None and prov.session and prov.session != UNKNOWN else None


def _open_handout(root: Path, run_id: str) -> Optional[dict]:
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.ops.dispatch_emit.halt_resume_record import open_handout

    return open_handout(record_dir(root, run_id))


def _resume_call(root: Path, run_id: str) -> Optional[str]:
    """The resume call of a run owed a start (`_start_owed`), when `dispatch.resume_paused` would accept it, else None."""
    from coordinator_core.ops.dispatch_emit.halt_pauses import resume_gate_refusal
    from coordinator_core.ops.dispatch_emit.run_exit import CALL_RESUME, working_exit

    if not _start_owed(root, run_id) or resume_gate_refusal(root, run_id) is not None:
        return None
    exit_ = working_exit(root, run_id)
    return exit_["command"] if exit_["call"] == CALL_RESUME else None


def _requested_resume_call(root: Path, run_id: str) -> Optional[str]:
    """`_resume_call` of a run whose resume was already asked for, else None."""
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    if halted_run._resume_requested_at(record_dir(root, run_id)) is None:
        return None
    return _resume_call(root, run_id)


def _minted_start_call(run_id: str) -> str:
    return f"coordinator-invoke dispatch.minted_run '{{\"run_id\":\"{run_id}\",\"action\":\"start\"}}'"


def _start_call(root: Path, run_id: str) -> Optional[str]:
    """The start call a message to another session carries, so it names no host or session of this process
    (`_start_offer` does); None when the run has none or its call is already handed out. Never raises."""
    try:
        if _open_handout(root, run_id) is not None:
            return None
        return _minted_start_call(run_id) if _minted_unstarted(root, run_id) else _resume_call(root, run_id)
    except Exception:  # noqa: BLE001 -- the message goes out without a call
        return None


def _start_offer(root: Path, run_id: str) -> tuple[Optional[str], Optional[str]]:
    """`(start_call, refusal)` for a woken, unstarted run: the one call that starts it under its own id, or why no
    call would. A resume already asked for keeps its `dispatch.resume_paused` call; any other halted run resumes by
    `resume_run_id`. A never-fired minted run is re-sent by its sizing only while its held token makes that submit
    answer this run (a resend, or a stranded mint); one that records no sizing starts by `dispatch.minted_run`.
    Writes nothing."""
    from coordinator_core import warp_live
    from coordinator_core.ops.dispatch_emit import halted_run, op, resume_gate, run_hold, run_token
    from coordinator_core.warm import live_runs

    repo = str(root.resolve())
    if run_hold.blocks_launch(root, run_id):
        return None, "the run carries a PM hold; a start is refused until the hold is cleared"
    if _minted_unstarted(root, run_id):
        sizing = (run_token._read_rec(root, run_id) or {}).get("sizing_rel") or run_token._ask_dir_sizing(root, run_id)
        if not sizing:
            return _minted_start_call(run_id), None
        if not (root / sizing).is_file():
            return None, f"the run's sizing {sizing} is missing"
        stranded = run_token._never_fired_minted(root, run_id) and warp_live.minted_only_stranded(root, run_id)
        if not stranded and op._resend_holder(root, sizing, None) != run_id:
            return None, (
                f"the run is minted and holds no resendable script for {sizing}, so a submit of that sizing "
                "would not start this run"
            )
        return _engine_ask_call({"sizing": sizing, "repo": repo})
    requested = _requested_resume_call(root, run_id)
    if requested:
        return requested, None
    sizing, why = halted_run.named_halt_sizing(root, run_id)
    if why:
        return None, why
    if not (root / sizing).is_file():
        return None, f"the run's sizing {sizing} is missing"
    if live_runs.run_is_live(root, run_id):
        return None, "the run is already live; wait for its completion notification"
    try:
        resume_gate.check_resume(root, run_id, _caller_session(), None)
    except resume_gate.ResumeRefused as exc:
        return None, str(exc)
    return _engine_ask_call({"sizing": sizing, "resume_run_id": run_id, "repo": repo})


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
    overlap_read = started or _merge_holders(base, run_id, record, blockers)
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
    woke_by = "pm" if record.get("pm_resolved") else "engine"
    resumed_by = (record.get("resumed_by") or woke_by) if started else None
    extra: dict[str, Any] = {}
    if status != "resumed":
        if any(b["state"] in _HOLDING_STATES for b in blockers):
            extra["note"] = HELD_NOTE
        elif not overlap_read:
            extra["note"] = UNREAD_NOTE
        elif unstarted_wake and status == "waiting":
            extra["note"] = NOT_STARTED_NOTE
            handed = _open_handout(base, run_id)
            if handed is not None:
                from coordinator_core.ops.dispatch_emit.halt_resume_record import HANDOUT_WINDOW_S, handout_utc

                at, again = handout_utc(handed["at"]), handout_utc(handed["at"] + HANDOUT_WINDOW_S)
                extra.update(start_handed_out_at=at, start_offered_again_at=again)
                extra["note"] += f"; start call handed out at {at}, no launch stamped yet; offered again at {again}"
                call, refusal = None, f"the start call was handed out at {at}; it is offered again at {again}"
            else:
                try:
                    call, refusal = _start_offer(base, run_id)
                except Exception as exc:  # noqa: BLE001 -- a status read answers with the cause, never raises
                    call, refusal = None, f"the start check failed: {type(exc).__name__}: {exc}"
            if call:
                extra["start_call"] = call
            else:
                extra["start_refusal"] = refusal
        extra["park_reason"] = _park_reason(record, blockers, status, overlap_read)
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
