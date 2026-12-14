"""One answer to "who holds Group EM, and how do I reach them": the verified record, then the live roster.

Stdlib-only and inert on import; the engine and the liveness stamp are imported on first use.
Discovery only: evidence is reported and never becomes a verified sender role.
"""
from __future__ import annotations

import re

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


def _row_evidence(row, now) -> "str | None":
    if not isinstance(row, dict) or not isinstance(row.get("name"), str):
        return None
    if row.get("status") in _ENDED or row.get(sender_role.ROLE_FIELD) == "none":
        return None
    mirror = _is_mirror(row)
    fresh = sender_role._fresh(row, now) if mirror else True
    if row.get("unimatrixRemote") and not row.get("unimatrixMirror") \
            and row.get(sender_role.ROLE_FIELD) == "group-em" and fresh:
        return "attested"
    stem = _stem(row)
    pushed = bool(row.get("unimatrixMirror")) and not row.get("unimatrixRemote") and protocol.far_liveness_fresh(row, now)
    if _GEM_NAME.match(stem) and stem.lower() != _TEAMMATE and (fresh or pushed):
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
        if key not in best or _RANK[evidence] < _RANK[best[key][0]]:
            best[key] = (evidence, row)
    attested = [item for item in best.values() if item[0] == "attested"]
    chosen = attested or list(best.values())
    found = [_candidate(row, evidence) for evidence, row in chosen]
    return sorted(found, key=lambda c: (c["box"], c["name"], c["session_id"]))


def _from_record(holder, rows) -> "dict | None":
    sid = str(holder.get("session_id") or "")
    row = next((r for r in rows or () if isinstance(r, dict) and sid
                and sid in (r.get("sessionId"), r.get("session_id"), r.get("target"))), None)
    remote = bool(holder.get("remote"))
    if row is None and remote:
        return None
    address = row["name"] if row is not None and isinstance(row.get("name"), str) else (
        "" if remote else str(holder.get("peer_name") or ""))
    if not address:
        return None
    return {"name": str(holder.get("peer_name") or (_stem(row) if row else "")), "box": str(holder.get("box_id") or ""),
            "address": address, "session_id": sid, "evidence": "record"}


def _addressless(holder) -> dict:
    return {"name": str(holder.get("peer_name") or ""), "box": str(holder.get("box_id") or ""),
            "address": "", "session_id": str(holder.get("session_id") or ""), "evidence": "record"}


def resolve(rows, *, holder=None, now=None) -> dict:
    """{"state": live|ambiguous|vacant|unknown, "candidates": [{name, box, address, session_id, evidence}]}.

    `rows` are live session rows. `holder` is the engine's `fleet_holder()` result; None reads it
    (False says "read, no holder"). A live record answers first; a remote record with no row, no
    record and a faulted read fall to the roster. A read fault with no roster hit is "unknown",
    never "vacant". Several roster candidates are all listed and none is chosen."""
    fault = False
    if holder is None:
        holder, fault = _read_holder()
    if isinstance(holder, dict) and holder.get("live") is True:
        hit = _from_record(holder, rows)
        if hit is not None:
            return {"state": "live", "candidates": [hit]}
    found = _roster(rows, now)
    if not found:
        if isinstance(holder, dict) and holder.get("live") is True and not holder.get("remote"):
            return {"state": "live", "candidates": [_addressless(holder)]}
        return {"state": "unknown" if fault else "vacant", "candidates": []}
    return {"state": "live" if len(found) == 1 else "ambiguous", "candidates": found}


__all__ = ["EVIDENCE", "STATES", "resolve"]
