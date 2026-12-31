"""Per-session XS by-hand lane: the record the sizing CLI opens and reads, and the EM's code-edit count.

The record lives at `<session hub>/<sid>/xs-lane.json` (`session_hub_path.hub_for_common`) as
`{kind: xs|residue, base_sha, state: open|spent, paths: [repo-relative]}`. The count is its own file
beside it, `code-edits.json` as `{count, engine_id, paused_until}`, so counting never opens a lane.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Callable, NamedTuple, Optional

#: The EM's by-hand budget. The engine's own XS diff limit is `ops.dispatch_emit.xs_diff_budget`'s.
BUDGET_FILES = 3
BUDGET_LINES = 150
#: PM ruling 2026-12-24 (DR-607): a reminder after a run of code edits without an engine submission, then
#: a pause that ends by itself. The PM left the numbers open; these are engineering choices.
REMIND_AT = 5
PAUSE_AT = 10
PAUSE_S = 600.0

KIND_XS = "xs"
KIND_RESIDUE = "residue"
STATE_OPEN = "open"
STATE_SPENT = "spent"

_LANE_FILENAME = "xs-lane.json"
_EDITS_FILENAME = "code-edits.json"


def lane_path(repo_root, sid: str) -> Path:
    """Raises RuntimeError for a blank sid (it would name a file in the hub root) or an
    unresolvable hub."""
    from coordinator_core.session import core as _core

    if not sid or not sid.strip():
        raise RuntimeError("no session id: no lane record")
    hub = _core._sessions_dir_resolve(str(repo_root))
    if not hub:
        raise RuntimeError(f"session hub unresolvable for {repo_root!s}")
    return Path(hub) / sid / _LANE_FILENAME


def read_lane(repo_root, sid: str) -> Optional[dict]:
    """The session's lane record, or None when absent. An unreadable or malformed record reads as
    a `spent` xs record: the lane fails closed, never open."""
    try:
        path = lane_path(repo_root, sid)
    except Exception:
        return None
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError:
        return _corrupt_record()
    try:
        rec = json.loads(raw)
    except ValueError:
        return _corrupt_record()
    if (
        not isinstance(rec, dict)
        or rec.get("kind") not in (KIND_XS, KIND_RESIDUE)
        or rec.get("state") not in (STATE_OPEN, STATE_SPENT)
        or not isinstance(rec.get("base_sha"), str)
        or not isinstance(rec.get("paths"), list)
    ):
        return _corrupt_record()
    return rec


def _corrupt_record() -> dict:
    return {"kind": KIND_XS, "state": STATE_SPENT, "base_sha": "", "paths": [], "corrupt": True}


def _create_exclusive(repo_root, sid: str, rec: dict) -> bool:
    """Create the record only if none exists. Atomic: a racing opener loses. False for a blank sid."""
    if not sid or not sid.strip():
        return False
    path = lane_path(repo_root, sid)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(rec, sort_keys=True), encoding="utf-8")
    try:
        os.link(tmp, path)
    except FileExistsError:
        return False
    except OSError:
        if path.exists():
            return False
        os.replace(tmp, path)
        return True
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass
    return True


def open_xs_lane(repo_root, sid: str, base_sha: str) -> bool:
    """Open the XS lane at `base_sha`. False, writing nothing, when any record exists."""
    return _create_exclusive(
        repo_root, sid, {"kind": KIND_XS, "base_sha": base_sha, "state": STATE_OPEN, "paths": []}
    )


class CodeEdit(NamedTuple):
    """`count`: edits since the last engine submission or pause; `pause_left`: seconds of pause left, 0 when
    the edit may go ahead."""

    count: int
    pause_left: float = 0.0


def count_code_edit(
    repo_root, sid: str, engine_id: Optional[str], now: float, exempt: Callable[[], bool]
) -> CodeEdit:
    """Count one code edit made at `now` (epoch seconds). `engine_id` names the session's latest engine
    submission or fire (None: none known); a new one ends a pause and restarts the count, and so does
    the pause's own end. `exempt` is asked only when a pause would start or hold: True restarts the
    count instead. An edit refused by a running pause neither counts nor prolongs it. An unreadable
    record counts from zero. Hook calls of one session do not overlap, so no lock."""
    path = lane_path(repo_root, sid).with_name(_EDITS_FILENAME)
    try:
        rec = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        rec = None
    rec = rec if isinstance(rec, dict) else {}
    count = rec.get("count")
    if not isinstance(count, int) or isinstance(count, bool) or count < 0:
        count = 0
    until = rec.get("paused_until")
    if not isinstance(until, (int, float)) or isinstance(until, bool):
        until = None
    seen = rec.get("engine_id")
    if engine_id is not None and engine_id != seen:
        count, seen, until = 0, engine_id, None
    if until is not None:
        # A clock set back would otherwise stretch the pause.
        if now < until <= now + PAUSE_S and not exempt():
            return CodeEdit(count, until - now)
        count, until = 0, None
    count += 1
    if count >= PAUSE_AT:
        if exempt():
            count = 0
        else:
            until = now + PAUSE_S
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps({"count": count, "engine_id": seen, "paused_until": until}), encoding="utf-8")
    os.replace(tmp, path)
    return CodeEdit(count, 0.0 if until is None else until - now)


def touched_s_or_larger(sid: str, repo_root) -> bool:
    """True when this session touched a sizing object whose tshirt is not XS (an unreadable object
    counts as larger). The predicate for the sizing CLI's re-size ratchet."""
    from coordinator_core.session.record_homes import is_sizing_path
    from coordinator_core.session.scope import _TOUCH_RECORD_FILENAME, _read_touch_record_as_legacy_lines
    from coordinator_core.session.scope import parse_touch_event

    try:
        sink = lane_path(repo_root, sid).parent / _TOUCH_RECORD_FILENAME
        lines, degraded = _read_touch_record_as_legacy_lines(sink)
    except Exception:
        return False
    if degraded:
        return False
    rels = {p for p in (parse_touch_event(ln)[2] for ln in lines) if p and is_sizing_path(p)}
    if not rels:
        return False
    import yaml

    for rel in rels:
        try:
            with open(os.path.join(str(repo_root), rel), "r", encoding="utf-8") as fh:
                obj = yaml.safe_load(fh)
        except (OSError, yaml.YAMLError):
            return True
        est = obj.get("estimate") if isinstance(obj, dict) else None
        if isinstance(est, dict):
            tshirt = est.get("tshirt")
        else:
            tshirt = obj.get("tshirt") if isinstance(obj, dict) else None
        if tshirt != "XS":
            return True
    return False
