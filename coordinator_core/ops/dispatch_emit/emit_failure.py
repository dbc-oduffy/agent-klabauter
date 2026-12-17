"""A failed emit of an announced run: recorded as a `run_failed` halt marker plus a refusal-log line, read back by the deferred start.

The module top imports stdlib only: the submit hook imports it on its hot path.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

REFUSAL_LOG_REL = ".coordinator-local/engine-ask-refusals.jsonl"
REFUSAL_EMIT_FAILED = "emit-failed"
REFUSAL_LOG_CAP_BYTES = 1 << 20
LOG_SOURCE = "dispatch.emit"
_RUN_FAILED = "run_failed"
ORIGIN_DETACHED_EMIT = "detached-emit"
FAILURE_ORIGIN_FIELD = "failure_origin"


def append_refusal_log(root: Path, entry: dict) -> bool:
    """Append `entry` as one JSON line to `root`'s refusal log, trimming it to its newest half past the cap.

    True when the line landed. Trap: the trim is atomic so a crash never empties the log, but an append racing it can lose its one line.
    """
    log = Path(root) / REFUSAL_LOG_REL
    log.parent.mkdir(parents=True, exist_ok=True)
    if log.is_file() and log.stat().st_size > REFUSAL_LOG_CAP_BYTES:
        from coordinator_core.atomic_replace import atomic_write_bytes

        tail = log.read_bytes()[-(REFUSAL_LOG_CAP_BYTES // 2):]
        atomic_write_bytes(log, tail[tail.find(b"\n") + 1:])
    with log.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return True


def record(
    root: Path, run_id: str, *, sizing_rel: Optional[str], refusal: str, session_id: Optional[str],
    locations: Optional[list] = None, origin: Optional[str] = None,
) -> bool:
    """Land `refusal` as a `run_failed` halt marker in the run's record dir, then log it in `REFUSAL_LOG_REL`.

    `locations` (a rulings-gate refusal's hits) land in the marker as `ruling_locations`.
    `origin`, when set, lands in the marker as `FAILURE_ORIGIN_FIELD`; None adds no field.

    True when the marker landed, so the id stays answerable to `dispatch.minted_run` and `read` returns the text.
    A failed log append never turns a landed marker into False.
    """
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.ops.dispatch_emit.halted_run import write_halt_marker

    try:
        write_halt_marker(
            record_dir(root, run_id), halted=_RUN_FAILED, sizing_rel=sizing_rel, reason=refusal,
            ruling_locations=locations, extra={FAILURE_ORIGIN_FIELD: origin} if origin else None,
        )
    except (OSError, ValueError):
        return False
    try:
        append_refusal_log(root, {
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "session_id": session_id,
            "run_id": run_id,
            "refusal": refusal,
            "source": LOG_SOURCE,
        })
    except OSError:
        pass
    return True


def log_housekeeping(root: Path, script_path: str, refusal: str) -> None:
    """Append `refusal` as one `CHILD FAILED` line naming `script_path` to `state/housekeeping-failures.log` (the log's one writer, `detached_spawn.record_child_failure`); never raises."""
    try:
        from coordinator_core.ops.ceremony.detached_spawn import record_child_failure

        record_child_failure(str(root), script_path, exc=RuntimeError(refusal))
    except Exception:
        pass


def read(root: Path, run_id: str) -> Optional[str]:
    """The `run_failed` halt reason of the run's record dir; None when it has no such marker or no reason."""
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    try:
        marker = halted_run._read(record_dir(root, run_id))
    except ValueError:
        return None
    if not marker or marker.get("status") != halted_run.STATUS_HALTED or marker.get("halted") != _RUN_FAILED:
        return None
    reason = marker.get(halted_run.HALT_REASON_FIELD)
    return reason if isinstance(reason, str) and reason else None
