"""The one working exit of a run state: `working_exit(root, run_id)` names the call that retires or resumes it."""

from __future__ import annotations

import json
from pathlib import Path

from coordinator_core.ops.dispatch_emit import halted_run
from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage, record_dir
from coordinator_core.ops.dispatch_emit.halt_pauses import resume_command_for

CALL_RESUME = "resume"
CALL_ABANDON = "abandon"
CALL_NONE = "none"
_ABANDON_OP = "dispatch.minted_run"


def abandon_command_for(run_id: str) -> str:
    """The single command that abandons `run_id` through `dispatch.minted_run`."""
    return f"coordinator-invoke {_ABANDON_OP} '{json.dumps({'run_id': run_id, 'action': 'abandon'}, separators=(',', ':'))}'"


def _composable_resume(marker: dict, run_id: str) -> bool:
    """True when a resume script can be composed from `marker`: it names its sizing and is not closed behind a
    different successor run."""
    if not marker.get("sizing_rel") or not marker.get("halted"):
        return False
    evidence = marker.get(halted_run.SUPERSEDED_EVIDENCE_FIELD)
    successor = evidence.get("successor") if isinstance(evidence, dict) else None
    return not (marker.get("status") == halted_run.STATUS_SUPERSEDED and successor and successor != run_id)


def working_exit(root, run_id: str) -> dict:
    """`{"call": "resume"|"abandon"|"none", "command": str}`: the call that exits `run_id`'s state.

    `none` (empty command): the run is executing (a live fire, or a live owning session while its marker is not a
    resumable `halted`) or already landed or closed.
    `resume`: a `halted.json` of any kind from which a resume script composes. `abandon`: every other run."""
    from coordinator_core.warm.live_runs import run_owner_holds

    base = Path(root)
    if halted_run.fire_live(base, run_id):
        return {"call": CALL_NONE, "command": ""}
    try:
        marker = halted_run._read(record_dir(base, run_id)) or {}
    except (OSError, ValueError):
        marker = {}
    # A `halted` marker outranks the owner's stale non-terminal stage: nothing resumed it, so no workflow runs.
    halted_resumable = marker.get("status") == halted_run.STATUS_HALTED and _composable_resume(marker, run_id)
    if not halted_resumable and run_owner_holds(base, run_id):
        return {"call": CALL_NONE, "command": ""}
    if marker.get("status") in (halted_run.STATUS_LANDED, halted_run.STATUS_CLOSED):
        return {"call": CALL_NONE, "command": ""}
    if (read_run_stage(base, run_id) or {}).get("stage") == "landed":
        return {"call": CALL_NONE, "command": ""}
    if marker and _composable_resume(marker, run_id):
        return {"call": CALL_RESUME, "command": resume_command_for(run_id)}
    return {"call": CALL_ABANDON, "command": abandon_command_for(run_id)}
