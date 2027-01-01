"""
coordinator_core.ops.group_em_roll_call -- JSON-RPC "groupem.roll_call",
"groupem.roll_call_reply" and "groupem.roll_call_status".

Purpose: thin veneers over `coordinator_core.group_em.roll_call` (addressee resolution, the
templated ask, the per-id record under the group-em home) and `roll_call_deliver.launch` (one
detached local and far delivery worker). Mirrors `group_em_idle_report`'s registration convention.

Self-registration: importing this module registers the three ops as a side-effect. Registered in
`coordinator_core/ops/__init__.py`, `_registry_map.py`'s `OP_MODULE_MAP`, `op_scopes.py` (scope
"none" -- same resolution story as `groupem.idle_report`) and `authz/classification.py`.

Negative-spec:
    - Never delivers inside the op: the worker does, to local and far addressees, detached and not awaited.
    - Never SendMessages: local delivery is a mailbox append or a bridge route in the worker.
    - `dry_run` writes the record and launches nothing.
    - `groupem.roll_call_status` only reads.
"""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Optional

from coordinator_core.group_em import gem_home, roll_call
from coordinator_core.ipc import CallerFacingValidationError, register_op


FORWARD_TIMEOUT_S = 15.0
OP_BUDGET_S = 28.0
BUSY_RETRY_S = 0.5
HELD_SEND_CAP = 8
_NO_BOX_HAD_IT = "forward_no_box_had_the_roll_call"
ERROR_TEXT_MAX = 300
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def _str(op: str, p: dict, key: str, *, required: bool = False) -> Optional[str]:
    value = p.get(key)
    if value is None:
        if required:
            raise CallerFacingValidationError(f"{op}: {key} (string) is required")
        return None
    if not isinstance(value, str) or not value.strip():
        raise CallerFacingValidationError(f"{op}: {key} must be a non-empty string")
    return value


def _required(op: str, p: dict, key: str) -> str:
    value = _str(op, p, key, required=True)
    assert value is not None
    return value


def _checked_id(op: str, roll_call_id: str) -> str:
    try:
        roll_call.record_path(roll_call_id)
    except ValueError as exc:
        raise CallerFacingValidationError(f"{op}: {exc}") from exc
    return roll_call_id


@register_op("groupem.roll_call")
def _groupem_roll_call(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "groupem.roll_call" handler; an internal and recovery op (the operator action is
    `groupem.roll_call_start`).

    Params (all optional):
        caller_session_id (str) -- excluded from the addressees; must be the live Group EM
            holder's session (`gem_home.gem_holder()`), defaulting to the current session. A
            mismatch or no live holder returns `{ok: False, reason: "not_group_em"}` and writes no
            record and launches nothing; an existing `roll_call_id` is still gated.
        roll_call_id (str) -- defaults to a fresh `rc-<stamp>-<hex>`; an id already on disk
            returns its record's addressees and launches nothing.
        note (str) -- appended to the templated ask.
        deadline_minutes (number > 0) -- check-in reply deadline; default 60.
        scout_deadline_minutes (number > 0) -- scout reply deadline; default twice deadline_minutes.
        dry_run (bool) -- write the record, launch no worker, deliver nothing.
        repo_root (str) -- repo whose peer roster is read; defaults to the process cwd.

    Returns: `{ok: False, reason: "not_group_em"}` for a non-holder, else {roll_call_id, text,
    local: [{session_id, name}], far: [{key, box_id, name}],
    excluded: [{key, reason}], record_path, deadline, dry_run, delivery} where `delivery` is the
    worker launch result (`{launched, pid | reason}`); the worker delivers to `local` and `far` and
    records one `deliveries` row per addressee key.
    """
    p = params if isinstance(params, dict) else {}
    op = "groupem.roll_call"
    minutes = p.get("deadline_minutes")
    if minutes is not None and (
        isinstance(minutes, bool) or not isinstance(minutes, (int, float)) or minutes <= 0
    ):
        raise CallerFacingValidationError(f"{op}: deadline_minutes must be a positive number")
    scout_minutes = p.get("scout_deadline_minutes")
    if scout_minutes is not None and (
        isinstance(scout_minutes, bool) or not isinstance(scout_minutes, (int, float)) or scout_minutes <= 0
    ):
        raise CallerFacingValidationError(f"{op}: scout_deadline_minutes must be a positive number")
    dry_run = bool(p.get("dry_run"))
    caller = _str(op, p, "caller_session_id")
    if caller is None:
        from coordinator_core.ops.session_context import resolve_current_session_id

        caller = resolve_current_session_id() or None
    holder = gem_home.gem_holder()
    if not (caller and isinstance(holder, dict) and holder.get("session_id") == caller):
        return {"ok": False, "reason": "not_group_em"}
    note = _str(op, p, "note")
    supplied = _str(op, p, "roll_call_id")
    rc_id = _checked_id(op, supplied) if supplied else roll_call.new_roll_call_id()

    existing = roll_call.load_record(rc_id)
    if existing is not None:
        record, launched = existing, {"launched": False, "reason": "existing_roll_call"}
    else:
        override = p.get("repo_root")
        target_root = override if isinstance(override, str) and override else str(Path.cwd())
        from coordinator_core.group_em import box_registry

        addressees = roll_call.resolve_addressees(target_root, caller)
        record, created = roll_call.open_roll_call_once(
            rc_id,
            addressees,
            roll_call.render_ask(rc_id, note, origin_box=_origin_token(box_registry.local_box_id())),
            deadline_minutes=minutes,
            scout_deadline_minutes=scout_minutes,
        )
        if not created:
            launched = {"launched": False, "reason": "existing_roll_call"}
        elif dry_run:
            launched = {"launched": False, "reason": "dry_run"}
        elif not (addressees["local"] or addressees["far"]):
            launched = {"launched": False, "reason": "no_addressees"}
        else:
            from coordinator_core.group_em import roll_call_deliver

            launched = roll_call_deliver.launch(roll_call.record_path(rc_id))
    addressed = record.get("addressees", {})
    return {
        "roll_call_id": rc_id,
        "text": record.get("text"),
        "local": addressed.get("local", []),
        "far": addressed.get("far", []),
        "excluded": addressed.get("excluded", []),
        "record_path": str(roll_call.record_path(rc_id)),
        "deadline": record.get("deadline"),
        "dry_run": dry_run,
        "delivery": launched,
    }


def origin_names(origin: str) -> list:
    """The names an ``origin_box`` token carries: ``<box id>[,<alias>...]`` (the ask pins the id plus the box's label, e.g. ``machine-a``)."""
    return [n.strip() for n in origin.split(",") if n.strip()]


def _origin_token(box_id: str) -> str:
    """``<box id>,<this box's Unimatrix label>`` so a far box that registered us under either name can route the reply back."""
    try:
        from coordinator_core.session import peer_roster

        label = peer_roster._local_box()
    except Exception:  # noqa: BLE001 -- the id alone still works where the far registry holds it
        label = None
    return f"{box_id},{label}" if label and label != box_id else box_id


def _names_this_box(origin: str) -> bool:
    from coordinator_core.group_em import box_registry

    local = box_registry.local_box_id()
    return any(box_registry.same_box(n, local) for n in origin_names(origin))


def _has_transport(box: dict) -> bool:
    transport = box.get("transport")
    return isinstance(transport, dict) and bool(transport.get("invoke") or transport.get("relay_key"))


def _member_route(names: list) -> tuple:
    """``(row, "")`` for the first name the verified Unimatrix membership resolves, else ``(None, detail)``
    where ``detail`` is the first membership failure that was not a plain miss."""
    from coordinator_core.group_em import member_box

    detail = ""
    for name in names:
        resolved = member_box.resolve_member_box(member_box.member_for_issuer(name) or name)
        if resolved.get("ok") is True:
            return resolved["box"], ""
        why = str(resolved.get("reason") or "")
        if not detail and why and why != member_box.BOX_UNKNOWN:
            detail = why
    return None, detail


def _forward_reply(origin: str, p: dict, deadline: Optional[float] = None) -> tuple:
    """Run `groupem.roll_call_reply` on the issuing box `origin`: ``(reply, box row or None)``; never raises.

    The registry row naming the origin wins; with none (or none that can carry the call, or one dialling
    a raw member host) the verified Unimatrix membership supplies the row. No route at all yields
    `forward_unknown_origin_box` (plus `:<detail>` when the membership could not be verified).

    trap: a registry row outlives its box's settings home and login shell, and its failure says nothing about
    the box. A registry row that got no answer is followed by one try over the membership route."""
    from coordinator_core.group_em import box_registry
    from coordinator_core.group_em.suite_grant import _dials_member_host

    names = origin_names(origin)
    box, skipped = _registry_row(names)
    registered = box is not None and _has_transport(box) and not _dials_member_host(box)
    if not registered:
        routed, detail = _member_route(names)
        if routed is not None:
            box = routed
        elif box is None:
            reason = "forward_unknown_origin_box" + (f":{detail}" if detail else "")
            return {"ok": False, "reason": reason}, None
    told = {"registry_rows_skipped": skipped} if skipped else {}
    reply = {**_send_reply(box, p, deadline), **told}
    if registered and _unanswered(reply) and (deadline is None or time.monotonic() + FORWARD_TIMEOUT_S <= deadline):
        routed, _detail = _member_route(names)
        if routed is not None:
            second = _send_reply(routed, p, deadline)
            if not _unanswered(second):
                return {**second, **told}, routed
    return reply, box


def _registry_row(names: list) -> tuple:
    """``(row, skipped ids)``: the registered row that carries one of `names` as id or ssh host. Of several, one the
    verified member list names goes before one it does not; the ids passed over for that are returned."""
    from coordinator_core.group_em import box_registry, member_box

    rows = [
        b
        for b in box_registry.read_boxes()
        if any(
            box_registry.same_box(b.get("box_id"), n)
            or box_registry.same_box((b.get("transport") or {}).get("host"), n)
            for n in names
        )
    ]
    if len(rows) < 2:
        return (rows[0] if rows else None), []
    listed = member_box.listed_ids()
    at = next((i for i, b in enumerate(rows) if box_registry.fold_box_id(b["box_id"]) in listed), 0)
    return rows[at], [b["box_id"] for b in rows[:at]]


def _unanswered(reply: dict) -> bool:
    """True when no box judged the reply: its reason is a local `forward_*` one."""
    return reply.get("ok") is False and str(reply.get("reason") or "").startswith("forward_")


def _error_text(res: dict) -> str:
    """The far side's error text of a failed send, one line without terminal colours; '' when it gave none."""
    text = _ANSI_RE.sub("", str(res.get("stderr") or ""))
    return " ".join(text.split())[-ERROR_TEXT_MAX:]


def _probe_minting_box(p: dict) -> Optional[tuple]:
    """Forward to each other registered box; ``(reply, box that answered)`` for the first reply that is not a miss.

    None when there is no other box; ``({ok: False, reason: forward_no_box_had_the_roll_call}, None)`` when every box missed."""
    from coordinator_core.group_em import box_registry

    from concurrent.futures import ThreadPoolExecutor

    local = box_registry.local_box_id()
    others = [b for b in box_registry.read_boxes() if not box_registry.same_box(b.get("box_id"), local)]
    if not others:
        return None
    pool = ThreadPoolExecutor(max_workers=len(others))
    try:
        futures = [(box, pool.submit(_send_reply, box, p)) for box in others]
        for box, fut in futures:
            res = fut.result()
            if res.get("ok") or res.get("error") or res.get("reason") == "not_an_addressee":
                return res, box
        return {"ok": False, "reason": _NO_BOX_HAD_IT}, None
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def _send_reply(box: dict, p: dict, deadline: Optional[float] = None) -> dict:
    """Send one reply to `box`: the relay's `roll-call-reply` mode for a relay-key row without an
    `invoke` path, `invoke_remote` otherwise. With `deadline` (a `time.monotonic()` value), a `box_busy`
    answer is retried every `BUSY_RETRY_S` while a full `FORWARD_TIMEOUT_S` still fits before it."""
    from coordinator_core.group_em import box_registry, box_transport

    params = {k: v for k, v in p.items() if k not in ("origin_box", "forwarded_by")}
    params["forwarded_by"] = box_registry.local_box_id()
    transport = box.get("transport") if isinstance(box.get("transport"), dict) else {}
    relay = bool(transport.get("relay_key")) and not transport.get("invoke")
    while True:
        if relay:
            res = box_transport.relay_roll_call_reply(box, params, timeout=FORWARD_TIMEOUT_S)
        else:
            res = box_transport.invoke_remote(
                box, "groupem.roll_call_reply", params, timeout=FORWARD_TIMEOUT_S
            )
        if res.get("ok"):
            return res["reply"]
        reason = res.get("reason")
        if reason == "box_busy" and deadline is not None and (
            time.monotonic() + BUSY_RETRY_S + FORWARD_TIMEOUT_S <= deadline
        ):
            time.sleep(BUSY_RETRY_S)
            continue
        break
    if reason == "not_ssh_transport":
        return {"ok": False, "reason": "forward_unsupported_transport"}
    failed = {"ok": False, "reason": f"forward_failed:{reason}"}
    error = _error_text(res)
    return {**failed, "error_text": error} if error else failed


def _held_origin(record: dict, session_key: str) -> Optional[str]:
    """The `origin_box` an orphan record holds for this session (any phase), else None."""
    wanted = roll_call._session_part(session_key)
    for key, reply in (record.get("replies") or {}).items():
        if roll_call._session_part(key) != wanted:
            continue
        for entry in roll_call.phase_entries(reply).values():
            origin = entry.get("origin_box")
            if isinstance(origin, str) and origin:
                return origin
    return None


def _stored_here(
    rc_id: str, session_key: str, p: dict, origin_box: Optional[str], reason: str, shown: Optional[str],
    error: Optional[str] = None,
) -> dict:
    """Store the reply on this box only and say so: never `ok: true` for a reply the issuing box has not got.

    A repeat of a reply the issuing box already received answers `ok: true` with `forwarded_at`; a
    validation refusal is returned as it is, without `stored_locally`."""
    stored = _store_reply(rc_id, session_key, p, None, create=True, origin_box=origin_box)
    if stored.get("ok") is not True:
        return stored
    phase = p.get("phase") or "checkin"
    if stored.get("result") == "unchanged":
        record = roll_call.load_record(rc_id) or {}
        entry = roll_call.phase_entries((record.get("replies") or {}).get(session_key)).get(phase) or {}
        if entry.get("forwarded_at") is not None:
            return {
                "ok": True,
                "result": "unchanged",
                "late": stored.get("late"),
                "forwarded_at": entry["forwarded_at"],
            }
    return {
        "ok": False,
        "stored_locally": True,
        "result": stored["result"],
        "late": stored.get("late"),
        "forward_reason": reason,
        "reason": reason,
        **({"forward_error": error} if error else {}),
        "message": (
            f"Stored on this box only. The issuing box ({shown or origin_box or 'unknown'}) has not received it: "
            f"{reason}{f' ({error})' if error else ''}. It is sent when a later reply reaches that box."
        ),
    }


def _redeliver_held(box: dict, names: list, rc_id: str, session_key: str, phase: str, deadline: float) -> int:
    """After the issuing box took this reply: settle this session's held copy, then send the other held
    replies bound for that box (shared origin name, the box just reached, or this roll call).

    Returns how many the box accepted. Never raises and never changes the caller's answer."""
    from coordinator_core.group_em import box_registry

    try:
        if roll_call.is_orphan(roll_call.load_record(rc_id)):
            roll_call.settle_held(rc_id, session_key, phase)
        reached = [n for n in [box.get("box_id"), *names] if isinstance(n, str) and n]

        def bound_here(held: dict) -> bool:
            if held["roll_call_id"] == rc_id:
                return True
            origin = held.get("origin_box")
            return isinstance(origin, str) and any(
                box_registry.same_box(a, b) for a in origin_names(origin) for b in reached
            )

        delivered = 0
        for held in [h for h in roll_call.held_replies() if bound_here(h)][:HELD_SEND_CAP]:
            if time.monotonic() + FORWARD_TIMEOUT_S > deadline:
                break
            entry = held["entry"]
            record = roll_call.load_record(held["roll_call_id"]) or {}
            current = roll_call.phase_entries((record.get("replies") or {}).get(held["session_key"])).get(
                held["phase"]
            )
            if (
                current is None
                or current.get("received_at") != entry.get("received_at")
                or current.get("forwarded_at") is not None
                or current.get("forward_refused") is not None
            ):
                continue
            send = {
                "roll_call_id": held["roll_call_id"],
                "session_key": held["session_key"],
                "phase": held["phase"],
            }
            for field in ("goals", "priority_goal_id", "jobs", "queued", "eta", "report"):
                value = entry.get(field)
                if value not in (None, [], ""):
                    send[field] = value
            res = _send_reply(box, send)
            reason = res.get("reason")
            if res.get("ok") is True:
                roll_call.settle_held(
                    held["roll_call_id"], held["session_key"], held["phase"],
                    received_at=entry.get("received_at"),
                )
                delivered += 1
            elif isinstance(reason, str) and reason.startswith("forward_"):
                break
            else:
                roll_call.settle_held(
                    held["roll_call_id"], held["session_key"], held["phase"],
                    received_at=entry.get("received_at"),
                    refused=str(reason or res.get("error") or "refused"),
                )
        return delivered
    except Exception:  # noqa: BLE001 -- a redelivery failure never changes the answer
        return 0


def _with_held(reply: dict, delivered: int) -> dict:
    return {**reply, "held_delivered": delivered} if delivered > 0 else reply


@register_op("groupem.roll_call_reply")
def _groupem_roll_call_reply(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "groupem.roll_call_reply" handler.

    Params: roll_call_id (str, required), session_key (str, optional; the caller's own session
    when absent), goals (list, optional): one `{goal_id, target, measured_now, gap, next_lever,
    expected_gain, owner, eta (ISO date), blocked_on?: {what, owner, date}}` per goal;
    priority_goal_id (str, required with goals; one of the reply's goal_ids, else refused); phase
    (str, optional; `checkin` (default) or `scout`, else refused: each phase is stored beside the
    other under the EM's key); report (object, optional; the scout evidence naming goal,
    slice_evidence, remaining_distance, next_action, blocker_owner and pause_changed; counts
    toward the minimal reply); jobs
    (list: id, pid, cores, hard stop), queued (list) and eta (str): the minimal reply, at least one
    of goals, jobs, queued, eta; activity (any JSON, optional; log only); origin_box (str,
    optional): the issuing box named in the ask, passed verbatim (`<box id>[,<label>]`).

    Routing, when this box holds no issuer record of the roll call (none, or only the orphan record
    an earlier undelivered reply opened): `origin_box` names the issuing box. A registered box with an
    `invoke` path is called through `box_transport.invoke_remote`; any other name the verified
    Unimatrix membership lists is reached through its relay `roll-call-reply` mode. Without
    `origin_box`, the one held in the orphan record for this session is used, else each other
    registered box is tried in turn and the first non-miss reply is returned. An `origin_box` naming
    this box stores the reply here.

    When the issuing box answers `ok: true`, this session's held copy is marked forwarded and the other
    replies this box holds for that box are sent once (at most 8 per call, inside the op's 30 s limit);
    the answer then carries `held_delivered: <n>`.

    A reply that could not reach the issuing box (`forward_unknown_origin_box[:<detail>]`,
    `forward_unsupported_transport`, `forward_failed:<reason>`, `forward_no_box_had_the_roll_call`) is
    stored on this box with `origin_box` kept and answers `{ok: false, stored_locally: true, result,
    forward_reason, reason, message, forward_error? (the far side's error text)}`: it is held, not delivered. A repeat of a reply the issuing box
    already has answers `{ok: true, result: "unchanged", forwarded_at}`. `registry_rows_skipped` names rows for the
    same host passed over because the member list does not name them; `groupem.box_retire` takes such a row away.

    `forwarded_by` (str) marks the issuing-side leg of a forward: the roll call must be one this box
    minted, else `unknown_roll_call` and nothing is stored; `session_key` must belong to a far
    addressee of the record (a replier may key itself by box id where the record names the member),
    else `not_an_addressee`. The relay mode sets it from the pinned peer.

    Returns the `upsert_reply` dict: `{ok, result: stored | unchanged, late}` or
    `{ok: False, reason: "unknown_roll_call"}`. A reply failing the per-goal check (missing field,
    TBD, no ISO ETA, blocked_on without owner and date) stores nothing and returns the typed
    refusal `{ok: False, error: "RollCallReplyRefused", roll_call_id, session_key, refusals:
    [{goal_id, field, reason}]}` to the replying EM. A repeat of the same payload is a no-op; a
    reply past its phase's deadline is stored `late: true`.
    """
    deadline = time.monotonic() + OP_BUDGET_S
    p = params if isinstance(params, dict) else {}
    op = "groupem.roll_call_reply"
    phase = p.get("phase")
    if phase is not None and phase not in roll_call.PHASES:
        raise CallerFacingValidationError(f"{op}: phase must be one of {list(roll_call.PHASES)}")
    report = p.get("report")
    if report is not None and not isinstance(report, dict):
        raise CallerFacingValidationError(f"{op}: report must be an object")
    rc_id = _checked_id(op, _required(op, p, "roll_call_id"))
    origin = _str(op, p, "origin_box")
    forwarded_by = _str(op, p, "forwarded_by")
    record = roll_call.load_record(rc_id)
    minted = record is not None and not roll_call.is_orphan(record)
    session_key = _str(op, p, "session_key")
    if session_key is None:
        session_key = _own_session_key(op, not minted)
        p = {**p, "session_key": session_key}
    phase_name = p.get("phase") or "checkin"
    if forwarded_by is not None:
        if not minted:
            return {"ok": False, "reason": "unknown_roll_call"}
        key = roll_call.far_addressee_key(record, session_key, forwarded_by)
        if key is None:
            return {"ok": False, "reason": "not_an_addressee"}
        return _store_reply(rc_id, key, p, forwarded_by)
    if minted:
        return _store_reply(rc_id, session_key, p, None)

    target = origin
    if target is None and record is not None:
        held = _held_origin(record, session_key)
        if held is not None and not _names_this_box(held):
            target = held
    if target is not None and not _names_this_box(target):
        forwarded, box = _forward_reply(target, p, deadline)
        reason = forwarded.get("reason")
        if forwarded.get("ok") is not False or not (isinstance(reason, str) and reason.startswith("forward_")):
            if forwarded.get("ok") is True and box is not None:
                delivered = _redeliver_held(box, origin_names(target), rc_id, session_key, phase_name, deadline)
                return _with_held(forwarded, delivered)
            return forwarded
        stored = _stored_here(rc_id, session_key, p, target, reason, target, forwarded.get("error_text"))
        skipped = forwarded.get("registry_rows_skipped")
        return {**stored, "registry_rows_skipped": skipped} if skipped else stored
    if origin is None:
        found = _probe_minting_box(p)
        if found is None:
            if record is None:
                return _store_reply(rc_id, session_key, p, None)
            return _stored_here(rc_id, session_key, p, None, "forward_unknown_origin_box", "unknown")
        reply, box = found
        reason = reply.get("reason")
        if reply.get("ok") is False and reason == _NO_BOX_HAD_IT:
            return _stored_here(rc_id, session_key, p, None, reason, "unknown")
        if reply.get("ok") is True and box is not None:
            delivered = _redeliver_held(box, [], rc_id, session_key, phase_name, deadline)
            return _with_held(reply, delivered)
        return reply
    return _store_reply(rc_id, session_key, p, None)


def _own_session_key(op: str, forwards: bool) -> str:
    """The caller's own session id; box-qualified when the reply may travel to another box."""
    from coordinator_core.group_em import box_registry
    from coordinator_core.ops.session_context import resolve_current_session_id

    sid = resolve_current_session_id()
    if not sid:
        raise CallerFacingValidationError(
            f"{op}: session_key (string) is required; no current session id resolved"
        )
    return f"{box_registry.local_box_id()}:{sid}" if forwards else sid


def _store_reply(
    rc_id: str,
    session_key: str,
    p: dict,
    forwarded_by: Optional[str],
    create: bool = False,
    origin_box: Optional[str] = None,
) -> dict:
    from coordinator_core.group_em import box_registry

    try:
        return roll_call.upsert_reply(
            rc_id,
            session_key,
            p.get("goals"),
            p.get("activity"),
            p.get("priority_goal_id"),
            origin_box=origin_box or box_registry.local_box_id(),
            forwarded_by=forwarded_by,
            jobs=p.get("jobs"),
            queued=p.get("queued"),
            eta=p.get("eta"),
            create_if_missing=create,
            phase=p.get("phase") or "checkin",
            report=p.get("report"),
        )
    except roll_call.RollCallReplyRefused as refused:
        return {"ok": False, "error": "RollCallReplyRefused", **refused.as_dict()}


@register_op("groupem.roll_call_status")
def _groupem_roll_call_status(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "groupem.roll_call_status" handler.

    Params: roll_call_id (str, required).

    Returns the progress-to-goals brief `{ok, roll_call_id, deadline, phases: {checkin, scout:
    {replied, missing, late}}, goals, replied, missing, deliveries}` (one `goals` row per goal; never per-EM activity) or
    `{ok: False, reason: "unknown_roll_call"}`. Reads one file; writes nothing.
    """
    p = params if isinstance(params, dict) else {}
    op = "groupem.roll_call_status"
    rc_id = _checked_id(op, _required(op, p, "roll_call_id"))
    return roll_call.status(rc_id)
