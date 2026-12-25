"""Read workflow launch records for edit ownership, session routing and poll accounting."""

from __future__ import annotations
import json
from coordinator_core.temp_layout import managed_tempdir

POLL_TOOLS = frozenset(
    {"TaskList", "TaskGet", "TaskOutput", "ReadNotifications"}
)


def _tmpdir() -> str:
    return str(managed_tempdir())


def _run_ids_in_flight(tmpdir: str, session_id: str) -> list:
    """`run_id`s this session's own workflow-run records name, read off
    the session's `launch_records` dir. Best-effort scan; any I/O error yields an empty list (no
    in-flight run seen), which is the fail-open direction — never claim a run is in flight on a
    read error."""
    try:
        from coordinator_core import launch_records

        ids = []
        for path in launch_records.session_record_paths(tmpdir, session_id):
            record = launch_record(path)
            run_id = record.get("run_id") if record else None
            if isinstance(run_id, str) and run_id:
                ids.append(run_id)
        return ids
    except Exception:
        return []


_LAUNCH_RECORDS: dict = {}


def launch_record(path: str) -> dict | None:
    """The parsed `workflow-run-*.json` launch record at `path`; None when unreadable (not cached,
    so a record caught mid-write is read again next time)."""
    record = _LAUNCH_RECORDS.get(path)
    if record is not None:
        return record
    try:
        with open(path, "r", encoding="utf-8") as fh:
            record = json.load(fh)
    except Exception:
        return None
    if not isinstance(record, dict):
        return None
    _LAUNCH_RECORDS[path] = record
    return record


def session_workflow_run_ids(session_id: str) -> list:
    """`run_id`s of every Workflow run this session launched; empty on any read error."""
    return _run_ids_in_flight(_tmpdir(), session_id)
