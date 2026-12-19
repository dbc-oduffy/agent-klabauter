"""Roll call: who must be asked, the templated ask, and the per-id reply record.

One record per roll call at ``<gem-home>/roll-call/<roll_call_id>.json``, shaped ``{roll_call_id,
text, created, deadline, deadlines: {checkin, scout}, addressees: {local, far, excluded},
replies: {<session_key>: {<phase>: {goals, report, received_at, late}}}, deliveries: {<far key>:
{ok, reason, at}}}``. ``deadline`` equals ``deadlines.checkin``; a v1 reply entry (no phase keys)
reads as the ``checkin`` phase. A reply is per goal (goal_id,
target, measured_now, gap, next_lever, expected_gain, owner, eta, optional blocked_on); a reply
missing a field, naming TBD or lacking an ISO-date ETA is refused whole and stores nothing.
Free-form ``activity`` goes only to ``<roll_call_id>.log.jsonl`` beside the record, never into the
record or the status brief. Every read-modify-write runs under ``atomic_record.holder_lock`` on
the record path, so concurrent repliers never lose a reply. No spawn anywhere in this module.

Router faces register as ``sessionId = "peer-<name>-<pid>"`` (``unimatrix-peer-router.py ::
Registration``); Codex mirrors are ``peer-codex-``. A ``peer-`` row is a transport face and is
excluded as ``unimatrix_transport`` (a Codex mirror as ``codex_mirror``); the registered session
behind a face is addressed once through its own row. The exception is a Grok: a ``peer-`` row of kind
grok with no real session row of its address is the Grok itself and is addressed. The engine roster classes each row by ``PeerRow.box`` against the local
Unimatrix box: another box's row is a far row addressed over Unimatrix (``via: "unimatrix"``), and
rows sharing one ``unimatrix_address`` are addressed once.

A record minted by a reply that found no issuing record carries ``orphan: true``. Each phase entry
of it may carry ``origin_box`` and ``forwarded_by`` and, once settled, ``forwarded_at`` (sent on to
the issuing box) or ``forward_refused: <reason>`` (the issuing box refused it); an entry with
neither is held. ``held_replies`` lists them, ``settle_held`` stamps them.
"""

from __future__ import annotations

import datetime
import json
import os
import re
import secrets
import time
from pathlib import Path
from typing import Any, Optional

from coordinator_core._settings_home import settings_home
from coordinator_core.group_em import (
    atomic_record,
    box_registry,
    gem_home,
    member_box,
    remote_identity,
    remote_roster,
)

# Pinned equal to watch._TRANSIENT_CODEX_PREFIX by test; watch is too heavy to import here.
CODEX_MIRROR_PREFIX = "peer-codex-"
ROUTER_FACE_PREFIX = "peer-"
_GROK_KIND = "grok"
ROLE_WORKER_LEG = "worker_leg"
ROLE_SUBAGENT = "subagent"
RECORD_DIRNAME = "roll-call"
DEFAULT_DEADLINE_MINUTES = 60
CLAUDE_PICKUP_WINDOW_S = 300.0
VIA_UNIMATRIX = "unimatrix"
GOAL_FIELDS = (
    "goal_id", "target", "measured_now", "gap", "next_lever", "expected_gain", "owner", "eta",
)
BLOCKED_FIELDS = ("what", "owner", "date")
PHASES = ("checkin", "scout")
REPORT_FIELDS = (
    "goal", "slice_evidence", "remaining_distance", "next_action", "blocker_owner", "pause_changed",
)
_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,80}")
_ISO_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_TBD_RE = re.compile(r"\btbd\b", re.IGNORECASE)


class RollCallReplyRefused(Exception):
    """A reply failed N1 validation; ``refusals`` is ``[{goal_id, field, reason}]`` for the EM."""

    def __init__(
        self, roll_call_id: Optional[str], session_key: Optional[str], refusals: list
    ) -> None:
        super().__init__(f"roll call reply refused: {len(refusals)} problem(s)")
        self.roll_call_id = roll_call_id
        self.session_key = session_key
        self.refusals = refusals

    def as_dict(self) -> dict:
        return {
            "roll_call_id": self.roll_call_id,
            "session_key": self.session_key,
            "refusals": self.refusals,
        }


def new_roll_call_id(now: Optional[float] = None) -> str:
    """A fresh, filename-safe id: ``rc-<UTC stamp>-<6 hex>``."""
    stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime(time.time() if now is None else now))
    return f"rc-{stamp}-{secrets.token_hex(3)}"


def record_path(roll_call_id: str, home: Optional[Path] = None) -> Path:
    """``<gem-home>/roll-call/<roll_call_id>.json``; ValueError for an unsafe id.

    ``gem_home.HomeRefused`` propagates when the resolved home is inside a checkout.
    """
    if not isinstance(roll_call_id, str) or not _ID_RE.fullmatch(roll_call_id):
        raise ValueError(f"invalid roll_call_id: {roll_call_id!r}")
    base = Path(home) if home is not None else gem_home.resolve_home()
    return base / RECORD_DIRNAME / (roll_call_id + ".json")


_HELPER_FACE_NAME_PREFIX = "unimatrix-transport-"


def _exclusion(
    session_id: str,
    role: Optional[str] = None,
    unimatrix_address: Optional[str] = None,
    far_name: Optional[str] = None,
) -> Optional[str]:
    """Why a row is no addressee. ``far_name`` is the name of a ``peer-`` row that is its own session
    reached over Unimatrix (a far Grok, or a local Grok with no real row), not a transport face."""
    if session_id.startswith(CODEX_MIRROR_PREFIX):
        return "codex_mirror"
    if session_id.startswith(ROUTER_FACE_PREFIX) and (
        far_name is None or far_name.startswith(_HELPER_FACE_NAME_PREFIX)
    ):
        return "unimatrix_transport"
    if role in (ROLE_WORKER_LEG, ROLE_SUBAGENT):
        return role
    return None


def _norm_root(root: Any) -> Optional[str]:
    if not isinstance(root, (str, Path)):
        return None
    return os.path.normcase(os.path.abspath(os.fspath(root)))


_IP_SUFFIX_RE = re.compile(r"[.@_-]\d{1,3}(?:[.-]\d{1,3}){3}$")


def normalise_name(name: Any, box_ids: Any = ()) -> Any:
    """``name`` without a trailing IP or ``<sep><box id>`` suffix; a non-string or an all-suffix name is unchanged."""
    if not isinstance(name, str):
        return name
    base = name
    while True:
        stripped = _IP_SUFFIX_RE.sub("", base)
        for box_id in box_ids:
            if isinstance(box_id, str) and box_id:
                m = re.search(r"[.@_-]" + re.escape(box_id) + r"$", stripped, re.IGNORECASE)
                if m:
                    stripped = stripped[: m.start()]
                    break
        if stripped == base or not stripped:
            break
        base = stripped
    return base or name


def _fresh_published(path: Path, now: float) -> list:
    """Sessions of the snapshot file at ``path`` only when its ``fetched_at`` is within ``SNAPSHOT_TTL_S`` of ``now``."""
    raw = remote_roster._raw(path) or {}
    fetched = raw.get("fetched_at")
    if isinstance(fetched, bool) or not isinstance(fetched, (int, float)):
        return []
    if now - fetched > remote_roster.SNAPSHOT_TTL_S:
        return []
    return remote_roster._trim(raw.get("sessions"))


def _published_sessions(box: dict, now: float) -> list:
    """Live sessions in a box's own published snapshot under its registered root; [] if unreadable or stale."""
    root = box.get("root")
    if not isinstance(root, str):
        return []
    try:
        path = remote_roster.snapshot_path(Path(root) / "state" / "group-em", box["box_id"])
    except ValueError:
        return []
    return _fresh_published(path, now)


def resolve_addressees(
    repo_root: Optional[str],
    caller_session_id: Optional[str],
    snapshot_dir: Optional[str] = None,
    local_id: Optional[str] = None,
    now: Optional[float] = None,
) -> dict:
    """``{local, far, excluded}``: every live EM on this box and each reachable far box.

    ``local`` rows are ``{session_id, name, kind, unimatrix_address}`` (addressed by name); ``far``
    rows are ``{key, box_id, name}`` with ``key = <box_id>:<session_id>``, plus ``unreachable:
    True`` when the box snapshot is down. A roster row on another Unimatrix box than the local one
    is a far row ``{key, box_id, name, session_id, unimatrix_address, via: "unimatrix"}``; a row
    with no box or the local box is local. Rows sharing one ``unimatrix_address`` are addressed
    once (the repeat is excluded ``duplicate_address``). ``excluded`` rows are ``{key, reason}``
    (reasons: self, codex_mirror, unimatrix_transport (a ``peer-`` row), worker_leg, subagent,
    no_name, duplicate_address, no_session_id, box_silent (a box that yielded no session, keyed
    by its box id)). No live session is dropped unrecorded: a snapshot session on a box already
    reached by Unimatrix rows is addressed unless a roster row (by session id or name) already
    covers it, then excluded ``duplicate_address``. A ``peer-`` row on another box with no real
    session row of the same address is that box's own session (a far Grok) and is addressed; so is a local
    ``peer-`` row of kind grok with no real session row of its address. Any other local one is a transport
    face. A local row's
    ``unimatrix_address`` has its IP-label suffix stripped (a local session is registered by its bare
    name). A far row with no ``role`` (an un-upgraded box)
    is addressed. Names are normalised (``normalise_name``: a trailing IP or box-id suffix is
    stripped) and a far key addressed once. A published snapshot (the fallback for a down box) older
    than ``remote_roster.SNAPSHOT_TTL_S`` at ``now`` (default the wall clock) names no live session.
    Far boxes come from the box registry (minus this box, by id or by root) united with
    the snapshot files; a registered box with no usable snapshot falls back to its own published
    snapshot, and ``silent_boxes`` lists boxes that yielded no session.
    """
    from coordinator_core.session import peer_roster

    local: list = []
    far: list = []
    excluded: list = []
    own_box = peer_roster._local_box()
    when = time.time() if now is None else now
    seen_addresses: set = set()
    reached_boxes: list = []
    base = Path(snapshot_dir) if snapshot_dir else settings_home() / "state" / "group-em"
    own_id = local_id if local_id is not None else box_registry.local_box_id()
    own_root = _norm_root(settings_home()) if snapshot_dir is None else None
    boxes = {
        b["box_id"]: b
        for b in box_registry.read_boxes(base)
        if not box_registry.same_box(b["box_id"], own_id) and (own_root is None or _norm_root(b.get("root")) != own_root)
    }
    snaps = {
        box_id: snap
        for box_id, snap in remote_roster.read_snapshot(base, local_id=own_id).items()
        if not box_registry.same_box(box_id, own_id)
    }
    roster_rows = list(peer_roster.build_roster(repo_root, box_wide=True))
    box_ids = {own_id, own_box, *boxes, *snaps, *(getattr(r, "box", None) for r in roster_rows)} - {None, ""}
    seen_far: set = set()
    roster_seen: dict = {}
    real_addresses = {
        getattr(r, "unimatrix_address", None)
        for r in roster_rows
        if not r.session_id.startswith(ROUTER_FACE_PREFIX)
    } - {None, ""}
    for row in roster_rows:
        address = getattr(row, "unimatrix_address", None) or None
        if getattr(row, "box", None) and row.box != own_box:
            seen = roster_seen.setdefault(box_registry.fold_box_id(row.box), {"sids": set(), "names": set()})
            seen["sids"].add(row.session_id)
            if row.name:
                seen["names"].add(normalise_name(row.name, box_ids))
        own_session_face = address not in real_addresses and (
            (getattr(row, "box", None) and own_box and row.box != own_box) or row.kind == _GROK_KIND
        )
        far_row_name = (row.name or "") if own_session_face else None
        reason = _exclusion(row.session_id, row.role, address, far_row_name)
        if reason is None and (row.is_self or row.session_id == caller_session_id):
            reason = "self"
        if reason is None and not row.name:
            reason = "no_name"
        if reason is None and address is not None:
            if address in seen_addresses:
                reason = "duplicate_address"
            else:
                seen_addresses.add(address)
        if reason:
            excluded.append({"key": row.session_id, "reason": reason})
            continue
        row_box = getattr(row, "box", None)
        name = normalise_name(row.name, box_ids)
        if row_box and own_box and row_box != own_box:
            if row_box not in reached_boxes:
                reached_boxes.append(row_box)
            far_key = remote_identity.peer_key(row_box, row.session_id)
            if far_key in seen_far:
                excluded.append({"key": far_key, "reason": "duplicate_address"})
                continue
            seen_far.add(far_key)
            far.append({
                "key": far_key,
                "box_id": row_box,
                "name": name,
                "session_id": row.session_id,
                "unimatrix_address": address,
                "kind": row.kind,
                "via": VIA_UNIMATRIX,
            })
        else:
            local.append({
                "session_id": row.session_id,
                "name": name,
                "kind": row.kind or "claude",
                "unimatrix_address": (_IP_SUFFIX_RE.sub("", address) or address) if address else address,
            })

    silent: list = []
    for box_id in sorted(set(snaps) | set(boxes)):
        reached = any(box_registry.same_box(box_id, r) for r in reached_boxes)
        seen = roster_seen.get(box_registry.fold_box_id(box_id), {"sids": set(), "names": set()})
        snap = snaps.get(box_id) or {"reachable": False, "sessions": []}
        unreachable = not snap.get("reachable")
        sessions = snap.get("sessions", [])
        if unreachable:
            sessions = _fresh_published(remote_roster.snapshot_path(base, box_id), when)
            if not sessions and box_id in boxes:
                sessions = _published_sessions(boxes[box_id], when)
        if not sessions and not reached:
            silent.append(box_id)
            excluded.append({"key": box_id, "reason": "box_silent"})
        for sess in sessions:
            sid = sess.get("session_id")
            if not isinstance(sid, str) or not sid:
                excluded.append({"key": box_id + ":", "reason": "no_session_id"})
                continue
            key = remote_identity.peer_key(box_id, sid)
            name = normalise_name(sess.get("name"), box_ids)
            reason = _exclusion(sid, sess.get("role"))
            if reason is None and not sess.get("name"):
                reason = "no_name"
            if reason is None and (key in seen_far or (reached and (sid in seen["sids"] or name in seen["names"]))):
                reason = "duplicate_address"
            if reason:
                excluded.append({"key": key, "reason": reason})
            else:
                seen_far.add(key)
                far_row = {"key": key, "box_id": box_id, "name": name}
                if unreachable:
                    far_row["unreachable"] = True
                far.append(far_row)
    return {"local": local, "far": far, "excluded": excluded, "silent_boxes": silent}


_TASK_TOOLS = {
    "claude": "TaskCreate any live work missing from your Tasks list and TaskUpdate each item's status",
    "codex": "put every live work item in your update_plan plan with its status",
    "grok": "put every live work item in your todo_write list with its status",
    "mistral": "put every live work item in your todo list (todo tool, action=write) with its status",
}
_NO_TASK_TOOL = (
    "1. You have no task-list tool to update, so state your live work in the activity field of "
    "your reply instead: each live item and its status (running, waiting, blocked), and what you "
    "dropped as finished or stale. Saying nothing is not an answer while live work exists."
)


def _step_one(harness: Optional[str]) -> str:
    """Step 1 for ``harness`` (a roster ``kind``): bring the task list level with live work."""
    tool = _TASK_TOOLS.get(harness or "")
    if tool is None:
        return _NO_TASK_TOOL
    return (
        f"1. Bring your task list up to date with your live work: {tool}, and drop finished or "
        "stale items. An empty list is not done while live work exists."
    )


def localize_ask(text: str, harness: Optional[str]) -> str:
    """``text`` (a ``render_ask`` result) with step 1 swapped for ``harness``'s own line."""
    return text.replace(_step_one("claude"), _step_one(harness), 1)


def render_ask(
    roll_call_id: str,
    note: Optional[str] = None,
    origin_box: Optional[str] = None,
    harness: Optional[str] = "claude",
) -> str:
    """The one templated ask every addressee receives; ``origin_box`` is the issuing box id.

    ``harness`` is the addressee's roster ``kind``; the stored record text is the claude form and
    delivery applies ``localize_ask`` per row."""
    lines = [
        f"ROLL CALL {roll_call_id}: stop and answer this before anything else.",
        "",
        _step_one(harness),
        "2. Refocus on your goals: re-read them and re-point the remaining work at them.",
        "3. Reply with the groupem.roll_call_reply op (roll_call_id, session_key, goals, "
        "priority_goal_id, optional activity"
        + (", origin_box" if origin_box else "")
        + "), one entry per goal with these fields, all required:",
        "   - goal_id, target, measured_now, gap",
        "   - next_lever and expected_gain (what you pull next, and what it buys)",
        "   - owner, and eta as an ISO date (YYYY-MM-DD)",
        "   - blocked_on {what, owner, date} when blocked: name who owns the blocker and an "
        "ISO date",
        "   - priority_goal_id: the one goal_id in your reply that is your priority item",
        "   A missing field, a TBD, or a missing ETA is refused and returned to you.",
        "   Put done/next narrative in activity; it goes to the log, not the brief.",
        "   No goals? Reply with jobs (id, pid, cores, hard stop), queued (what waits on the G-EM) "
        "and eta; session_key defaults to your own session.",
        "4. Answer in two phases, each its own reply with phase set: phase=checkin now (the goals "
        "above), then phase=scout later with scout evidence as a report carrying all of:",
        "   - " + ", ".join(REPORT_FIELDS),
        "   Each phase has its own deadline; a missing or late phase is shown per phase.",
    ]
    if origin_box:
        lines += [f"   origin_box: pass {origin_box} verbatim (any commas included) so the reply reaches the issuing box."]
    if note:
        lines += ["", f"Note from the caller: {note}"]
    return "\n".join(lines)


def open_roll_call(
    roll_call_id: str,
    addressees: dict,
    text: str,
    deadline_minutes: Optional[float] = None,
    now: Optional[float] = None,
    home: Optional[Path] = None,
    scout_deadline_minutes: Optional[float] = None,
) -> dict:
    """Create the record and return it; an id already on disk returns the existing record unchanged."""
    return open_roll_call_once(
        roll_call_id, addressees, text, deadline_minutes, now, home, scout_deadline_minutes
    )[0]


def open_roll_call_once(
    roll_call_id: str,
    addressees: dict,
    text: str,
    deadline_minutes: Optional[float] = None,
    now: Optional[float] = None,
    home: Optional[Path] = None,
    scout_deadline_minutes: Optional[float] = None,
) -> tuple[dict, bool]:
    """`open_roll_call` plus `created`: True only for the one caller that wrote the record.

    ``deadlines`` holds one deadline per phase: check-in at ``deadline_minutes``, scout at
    ``scout_deadline_minutes`` (default twice ``deadline_minutes``); ``deadline`` equals the
    check-in deadline.
    """
    when = time.time() if now is None else now
    minutes = DEFAULT_DEADLINE_MINUTES if deadline_minutes is None else deadline_minutes
    scout_minutes = 2 * minutes if scout_deadline_minutes is None else scout_deadline_minutes
    path = record_path(roll_call_id, home)
    with atomic_record.holder_lock(path):
        existing = atomic_record.read_json_tolerant(path)
        if existing is not None:
            return existing, False
        record = {
            "roll_call_id": roll_call_id,
            "text": text,
            "created": when,
            "deadline": when + minutes * 60,
            "deadlines": {"checkin": when + minutes * 60, "scout": when + scout_minutes * 60},
            "addressees": {
                "local": list(addressees.get("local", [])),
                "far": list(addressees.get("far", [])),
                "excluded": list(addressees.get("excluded", [])),
            },
            "replies": {},
            "deliveries": {},
        }
        atomic_record.write_json_atomic(path, record)
        return record, True


def _blank(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _field_problem(value: Any) -> Optional[str]:
    if _blank(value):
        return "missing"
    if isinstance(value, str) and _TBD_RE.search(value):
        return "tbd"
    return None


def _date_problem(value: Any) -> Optional[str]:
    problem = _field_problem(value)
    if problem:
        return problem
    if not isinstance(value, str) or not _ISO_DATE_RE.fullmatch(value.strip()):
        return "not_iso_date"
    try:
        datetime.date.fromisoformat(value.strip())
    except ValueError:
        return "not_iso_date"
    return None


def validate_reply(goals: Any) -> list:
    """N1 check of a reply's goals: ``[{goal_id, field, reason}]``, empty when acceptable.

    Every GOAL_FIELDS entry is required and non-empty; ``eta`` is an ISO date (YYYY-MM-DD); a
    value reading ``TBD`` (any case) in any field is refused; ``blocked_on``, when given, needs
    ``what``, ``owner`` and an ISO ``date`` (reported as ``blocked_on.<part>``). Reasons:
    ``missing``, ``tbd``, ``not_iso_date``, ``not_an_object``, ``duplicate_goal_id``.
    """
    if not isinstance(goals, list) or not goals:
        return [{"goal_id": None, "field": "goals", "reason": "missing"}]
    out: list = []
    seen: set = set()
    for goal in goals:
        if not isinstance(goal, dict):
            out.append({"goal_id": None, "field": "goals", "reason": "not_an_object"})
            continue
        gid = goal.get("goal_id")
        label = gid.strip() if isinstance(gid, str) and gid.strip() else None
        for field in GOAL_FIELDS:
            problem = (
                _date_problem(goal.get(field)) if field == "eta" else _field_problem(goal.get(field))
            )
            if problem:
                out.append({"goal_id": label, "field": field, "reason": problem})
        if label is not None:
            if label in seen:
                out.append({"goal_id": label, "field": "goal_id", "reason": "duplicate_goal_id"})
            seen.add(label)
        blocked = goal.get("blocked_on")
        if blocked is None:
            continue
        if not isinstance(blocked, dict):
            out.append({"goal_id": label, "field": "blocked_on", "reason": "not_an_object"})
            continue
        for part in BLOCKED_FIELDS:
            problem = (
                _date_problem(blocked.get(part)) if part == "date" else _field_problem(blocked.get(part))
            )
            if problem:
                out.append({"goal_id": label, "field": f"blocked_on.{part}", "reason": problem})
    return out


def _priority_problems(goals: Any, priority_goal_id: Any) -> list:
    if not isinstance(priority_goal_id, str) or not priority_goal_id.strip():
        return [{"goal_id": None, "field": "priority_goal_id", "reason": "missing"}]
    ids = {
        g["goal_id"].strip()
        for g in (goals if isinstance(goals, list) else [])
        if isinstance(g, dict) and isinstance(g.get("goal_id"), str)
    }
    if priority_goal_id.strip() not in ids:
        return [{"goal_id": None, "field": "priority_goal_id", "reason": "not_a_reply_goal"}]
    return []


def _minimal_problems(extras: dict) -> list:
    out: list = []
    for field in ("jobs", "queued"):
        value = extras.get(field)
        if value is not None and not isinstance(value, (list, dict)):
            out.append({"goal_id": None, "field": field, "reason": "not_a_list"})
    eta = extras.get("eta")
    if eta is not None and (not isinstance(eta, str) or not eta.strip()):
        out.append({"goal_id": None, "field": "eta", "reason": "missing"})
    return out


def _normalize_goals(goals: list) -> list:
    """Accepted goals reduced to the known fields, strings stripped (so a repeat compares equal)."""

    def clean(value: Any) -> Any:
        return value.strip() if isinstance(value, str) else value

    out = []
    for goal in goals:
        row = {f: clean(goal[f]) for f in GOAL_FIELDS}
        if goal.get("blocked_on") is not None:
            row["blocked_on"] = {p: clean(goal["blocked_on"][p]) for p in BLOCKED_FIELDS}
        out.append(row)
    return out


def _report_problems(report: Any) -> list:
    if not isinstance(report, dict):
        return [{"goal_id": None, "field": "report", "reason": "not_an_object"}]
    out: list = []
    for field in REPORT_FIELDS:
        problem = _field_problem(report.get(field))
        if problem:
            out.append({"goal_id": None, "field": f"report.{field}", "reason": problem})
    return out


def _normalize_report(report: dict) -> dict:
    return {f: (report[f].strip() if isinstance(report[f], str) else report[f]) for f in REPORT_FIELDS}


def phase_entries(reply: Any) -> dict:
    """``{phase: entry}`` of one ``replies[session_key]`` value; a v1 entry (no phase key) is ``checkin``."""
    if not isinstance(reply, dict):
        return {}
    if any(p in reply for p in PHASES):
        return {p: reply[p] for p in PHASES if isinstance(reply.get(p), dict)}
    return {"checkin": reply}


def phase_deadline(record: dict, phase: str) -> float:
    """The deadline of ``phase`` in ``record``; a v1 record has the check-in ``deadline`` only."""
    deadlines = record.get("deadlines")
    if isinstance(deadlines, dict) and deadlines.get(phase) is not None:
        return deadlines[phase]
    if phase == "checkin":
        return record.get("deadline", float("inf"))
    return float("inf")


def upsert_reply(
    roll_call_id: str,
    session_key: str,
    goals: Any,
    activity: Any = None,
    priority_goal_id: Any = None,
    now: Optional[float] = None,
    home: Optional[Path] = None,
    origin_box: Optional[str] = None,
    forwarded_by: Optional[str] = None,
    jobs: Any = None,
    queued: Any = None,
    eta: Any = None,
    create_if_missing: bool = False,
    phase: str = "checkin",
    report: Any = None,
) -> dict:
    """Validate then store ``goals`` under ``session_key`` and ``phase``; ``activity`` goes to the log only.

    ``phase`` is one of ``PHASES`` (ValueError otherwise); each phase keeps its own entry, so a
    scout reply never overwrites the check-in, and ``late`` is judged against that phase's deadline.
    ``report`` is the scout evidence: a dict naming every ``REPORT_FIELDS`` entry non-empty and not
    ``TBD``, refused whole otherwise; it counts toward the minimal reply below.

    ``goals`` are optional: a reply with none is the minimal reply, ``jobs`` (live jobs: id, pid,
    cores, hard stop), ``queued`` (what waits on the G-EM), ``eta`` (non-empty string) and
    ``report``, at least one of the five required, and ``priority_goal_id`` is then not required.
    ``create_if_missing`` opens an addressee-less record when the id is not on disk (a reply that
    could not reach its issuing box).

    ``origin_box`` (the minting box) and ``forwarded_by`` (the replying box of a far reply) are
    stamped on a stored reply when given.

    ``priority_goal_id`` is required and must name one of the reply's goal_ids; otherwise the
    refusal row ``{goal_id: None, field: "priority_goal_id", reason}`` joins the ``validate_reply``
    rows. Raises ``RollCallReplyRefused`` (nothing stored, nothing logged) on any refusal.
    Otherwise returns ``{ok, result, late}`` with result ``stored`` (new or
    changed goals or priority) or ``unchanged`` (identical reply: a complete no-op, the first
    receipt time, late flag and log stand). A reply received after the record's ``deadline`` is
    stamped ``late: true``. An unknown roll call returns ``{ok: False, reason:
    "unknown_roll_call"}``.
    """
    if not isinstance(session_key, str) or not session_key:
        raise ValueError("session_key must be a non-empty string")
    if phase not in PHASES:
        raise ValueError(f"phase must be one of {PHASES}, got {phase!r}")
    has_goals = goals is not None and goals != []
    extras = {"jobs": jobs, "queued": queued, "eta": eta}
    refusals = _minimal_problems(extras)
    if report is not None:
        refusals += _report_problems(report)
    if has_goals:
        refusals += validate_reply(goals) + _priority_problems(goals, priority_goal_id)
    elif report is None and all(v is None for v in extras.values()):
        refusals.append({"goal_id": None, "field": "reply", "reason": "missing"})
    if refusals:
        raise RollCallReplyRefused(roll_call_id, session_key, refusals)
    when = time.time() if now is None else now
    accepted = _normalize_goals(goals) if has_goals else []
    priority = priority_goal_id.strip() if has_goals else None
    carried = {k: (v.strip() if isinstance(v, str) else v) for k, v in extras.items() if v is not None}
    if report is not None:
        carried["report"] = _normalize_report(report)
    compared = (*extras, "report")
    path = record_path(roll_call_id, home)
    with atomic_record.holder_lock(path):
        record = atomic_record.read_json_tolerant(path)
        if record is None:
            if not create_if_missing:
                return {"ok": False, "reason": "unknown_roll_call"}
            record = {
                "roll_call_id": roll_call_id,
                "text": None,
                "created": when,
                "deadline": when + DEFAULT_DEADLINE_MINUTES * 60,
                "deadlines": {
                    "checkin": when + DEFAULT_DEADLINE_MINUTES * 60,
                    "scout": when + 2 * DEFAULT_DEADLINE_MINUTES * 60,
                },
                "addressees": {"local": [], "far": [], "excluded": []},
                "replies": {},
                "deliveries": {},
                "orphan": True,
            }
        replies = record.setdefault("replies", {})
        slots = phase_entries(replies.get(session_key))
        prior = slots.get(phase)
        if (
            prior is not None
            and prior.get("goals") == accepted
            and prior.get("priority_goal_id") == priority
            and all(prior.get(k) == carried.get(k) for k in compared)
        ):
            if prior.pop("forward_refused", None) is not None:
                atomic_record.write_json_atomic(path, record)
            return {"ok": True, "result": "unchanged", "late": bool(prior.get("late"))}
        late = when > phase_deadline(record, phase)
        entry = {"goals": accepted, "priority_goal_id": priority, "received_at": when, "late": late}
        entry.update(carried)
        if origin_box:
            entry["origin_box"] = origin_box
        if forwarded_by:
            entry["forwarded_by"] = forwarded_by
        slots[phase] = entry
        replies[session_key] = slots
        atomic_record.write_json_atomic(path, record)
        if activity is not None:
            _append_log(
                path,
                {"session_key": session_key, "phase": phase, "at": when, "late": late, "activity": activity},
            )
        return {"ok": True, "result": "stored", "late": late}


def is_orphan(record: Any) -> bool:
    """True for a dict record whose ``orphan`` is true (minted by a reply with no issuing record)."""
    return isinstance(record, dict) and record.get("orphan") is True


def _session_part(key: Any) -> Any:
    """The session id of a reply key: the text after the first ``remote_identity.SEP``, else the key."""
    if isinstance(key, str) and remote_identity.SEP in key:
        return key.split(remote_identity.SEP, 1)[1]
    return key


def held_replies(home: Optional[Path] = None) -> list:
    """Replies held in orphan records, oldest ``received_at`` first.

    Each is ``{roll_call_id, session_key, phase, origin_box, entry}`` for a phase entry with neither
    ``forwarded_at`` nor ``forward_refused``. Unreadable or non-record files are skipped. No spawn.
    """
    base = Path(home) if home is not None else gem_home.resolve_home()
    directory = base / RECORD_DIRNAME
    try:
        files = sorted(directory.glob("*.json"))
    except OSError:
        return []
    held = []
    for file in files:
        if file.name.endswith(".log.jsonl"):
            continue
        try:
            record = atomic_record.read_json_tolerant(file)
        except (OSError, ValueError):
            continue
        if not is_orphan(record) or not isinstance(record.get("replies"), dict):
            continue
        for session_key, reply in record["replies"].items():
            for phase, entry in phase_entries(reply).items():
                if entry.get("forwarded_at") is not None or entry.get("forward_refused") is not None:
                    continue
                held.append({
                    "roll_call_id": record.get("roll_call_id") or file.stem,
                    "session_key": session_key,
                    "phase": phase,
                    "origin_box": entry.get("origin_box"),
                    "entry": entry,
                })
    held.sort(key=lambda h: h["entry"].get("received_at") or 0)
    return held


def settle_held(
    roll_call_id: str,
    session_key: str,
    phase: str,
    received_at: Optional[float] = None,
    refused: Optional[str] = None,
    now: Optional[float] = None,
    home: Optional[Path] = None,
) -> bool:
    """Stamp ``forwarded_at`` (or ``forward_refused: <refused>``) on the held entries of one session and phase.

    Entries match by session id, not exact key, so a ``<box>:<sid>`` entry and a plain ``<sid>`` entry
    of one session both settle. With ``received_at`` an entry whose own ``received_at`` differs (a newer
    reply replaced it) is left alone. True when at least one entry was stamped; False for no orphan
    record, no matching entry, or only replaced entries.
    """
    if phase not in PHASES:
        raise ValueError(f"phase must be one of {PHASES}, got {phase!r}")
    path = record_path(roll_call_id, home)
    when = time.time() if now is None else now
    wanted = _session_part(session_key)
    with atomic_record.holder_lock(path):
        record = atomic_record.read_json_tolerant(path)
        if not is_orphan(record) or not isinstance(record.get("replies"), dict):
            return False
        stamped = False
        for key, reply in record["replies"].items():
            if _session_part(key) != wanted:
                continue
            entry = phase_entries(reply).get(phase)
            if entry is None:
                continue
            if received_at is not None and entry.get("received_at") != received_at:
                continue
            if refused is not None:
                entry["forward_refused"] = refused
            else:
                entry["forwarded_at"] = when
            stamped = True
        if stamped:
            atomic_record.write_json_atomic(path, record)
        return stamped


def _member_names(box: Any) -> list:
    """The verified member names ``box`` resolves to (signed box id, then alias); empty when unlisted."""
    if not isinstance(box, str) or not box:
        return []
    names = []
    for resolve in (member_box.member_for_issuer, member_box.member_box_id):
        found = resolve(box)
        if found and found not in names:
            names.append(found)
    return names


def far_addressee_key(record: Any, session_key: Any, forwarded_by: Any) -> Optional[str]:
    """The ``key`` of the far addressee row a reply from ``forwarded_by`` belongs to, else None.

    The sender is ``forwarded_by`` plus the member names it resolves to. An exact key match wins unless
    the sender and the row's ``box_id`` resolve to different members. Otherwise the session id after
    ``remote_identity.SEP`` must equal the row's session id and the row's ``box_id`` must be the same
    box as a sender name. The box in the reply key is never trusted. Reads the cached membership
    snapshot; spawns nothing.
    """
    if not isinstance(record, dict) or not isinstance(session_key, str) or not session_key:
        return None
    addressees = record.get("addressees")
    far = addressees.get("far") if isinstance(addressees, dict) else None
    rows = [r for r in far or () if isinstance(r, dict) and isinstance(r.get("key"), str)]
    sender_members = _member_names(forwarded_by)
    sender_names = ([forwarded_by] if isinstance(forwarded_by, str) and forwarded_by else []) + sender_members
    same = box_registry.same_box
    exact = next((r for r in rows if r["key"] == session_key), None)
    if exact is not None:
        row_members = _member_names(exact.get("box_id"))
        if sender_members and row_members and not any(same(a, b) for a in sender_members for b in row_members):
            return None
        return exact["key"]
    wanted = _session_part(session_key)
    for row in rows:
        row_sid = row.get("session_id") or _session_part(row["key"])
        if row_sid != wanted:
            continue
        if any(same(row.get("box_id"), name) for name in sender_names):
            return row["key"]
    return None


def log_path(roll_call_id: str, home: Optional[Path] = None) -> Path:
    """``<gem-home>/roll-call/<roll_call_id>.log.jsonl``, the per-EM activity log."""
    return record_path(roll_call_id, home).with_suffix(".log.jsonl")


def _append_log(record_file: Path, entry: dict) -> None:
    with open(record_file.with_suffix(".log.jsonl"), "a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(entry) + "\n")


def record_deliveries(
    roll_call_id: str,
    outcomes: dict,
    now: Optional[float] = None,
    home: Optional[Path] = None,
) -> dict:
    """Merge ``{far key: {ok, reason, state}}`` delivery outcomes into the record, stamping ``at``.

    ``state`` defaults to ``"confirmed"`` when ``ok`` and ``"failed"`` otherwise; an outcome's
    ``message_id`` (the mailbox message a not-yet-drained claude row was sent) is kept.
    """
    when = time.time() if now is None else now
    path = record_path(roll_call_id, home)
    with atomic_record.holder_lock(path):
        record = atomic_record.read_json_tolerant(path)
        if record is None:
            return {"ok": False, "reason": "unknown_roll_call"}
        deliveries = record.setdefault("deliveries", {})
        for key, outcome in outcomes.items():
            ok = bool(outcome.get("ok"))
            deliveries[key] = {
                "ok": ok,
                "reason": outcome.get("reason"),
                "state": outcome.get("state") or ("confirmed" if ok else "failed"),
                "at": when,
            }
            if outcome.get("message_id"):
                deliveries[key]["message_id"] = outcome["message_id"]
        atomic_record.write_json_atomic(path, record)
        return {"ok": True, "recorded": len(outcomes)}


def _addressee_ids(addressees: dict) -> list:
    """``[(key, {ids that count as a reply from it})]`` over local then far addressees."""
    out: list = []
    for row in addressees.get("local", []):
        sid = row.get("session_id")
        out.append((sid, {sid, row.get("name"), row.get("unimatrix_address")} - {None, ""}))
    for row in addressees.get("far", []):
        key = row.get("key")
        out.append((key, {key, row.get("name"), row.get("session_id"), row.get("unimatrix_address")} - {None, ""}))
    return out


def status(roll_call_id: str, home: Optional[Path] = None, now: Optional[float] = None) -> dict:
    """``{phases, goals, replied, missing, undelivered, deliveries}`` for one roll call; reads one file, never writes.

    An unreplied ``handed-off`` delivery whose ``at`` is older than ``CLAUDE_PICKUP_WINDOW_S`` (at
    ``now``, default the wall clock) is listed in ``undelivered`` as state ``failed``, reason
    ``not_picked_up``.

    ``phases`` is ``{<phase>: {replied, missing, late, deadline}}`` for each of ``PHASES``
    (``late`` lists the reply keys received after that phase's deadline); every other key is
    computed over the ``checkin`` phase.

    ``undelivered`` lists ``{key, name, state, reason}`` for each addressee with no reply whose
    delivery state is not ``confirmed`` (``unsent`` when no delivery was recorded).

    ``goals`` is the progress-to-goals brief, one row per goal: ``{goal_id, owner, target,
    measured_now, gap, next_lever, expected_gain, eta, blocked_on, session_key, late, priority}``
    (priority: the goal the replier named as its priority item). Activity
    is never in it. ``replied`` lists the reply keys; ``missing`` lists ``{key, name}`` for each
    addressee no reply is keyed by (by key, session id or name). An unknown roll call returns
    ``{ok: False, reason: "unknown_roll_call"}``.
    """
    record = atomic_record.read_json_tolerant(record_path(roll_call_id, home))
    if record is None:
        return {"ok": False, "reason": "unknown_roll_call"}
    by_phase = {
        p: {key: slots[p] for key, rep in record.get("replies", {}).items() if p in (slots := phase_entries(rep))}
        for p in PHASES
    }
    replies = by_phase["checkin"]
    addressees = record.get("addressees", {})
    names = {}
    for row in addressees.get("local", []):
        names[row.get("session_id")] = row.get("name")
    for row in addressees.get("far", []):
        names[row.get("key")] = row.get("name")
    missing = [
        {"key": key, "name": names.get(key)}
        for key, ids in _addressee_ids(addressees)
        if not (ids & set(replies))
    ]
    deliveries = record.get("deliveries", {})
    undelivered = []
    for key, ids in _addressee_ids(addressees):
        if ids & set(replies):
            continue
        row = deliveries.get(key) or {}
        state = row.get("state") or ("confirmed" if row.get("ok") else ("failed" if row else "unsent"))
        reason = row.get("reason")
        if state == "handed-off" and isinstance(row.get("at"), (int, float)):
            if (time.time() if now is None else now) - row["at"] > CLAUDE_PICKUP_WINDOW_S:
                state, reason = "failed", "not_picked_up"
        if state != "confirmed":
            undelivered.append({"key": key, "name": names.get(key), "state": state, "reason": reason})
    brief = [
        {
            "goal_id": g["goal_id"],
            "owner": g["owner"],
            "target": g["target"],
            "measured_now": g["measured_now"],
            "gap": g["gap"],
            "next_lever": g["next_lever"],
            "expected_gain": g["expected_gain"],
            "eta": g["eta"],
            "blocked_on": g.get("blocked_on"),
            "session_key": key,
            "late": bool(rep.get("late")),
            "priority": g["goal_id"] == rep.get("priority_goal_id"),
        }
        for key, rep in replies.items()
        for g in rep.get("goals", [])
    ]
    reports = [
        {"session_key": key, "late": bool(rep.get("late")), **{k: rep[k] for k in ("jobs", "queued", "eta") if k in rep}}
        for key, rep in replies.items()
        if any(k in rep for k in ("jobs", "queued", "eta"))
    ]
    phases = {}
    for p, got in by_phase.items():
        phases[p] = {
            "replied": list(got),
            "missing": [
                {"key": key, "name": names.get(key)}
                for key, ids in _addressee_ids(addressees)
                if not (ids & set(got))
            ],
            "late": [key for key, entry in got.items() if entry.get("late")],
            "deadline": phase_deadline(record, p),
        }
    return {
        "ok": True,
        "roll_call_id": roll_call_id,
        "deadline": record.get("deadline"),
        "phases": phases,
        "goals": brief,
        "reports": reports,
        "replied": list(replies),
        "missing": missing,
        "undelivered": undelivered,
        "deliveries": deliveries,
    }


def load_record(roll_call_id: str, home: Optional[Path] = None) -> Optional[dict]:
    """The raw record, or None when absent or unreadable."""
    return atomic_record.read_json_tolerant(record_path(roll_call_id, home))
