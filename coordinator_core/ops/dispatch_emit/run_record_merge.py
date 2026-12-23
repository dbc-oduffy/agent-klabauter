"""Deterministic, side-symmetric resolution of merge conflicts on cross-box run records and the plan they name.

Pure: no git, no file IO. Blobs arrive through the caller's batch reader.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import PurePosixPath
from typing import Callable, Iterable, Mapping, Optional, Tuple

from coordinator_core.ops.dispatch_emit.ask_contract import HALT_PLAN_FIELD
from coordinator_core.ops.dispatch_emit.halted_run import (
    HALT_FIRE_FIELD,
    HALT_HISTORY_FIELD,
    HALT_HISTORY_MAX,
    HALT_REASON_FIELD,
    HALTED_AT_FIELD,
    HALTED_FILE,
    STATUS_SUPERSEDED,
)
from coordinator_core.ops.state_commit_policy import is_cross_box_record

_SUPERSEDED_BY_FIELD = "superseded_by"
_PLAN_SUFFIX = ".md"
_OLDEST = datetime.min.replace(tzinfo=timezone.utc)

#: `read_sides(rels)` -> `{rel: (ours_bytes, theirs_bytes)}`; None for a side that has no blob.
ReadSides = Callable[[list], Mapping[str, Tuple[Optional[bytes], Optional[bytes]]]]


def is_run_record(rel: str) -> bool:
    """True when `rel` is a cross-box run record this module can resolve on its path alone."""
    return is_cross_box_record(rel)


def _canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _record(data: bytes) -> dict:
    value = json.loads(data.decode("utf-8"))
    if not isinstance(value, dict):
        raise ValueError("halt record is not a JSON object")
    return value


def _current(record: dict) -> dict:
    return {k: v for k, v in record.items() if k != HALT_HISTORY_FIELD}


def _history(record: dict) -> list:
    history = record.get(HALT_HISTORY_FIELD)
    return history if isinstance(history, list) else []


def _superseded(record: dict) -> bool:
    return record.get("status") == STATUS_SUPERSEDED or bool(record.get(_SUPERSEDED_BY_FIELD))


def _contains(record: dict, other: dict) -> bool:
    """True when `record`'s history holds `other`'s current halt."""
    if not other.get("halted"):
        return False
    keys = ("halted", HALT_REASON_FIELD, HALT_FIRE_FIELD)
    wanted = [other.get(k) for k in keys]
    return any(isinstance(e, dict) and [e.get(k) for k in keys] == wanted for e in _history(record))


def _stamp(record: dict) -> datetime:
    raw = record.get(HALTED_AT_FIELD)
    if not isinstance(raw, str):
        return _OLDEST
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return _OLDEST
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _age_key(record: dict) -> tuple:
    return (_stamp(record), _sha(_canonical(record).encode("utf-8")))


def _ours_wins(ours: dict, theirs: dict) -> Optional[bool]:
    """Which side's halt record is current; None when the two are the same record."""
    if _canonical(ours) == _canonical(theirs):
        return None
    if _superseded(ours) != _superseded(theirs):
        return _superseded(ours)
    newer_ours, newer_theirs = _contains(ours, theirs), _contains(theirs, ours)
    if newer_ours != newer_theirs:
        return newer_ours
    return _age_key(ours) > _age_key(theirs)


def _merged(winner: dict, loser: dict) -> bytes:
    history = list(_history(winner))
    seen = {_canonical(e) for e in history}
    incoming = list(_history(loser))
    if _canonical(_current(loser)) != _canonical(_current(winner)):
        incoming.append(_current(loser))
    for entry in incoming:
        key = _canonical(entry)
        if key not in seen:
            seen.add(key)
            history.append(entry)
    out = dict(winner)
    if history:
        # The loser's current halt is appended last, so trimming from the front keeps it.
        out[HALT_HISTORY_FIELD] = history[-HALT_HISTORY_MAX:]
    return (json.dumps(out, indent=2, sort_keys=True) + "\n").encode("utf-8")


def resolve_halted(ours: bytes, theirs: bytes) -> bytes:
    """The merged `halted.json` of two sides, identical under argument swap.

    The winner is, in order: the superseded side; the side whose history holds the other's current halt;
    the newer `halted_at`; the larger canonical sha256. The loser's halts land in the winner's history.
    Raises ValueError when a side is not a JSON object.
    """
    a, b = _record(ours), _record(theirs)
    if _ours_wins(a, b) is False:
        a, b = b, a
    return _merged(a, b)


def _larger(ours: bytes, theirs: bytes) -> bytes:
    """The side whose canonical JSON has the larger sha256. Raises ValueError on a non-JSON side."""
    def key(data: bytes) -> tuple:
        return (_sha(_canonical(json.loads(data.decode("utf-8"))).encode("utf-8")), _sha(data))

    return ours if key(ours) >= key(theirs) else theirs


def resolve_set(conflicted: Iterable[str], read_sides: ReadSides) -> Optional[dict]:
    """`{rel: bytes}` resolving every conflicted path, or None when any one is not engine-resolvable.

    Resolvable: a run record present on both sides (`halted.json` must parse; another record must parse only
    when its run's `halted.json` picks no winner), and a `.md` plan named by the winning record
    of a conflicted `halted.json`. When several runs name one plan, a superseded winner ranks first, then
    the newer stamp. `read_sides` is called at most twice (records, then plans), never per path.
    """
    paths = list(conflicted)
    records = [p for p in paths if is_run_record(p)]
    plans = [p for p in paths if not is_run_record(p)]
    if plans and (not records or not all(p.endswith(_PLAN_SUFFIX) for p in plans)):
        return None
    if not records:
        return {}
    sides = read_sides(records)
    if any(None in sides.get(p, (None, None)) for p in records):
        return None

    out: dict = {}
    run_winner: dict = {}  # run dir -> ours_wins
    plan_claims: dict = {}  # plan rel -> ((superseded, age key), halted rel, ours_wins)
    try:
        for rel in records:
            if PurePosixPath(rel).name != HALTED_FILE:
                continue
            ours, theirs = (_record(d) for d in sides[rel])
            ours_wins = _ours_wins(ours, theirs)
            winner, loser = (theirs, ours) if ours_wins is False else (ours, theirs)
            out[rel] = _merged(winner, loser)
            run_winner[PurePosixPath(rel).parent] = ours_wins
            plan = winner.get(HALT_PLAN_FIELD)
            if isinstance(plan, str):
                claim = ((_superseded(winner), _age_key(winner)), rel, ours_wins)
                held = plan_claims.get(plan)
                if held is None or claim[:2] > held[:2]:
                    plan_claims[plan] = claim
        for rel in records:
            if rel in out:
                continue
            ours_wins = run_winner.get(PurePosixPath(rel).parent)
            ours, theirs = sides[rel]
            out[rel] = _larger(ours, theirs) if ours_wins is None else (ours if ours_wins else theirs)
    except ValueError:
        return None

    if plans:
        if any(p not in plan_claims for p in plans):
            return None
        plan_sides = read_sides(plans)
        for rel in plans:
            ours, theirs = plan_sides.get(rel, (None, None))
            if ours is None or theirs is None:
                return None
            ours_wins = plan_claims[rel][2]
            if ours_wins is None:
                ours_wins = _sha(ours) >= _sha(theirs)
            out[rel] = ours if ours_wins else theirs
    return out
