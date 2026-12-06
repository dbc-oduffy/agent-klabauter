"""Grok `[ui.status_line] type = "command"` renderer: peer name, pre-compact budget used, spend."""
from __future__ import annotations

from typing import TYPE_CHECKING

from coordinator_core.tui_status.agy import usd_or_none
from coordinator_core.tui_status.fields import canonical_line, payload_effort, payload_model, resolve_name, spend_text

if TYPE_CHECKING:
    from coordinator_core.tui_status.session_status import SessionStatusStore


def _pct(raw: object) -> float | None:
    return None if isinstance(raw, bool) or not isinstance(raw, (int, float)) else float(raw)


def before_compact(remaining: object, threshold: object) -> float | None:
    """`remaining - (100 - threshold)` clamped at 0; None unless both percentages were observed.

    Codex still reads this. The Grok footer uses `budget_used`.
    """
    remaining, threshold = _pct(remaining), _pct(threshold)
    if remaining is None or threshold is None:
        return None
    return max(0.0, remaining - (100 - threshold))


def budget_used(remaining: object, threshold: object) -> float | None:
    """Percent of the pre-compaction budget already used: `(100 - remaining) / threshold * 100`.

    0 when the window is full, 100 when used reaches the compact threshold. Clamped to that
    range. None unless both percentages were observed and the threshold is positive.
    """
    remaining, threshold = _pct(remaining), _pct(threshold)
    if remaining is None or threshold is None or threshold <= 0:
        return None
    used = max(0.0, 100.0 - remaining)
    return min(100.0, used / threshold * 100.0)


def _store() -> SessionStatusStore:
    from coordinator_core.tui_status.session_status import SessionStatusStore

    return SessionStatusStore()


def workflow_token(session_id: object) -> str | None:
    """`wf <run-id prefix> <outcome or stage>[ exit N]` for the run published to exactly this native session.

    None for a non-UUID id, no run (idle), a superseded registration, or any failed read.
    """
    from coordinator_core.tui_status.session_status import _is_native_uuid

    if not isinstance(session_id, str) or not _is_native_uuid(session_id):
        return None
    try:
        status = _store().read(session_id)
    except Exception:  # noqa: BLE001 - the workflow slot degrades to absent
        return None
    from coordinator_core.tui_status.fields import footer

    return footer(status.run if status is not None else None)


def status_fields(payload: dict) -> dict:
    """The canonical status fields of one Grok statusLine payload; context is the rising pre-compaction budget."""
    window = payload.get("context_window")
    window = window if isinstance(window, dict) else {}
    cost = payload.get("cost")
    # Grok nests the threshold under context_window; the top-level key is the older payload shape.
    threshold = window.get("auto_compact_threshold_percent")
    if threshold is None:
        threshold = payload.get("auto_compact_threshold_percent")
    usd = usd_or_none(cost.get("total_cost_usd") if isinstance(cost, dict) else None)
    return {"name": resolve_name("grok", [payload.get("session_id")]), "model": payload_model(payload),
            "effort": payload_effort(payload),
            "context_pct": budget_used(window.get("remaining_percentage"), threshold),
            "spend": spend_text(usd), "workflow": workflow_token(payload.get("session_id"))}


def line(payload: dict) -> str:
    """The status line for one Grok statusLine payload, through the one canonical formatter."""
    return canonical_line(**status_fields(payload))
