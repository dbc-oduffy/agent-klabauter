"""Bounded observed Codex status and derived lifetime spend cache."""
import sys
import threading
import uuid

from coordinator_core.codex_status import MID_TURN, WORKFLOW_PROGRESS
from coordinator_core.ipc import register_op, CallerFacingValidationError
from coordinator_core.group_em.atomic_record import LockTimeout

PARAMS_SCHEMA = {
    "type": "object", "properties": {
        "session_id": {"type": "string", "format": "uuid", "description": "Genuine root thread UUID; defaults to carried CODEX_THREAD_ID."},
        **{name: {"type": "array", "maxItems": 64, "items": {"type": "string"}} for name in ("rollouts", "discover_dirs", "event_journals")},
        "coverage_manifest": {"type": "string", "description": "Producer-owned coverage receipt with matching session_id and subagents/workflows booleans."},
        "byte_budget": {"type": "integer", "minimum": 1, "maximum": 4194304, "default": 4194304},
    }, "additionalProperties": False,
}


REFRESH_EVENTS = ("SessionStart", "Stop", "SubagentStop", "PostCompact", WORKFLOW_PROGRESS, MID_TURN)
REFRESH_PAYLOAD_KEYS = ("session_id", "cwd", "transcript_path", "agent_transcript_path")
REFRESH_PARAMS_SCHEMA = {
    "type": "object", "properties": {
        "event": {"type": "string", "enum": list(REFRESH_EVENTS)},
        **{name: {"type": "string"} for name in REFRESH_PAYLOAD_KEYS},
    }, "required": ["event", "session_id", "cwd"], "additionalProperties": False,
}


MAX_CONCURRENT_REFRESHES = 4
MAX_PENDING_PROGRESS = 64
MAX_PENDING_LIFECYCLE = 64
_refresh_slots = threading.BoundedSemaphore(MAX_CONCURRENT_REFRESHES)
# Taken by a workflow-progress refresh only, when every shared slot is busy.
_progress_slots = threading.BoundedSemaphore(1)
_refresh_lock = threading.Lock()
_active_sessions: set[str] = set()
_pending_refreshes: list[tuple[str, dict, str]] = []
# Sessions whose running refresh is mid-turn; while any is, a lifecycle refresh queues instead of being skipped.
_mid_turn_sessions: set[str] = set()


def _session_key(sid: str | None) -> str:
    if not sid:
        return ""
    try:
        return str(uuid.UUID(sid))
    except ValueError:
        return sid


def _queue_refresh(key: str, payload: dict, event: str) -> dict:
    progress = event == WORKFLOW_PROGRESS
    if progress or event == MID_TURN:
        for index, (queued_key, _, queued_event) in enumerate(_pending_refreshes):
            if queued_key == key and queued_event == event:
                _pending_refreshes[index] = (key, payload, event)
                return {"accepted": True, "queued": True}
    if event != MID_TURN:
        limit = MAX_PENDING_PROGRESS if progress else MAX_PENDING_LIFECYCLE
        if sum((queued_event == WORKFLOW_PROGRESS) == progress
               for _, _, queued_event in _pending_refreshes if queued_event != MID_TURN) >= limit:
            if progress:
                return {"accepted": False, "skipped": "progress queue full"}
            return {"accepted": True, "skipped": "busy"}
        if not progress:
            # A lifecycle refresh reads all the usage a waiting mid-turn one would.
            _pending_refreshes[:] = [item for item in _pending_refreshes if (item[0], item[2]) != (key, MID_TURN)]
    _pending_refreshes.append((key, payload, event))
    return {"accepted": True, "queued": True}


def _apply_refresh(payload: dict, event: str) -> None:
    from coordinator_core.codex_status.hook import handle, record_result

    try:
        result = handle(payload, event)
    except Exception as exc:  # noqa: BLE001 -- the ack already left; last-refresh.json is the failure surface
        reason = f"{type(exc).__name__}: {exc}"
        record_result(payload.get("session_id"), event, {"updated": False, "reason": reason})
        print(f"codex status: {reason}", file=sys.stderr)
        return
    quiet = event == MID_TURN or result.get("reason") in {"unchanged", "no exact registered route alias"}
    if not result.get("updated") and not quiet:
        print(f"codex status: {result.get('reason')}", file=sys.stderr)


def _activate(key: str, event: str) -> None:
    _active_sessions.add(key)
    if event == MID_TURN:
        _mid_turn_sessions.add(key)


def _deactivate(key: str) -> None:
    _active_sessions.discard(key)
    _mid_turn_sessions.discard(key)


def _next_refresh(slot: threading.Semaphore) -> tuple[tuple[str, dict, str] | None, threading.Semaphore]:
    """Pop the next runnable refresh for the holder of ``slot``; call under ``_refresh_lock``.

    Mid-turn work goes last. The progress slot takes progress work first, and takes anything else
    only by moving to a free shared slot, so work queued behind it is never stranded.
    """
    ready = [i for i, (key, _, _) in enumerate(_pending_refreshes) if key not in _active_sessions]
    ready.sort(key=lambda i: _pending_refreshes[i][2] == MID_TURN)
    if slot is _progress_slots:
        progress = [i for i in ready if _pending_refreshes[i][2] == WORKFLOW_PROGRESS]
        if progress:
            ready = progress
        elif ready and _refresh_slots.acquire(blocking=False):
            slot.release()
            slot = _refresh_slots
        else:
            ready = []
    return (_pending_refreshes.pop(ready[0]) if ready else None), slot


def _refresh_worker(payload: dict, event: str, slot: threading.Semaphore) -> None:
    key = _session_key(payload.get("session_id"))
    try:
        while True:
            _apply_refresh(payload, event)
            with _refresh_lock:
                _deactivate(key)
                queued, slot = _next_refresh(slot)
                if queued is None:
                    slot.release()
                    return
                key, payload, event = queued
                _activate(key, event)
    except BaseException:
        with _refresh_lock:
            _deactivate(key)
            slot.release()
        raise


@register_op("codex_status.refresh", params_schema=REFRESH_PARAMS_SCHEMA)
def refresh(params, repo_root=None) -> dict:
    """Run the Codex lifecycle status refresh (rollout snapshot, app-server title set) off the caller's wait.

    Acknowledges at once. Refreshes for one session are applied sequentially so a delayed
    lifecycle snapshot cannot overwrite newer workflow progress. Different sessions share the
    four daemon workers, plus one kept for workflow progress. A mid-turn (PostToolUse) refresh
    waits at most once per session and is dropped when every worker is busy. Failures are
    recorded in the session's last-refresh.json; a mid-turn non-update is not printed to stderr.
    """
    p = params if isinstance(params, dict) else {}
    unknown = set(p) - {"event", *REFRESH_PAYLOAD_KEYS}
    if unknown:
        raise CallerFacingValidationError(f"codex_status.refresh: unknown fields {sorted(unknown)}")
    event = p.get("event")
    if event not in REFRESH_EVENTS:
        raise CallerFacingValidationError("codex_status.refresh: unsupported refresh event")
    payload = {key: p[key] for key in REFRESH_PAYLOAD_KEYS if isinstance(p.get(key), str)}
    progress = event == WORKFLOW_PROGRESS
    sid = payload.get("session_id")
    if not sid:
        raise CallerFacingValidationError("codex_status.refresh: session_id is required")
    key = _session_key(sid)
    with _refresh_lock:
        if key in _active_sessions:
            return _queue_refresh(key, payload, event)
        slot = _refresh_slots
        if not slot.acquire(blocking=False):
            slot = _progress_slots
            if not (progress and slot.acquire(blocking=False)):
                if progress or event == "SubagentStop" or (_mid_turn_sessions and event != MID_TURN):
                    return _queue_refresh(key, payload, event)
                return {"accepted": True, "skipped": "busy"}
        _activate(key, event)
    try:
        threading.Thread(target=_refresh_worker, args=(payload, event, slot), name="codex-status-refresh", daemon=True).start()
    except BaseException:
        with _refresh_lock:
            _deactivate(key)
            slot.release()
        raise
    return {"accepted": True}


@register_op("codex_status.snapshot", params_schema=PARAMS_SCHEMA)
def snapshot(params, repo_root=None):
    """Render exact registered routing alias, observed model/effort/context, and tree API-cost estimate.

    Reads bounded appended JSONL usage from explicit or registered transcript paths.
    Fork history is deduplicated, subagents join only by explicit parent identity,
    and unavailable prices or child/workflow coverage remain visible as incomplete.
    Writes only a derived per-session cache; never changes Codex UI, routing, or services.
    """
    from coordinator_core.codex_status.__main__ import snapshot as collect
    p = params if isinstance(params, dict) else {}
    unknown = set(p) - set(PARAMS_SCHEMA["properties"])
    if unknown:
        raise CallerFacingValidationError(f"codex_status.snapshot: unknown fields {sorted(unknown)}")
    for key in ("rollouts", "discover_dirs", "event_journals"):
        if key in p and (not isinstance(p[key], list) or any(not isinstance(v, str) for v in p[key])):
            raise CallerFacingValidationError(f"{key} must be a string list")
        if len(p.get(key, [])) > 64:
            raise CallerFacingValidationError(f"{key} accepts at most 64 paths")
    if len(p.get("discover_dirs", [])) > 4:
        raise CallerFacingValidationError("discover_dirs accepts at most four explicitly selected directories")
    budget = p.get("byte_budget", 4194304)
    if isinstance(budget, bool) or not isinstance(budget, int) or not 1 <= budget <= 4194304:
        raise CallerFacingValidationError("byte_budget must be 1..4194304")
    try:
        return collect(p)
    except (OSError, ValueError, TypeError, KeyError, LockTimeout) as exc:
        raise CallerFacingValidationError(f"codex_status.snapshot: {exc}") from exc
