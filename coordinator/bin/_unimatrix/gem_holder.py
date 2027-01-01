"""One answer to "who holds Group EM, and how do I reach them": the verified record, then the live roster.

Stdlib-only and inert on import; the engine and the liveness stamp are imported on first use.
Discovery only: evidence is reported and never becomes a verified sender role.
"""
from __future__ import annotations

import re
import time

from _unimatrix import protocol, sender_role

STATES = ("live", "ambiguous", "vacant", "unknown")
EVIDENCE = ("record", "attested", "roster-name")
# group-em-<token> is the Claude seat. <vendor>-group-em is the same seat on Grok
# (grok-group-em). A longer tail such as worker-group-em-1 is not a seat.
_GEM_NAME = re.compile(r"^(?:group-em(?:-[0-9a-z]+)+|[a-z0-9]+-group-em)$", re.IGNORECASE)
_TEAMMATE = "group-em-assistant"
_ENDED = frozenset({"ended", "dead", "exited", "stopped"})
_RANK = {"record": 0, "attested": 1, "roster-name": 2}


def _read_holder() -> tuple:
    try:
        import lib  # noqa: F401 - puts coordinator/bin/lib on sys.path
        from cc_invoke import require_dispatch_engine_on_path

        require_dispatch_engine_on_path()
        from coordinator_core.group_em import nomination

        return nomination.fleet_holder(), False
    except Exception:  # noqa: BLE001 - any import or read fault is "could not verify", never "vacant"
        return None, True


def _is_mirror(row) -> bool:
    return bool(row.get("unimatrixRemote") or row.get("unimatrixMirror"))


def _box(row) -> str:
    raw = row.get(protocol.BOX_FIELD) or row.get("box") or row.get("unimatrixRemote") or ""
    if raw:
        return protocol.box_id(raw)
    try:
        from _unimatrix import paths

        return paths.local_box()
    except Exception:  # noqa: BLE001 - an unreadable hostname leaves the box blank
        return ""


def _stem(row) -> str:
    far = row.get("unimatrixFarName")
    name = far if isinstance(far, str) and far else str(row.get("name") or "").partition(".")[0]
    return name


def _candidate(row, evidence) -> dict:
    return {"name": _stem(row), "box": _box(row), "address": row.get("name") or "",
            "session_id": row.get("sessionId") or "", "evidence": evidence}


def _live(row, now) -> bool:
    """A row that is not ended or opted out and, when a mirror, carries a fresh stamp of the kind it has."""
    if not isinstance(row, dict) or not isinstance(row.get("name"), str):
        return False
    if row.get("unimatrixCloud"):  # a cloud session never holds the seat, whatever its name or session id says
        return False
    if row.get("status") in _ENDED or row.get(sender_role.ROLE_FIELD) == "none":
        return False
    if not _is_mirror(row):
        return True
    pushed = bool(row.get("unimatrixMirror")) and not row.get("unimatrixRemote") and protocol.far_liveness_fresh(row, now)
    return bool(sender_role._fresh(row, now) or pushed)


def _relayed_mirror(row) -> bool:
    """A pushed mirror whose registered name carries another box's label than its pusher's: a third box relaying
    a session it only mirrors. Mirrors the router's rule of the same name."""
    registered = row.get("unimatrixMirrorName")
    if row.get("unimatrixMirror") is not True or not isinstance(registered, str) or "." not in registered:
        return False
    pusher = str(row.get(protocol.BOX_FIELD) or row.get("unimatrixClient") or "")
    pusher = pusher[:-len(".local")] if pusher.lower().endswith(".local") else pusher
    pusher = re.sub(r"[^A-Za-z0-9_-]+", "-", pusher).strip("-").lower()
    return bool(pusher) and registered.rpartition(".")[2].lower() != pusher


def _seen(row) -> float:
    """Epoch seconds of the newest liveness stamp on a row; 0 when it carries none."""
    stamps = []
    far = row.get(sender_role.FAR_SEEN_FIELD)
    if isinstance(far, (int, float)) and not isinstance(far, bool) and far == far:
        stamps.append(far / 1000.0)
    pushed = row.get(protocol.FAR_LIVE_AT_FIELD)
    if isinstance(pushed, (int, float)) and not isinstance(pushed, bool) and pushed == pushed:
        stamps.append(float(pushed))
    return max(stamps) if stamps else 0.0


def _row_evidence(row, now) -> "str | None":
    if not _live(row, now):
        return None
    if row.get("unimatrixRemote") and not row.get("unimatrixMirror") \
            and row.get(sender_role.ROLE_FIELD) == "group-em":
        return "attested"
    stem = _stem(row)
    if _GEM_NAME.match(stem) and stem.lower() != _TEAMMATE:
        return "roster-name"
    return None


def _roster(rows, now) -> list:
    best = {}
    for index, row in enumerate(rows or ()):
        evidence = _row_evidence(row, now)
        if evidence is None:
            continue
        sid = row.get("sessionId")
        key = sid if isinstance(sid, str) and sid else ("row", index)
        if key not in best or (_RANK[evidence], -_seen(row)) < (_RANK[best[key][0]], -_seen(best[key][1])):
            best[key] = (evidence, row)
    attested = [item for item in best.values() if item[0] == "attested"]
    chosen = attested or list(best.values())
    # A mirror a third box relays back is no candidate beside a direct live row.
    if any(not _relayed_mirror(row) for _, row in chosen):
        chosen = [item for item in chosen if not _relayed_mirror(item[1])]
    found = [_candidate(row, evidence) for evidence, row in chosen]
    return sorted(found, key=lambda c: (c["box"], c["name"], c["session_id"]))


def _from_record(holder, rows, now) -> "dict | None":
    """The holder's address from its newest live row; row order never decides."""
    sid = str(holder.get("session_id") or "")
    if not sid:
        return None
    live = [r for r in rows or () if isinstance(r, dict)
            and sid in (r.get("sessionId"), r.get("session_id"), r.get("target")) and _live(r, now)]
    if not live:
        return None
    row = max(live, key=lambda r: (_seen(r), r["name"]))
    return {"name": _stem(row), "box": str(holder.get("box_id") or ""),
            "address": row["name"], "session_id": sid, "evidence": "record"}


def _recorded(holder) -> dict:
    return {"name": str(holder.get("peer_name") or ""), "box": str(holder.get("box_id") or ""),
            "address": str(holder.get("peer_name") or ""), "session_id": str(holder.get("session_id") or ""),
            "evidence": "record"}


def _unseen(holder, rows, now) -> dict:
    """The recorded far holder with `reason`: why none of its rows on this box counts as live."""
    sid = str(holder.get("session_id") or "")
    stamps = [_seen(r) for r in rows or () if isinstance(r, dict)
              and sid and sid in (r.get("sessionId"), r.get("session_id"), r.get("target"))]
    newest = max(stamps, default=0.0)
    ahead = newest - (time.time() if now is None else now)
    if ahead > sender_role.FRESH_SECONDS:
        reason = f"its last-seen stamp is {int(ahead)}s ahead of this box's clock; check both clocks"
    elif newest:
        reason = "not seen recently on this box"
    else:
        reason = "never seen on this box"
    found = _recorded(holder)
    return {**found, "address": str(holder.get("address") or found["address"]), "reason": reason}


def resolve(rows, *, holder=None, now=None) -> dict:
    """{"state": live|ambiguous|vacant|unknown, "candidates": [{name, box, address, session_id, evidence}]}.

    `rows` are live session rows. `holder` is the engine's `fleet_holder()` result; None reads it
    (False says "read, no holder"). A live record answers first; a remote record with no live row, no
    record and a faulted read fall to the roster. With no roster hit, a read fault is "unknown" with
    no candidate, and a live remote record is "unknown" with that holder as its one candidate, its
    `reason` saying why it is unseen; neither is "vacant". Several roster candidates are all listed
    and none is chosen."""
    fault = False
    if holder is None:
        holder, fault = _read_holder()
    if isinstance(holder, dict) and holder.get("live") is True:
        hit = _from_record(holder, rows, now)
        if hit is not None:
            return {"state": "live", "candidates": [hit]}
    found = _roster(rows, now)
    if not found:
        if isinstance(holder, dict) and holder.get("live") is True:
            if holder.get("remote"):
                return {"state": "unknown", "candidates": [_unseen(holder, rows, now)]}
            return {"state": "live", "candidates": [_recorded(holder)]}
        return {"state": "unknown" if fault else "vacant", "candidates": []}
    return {"state": "live" if len(found) == 1 else "ambiguous", "candidates": found}


__all__ = ["EVIDENCE", "STATES", "resolve"]
