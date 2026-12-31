"""coordinator_core.ops.dispatch_emit.scout_carry -- the carry record a labels-only research re-emit leaves for the scout inventory it reuses.

Purpose: names the source run, the fire that executed its script and a sha256 of that fire's transcript index, so a
re-run that reuses the prior scouts says which bytes it reused. Writes `<RECORD_DIR_ROOT>/<run_id>/scout-carry.json`.

Negative-spec: never scans the script; never takes the fire that journaled the `dispatch.emit` call (it holds no
scout transcripts); never invents a fire id (unresolved is `fire: null` plus `fire_unresolved`).
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Optional

from coordinator_core.codex_runner.transcript_record import INDEX_NAME

RECORD_NAME = "scout-carry.json"
_SCRIPT_SUFFIX = ".workflow.mjs"

#: Newest-first cap on the fire records searched for the source run's executing fire.
FIRE_SCAN_CAP = 2000


def _executing_fire(root: Path, source_run_id: str) -> tuple[Optional[str], Optional[bytes], str]:
    """`(fire id, index bytes, reason)` of the newest fire whose script is the source run's and whose agents dir holds the index."""
    from coordinator_core.ops import research_rerun_emit_op, warp_run_deliverable

    try:
        registry = research_rerun_emit_op._fire_registry(root)
    except (OSError, RuntimeError) as exc:
        return None, None, f"fire registry unreadable: {exc}"
    records = sorted(
        (e for e in warp_run_deliverable.listing(registry) or () if e.name.endswith(".json")),
        key=lambda e: e.mtime, reverse=True,
    )
    wanted = f"{source_run_id}{_SCRIPT_SUFFIX}"
    named = False
    for entry in records[:FIRE_SCAN_CAP]:
        path = registry / entry.name
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(record, dict) or os.path.basename(str(record.get("script_path") or "")) != wanted:
            continue
        named = True
        artifact_dir = record.get("artifact_dir")
        fire_id = record.get("fire_id") or path.stem
        if not isinstance(artifact_dir, str) or not artifact_dir:
            continue
        try:
            data = (Path(artifact_dir) / "agents" / INDEX_NAME).read_bytes()
        except OSError:
            continue
        return str(fire_id), data, ""
    if named:
        return None, None, f"no fire that executed {source_run_id} holds agents/{INDEX_NAME}"
    return None, None, f"no fire record names {wanted}"


def resolve(root: Path, scratch_dir: str) -> dict:
    """The carry record for a re-emit whose scratch dir is `<RUN_DIR_ROOT>/<source run id>`.

    Raises ValueError when the source run is neither halted nor held (the test `carry_sources` applies).
    Never raises for an unresolvable fire: `fire` and `inventory_digest` are None and `fire_unresolved` says why.
    """
    from coordinator_core.ops.dispatch_emit import pipeline_run, run_hold
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

    root = Path(root)
    source = str(scratch_dir).replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
    state = pipeline_run.pipeline_run_state(root, source)
    if state == "unknown":
        raise ValueError(f"{source} is not an emitted pipeline run")
    if state != "halted" and run_hold.read_hold_state(root / RECORD_DIR_ROOT / source).kind == run_hold.ABSENT:
        raise ValueError(f"{source} is neither halted nor held (state {state})")
    fire, data, reason = _executing_fire(root, source)
    record: dict = {"source_run_id": source, "fire": fire, "inventory_digest": None}
    if fire is None or data is None:
        record["fire"] = None
        record["fire_unresolved"] = reason
    else:
        record["inventory_digest"] = "sha256:" + hashlib.sha256(data).hexdigest()
    return record


def write(root: Path, run_id: str, record: dict) -> Path:
    """Write `record` as `<RECORD_DIR_ROOT>/<run_id>/scout-carry.json` (tmp then replace); returns the path."""
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
    from coordinator_core.session.declared_writes import declare_write

    target = Path(root) / RECORD_DIR_ROOT / run_id / RECORD_NAME
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(RECORD_NAME + ".tmp")
    tmp.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, target)
    declare_write(target)
    return target
