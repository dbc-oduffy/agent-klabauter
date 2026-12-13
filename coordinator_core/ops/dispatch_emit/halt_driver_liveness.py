"""Join a halted marker to the liveness of the fire driver that owns its run.

`halt_driver_state` answers, for one halted run, whether the owning fire driver is still alive: one marker read,
one fire record read, one pid probe, no spawn. It never raises; a probe that cannot run reports `unknown`.
"""
from __future__ import annotations

from pathlib import Path
from typing import Mapping

LIVE = "live"
GONE = "gone"
UNKNOWN = "unknown"

_LIVE_FIRE_STATES = ("pending", "running")


def _answer(state: str, fire_id: str | None, reason: str) -> dict:
    return {"state": state, "fire_id": fire_id, "reason": reason}


def halt_driver_state(
    repo_root: Path | str, run_id: str, marker: Mapping, *, record: Mapping | None = None
) -> dict:
    """Return `{"state": "live"|"gone"|"unknown", "fire_id": str|None, "reason": str}` for a halted run.

    The fire id is the marker's `fire_id`; without one, the registry's unique owner of `run_id` (a whole-registry
    scan, named in the reason). `live` only when the fire record's state is pending or running and its driver pid
    is alive with a matching birth. A caller already holding the refreshed fire record passes it as `record` and
    no record is re-read. Never raises: any exception is `unknown` naming the exception class."""
    fire_id: str | None = None
    try:
        from coordinator_core.ops.dispatch_emit import halted_run
        from coordinator_core.ops.workflow_fire import fire

        cwd = str(repo_root)
        scanned = False
        marker_fire = marker.get(halted_run.HALT_FIRE_FIELD) if isinstance(marker, Mapping) else None
        if isinstance(marker_fire, str) and marker_fire:
            fire_id = marker_fire
        else:
            from coordinator_core.ops.workflow_fire import session_runs

            ownership = session_runs.resolve_run_fire(cwd, run_id)
            scanned = True
            fire_id = ownership.fire_id
            if fire_id is None:
                return _answer(
                    UNKNOWN, None,
                    f"marker names no fire id and the registry scan found no unique owner of {run_id} "
                    f"({ownership.status})",
                )
            if record is None:
                record = ownership.record
        how = "registry scan (marker carries no fire_id)" if scanned else "marker fire_id"
        if record is None:
            record = fire._read_record(fire._record_path(fire._registry_dir(cwd), fire_id))
        if record is None:
            return _answer(UNKNOWN, fire_id, f"fire record for {fire_id} unreadable (resolved by {how})")
        state = record.get("state")
        if state not in _LIVE_FIRE_STATES:
            return _answer(GONE, fire_id, f"fire {fire_id} state is {state}; no driver owns the run ({how})")
        if fire._driver_live(dict(record)):
            return _answer(LIVE, fire_id, f"fire {fire_id} driver pid {record.get('pid')} is alive ({how})")
        return _answer(GONE, fire_id, f"fire {fire_id} driver pid {record.get('pid')} is not alive ({how})")
    except Exception as error:
        return _answer(UNKNOWN, fire_id, f"driver liveness probe failed: {type(error).__name__}")
