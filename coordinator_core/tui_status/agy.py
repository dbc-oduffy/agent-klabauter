"""agy statusLine fields: name from the registry, pre-compaction budget used, spend from cost or priced lifetime tokens."""
from __future__ import annotations

from typing import TYPE_CHECKING

from coordinator_core.tui_status.fields import canonical_line, payload_effort, payload_model, resolve_name, spend_text
from coordinator_core.usage.price_table import estimate_usd

if TYPE_CHECKING:
    from coordinator_core.tui_status.session_status import SessionStatusStore

MIN_VISIBLE_USD = 0.005  # a cost below one rounded cent is unpriced, not "$0.00"


def _pct(raw: object) -> float | None:
    return None if isinstance(raw, bool) or not isinstance(raw, (int, float)) else float(raw)


def context_pct(payload: dict) -> float | None:
    """Percent of the pre-compaction budget used, rising to 100 at compaction; None unless agy reports a threshold.

    invariant: a window percentage without the compaction threshold is not a before-compact figure, so it renders unknown.
    """
    window = payload.get("context_window")
    window = window if isinstance(window, dict) else payload
    remaining = _pct(window.get("remaining_percentage"))
    if remaining is None:
        used = _pct(window.get("used_percentage"))
        if used is not None:
            remaining = max(0.0, min(100.0, 100.0 - used))
    threshold = window.get("auto_compact_threshold_percent")
    if threshold is None:
        threshold = payload.get("auto_compact_threshold_percent")
    from coordinator_core.tui_status.grok import budget_used
    return budget_used(remaining, threshold)


def usd_or_none(raw: object) -> float | None:
    """A finite cost at or above MIN_VISIBLE_USD, else None; a dict contributes `total_cost_usd`."""
    if isinstance(raw, dict):
        raw = raw.get("total_cost_usd")
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    return float(raw) if raw >= MIN_VISIBLE_USD and raw != float("inf") else None


def _model_id(payload: dict) -> str | None:
    model = payload.get("model")
    if isinstance(model, dict):
        model = model.get("id") or model.get("display_name")
    return model if isinstance(model, str) else None


def priced_lifetime_usd(payload: dict) -> float | None:
    """API-equivalent USD of the payload's lifetime `context_window` token totals; None when the model is unpriced or no tokens were observed.

    The totals carry no cache split, thinking-token share or per-request prompt size, so the caller
    marks the figure partial.
    """
    window = payload.get("context_window")
    model = _model_id(payload)
    if not isinstance(window, dict) or model is None:
        return None
    usd = estimate_usd(model, {"input_tokens": window.get("total_input_tokens"),
                               "output_tokens": window.get("total_output_tokens")})
    return usd_or_none(usd)


def native_session_id(payload: dict) -> str | None:
    """The one canonical native UUID this payload names: `conversation_id`, else `session_id`; None otherwise."""
    from coordinator_core.tui_status.session_status import _is_native_uuid

    for key in ("conversation_id", "session_id"):
        value = payload.get(key)
        if isinstance(value, str) and value:
            return value if _is_native_uuid(value) else None
    return None


def _status_store() -> "SessionStatusStore":
    from coordinator_core.tui_status.session_status import SessionStatusStore

    return SessionStatusStore()


def workflow_token(payload: dict) -> str | None:
    """`wf idle` or `wf <run-id prefix> <outcome or stage>` for exactly this native session's current registration.

    None when the payload names no native UUID, the UUID is unregistered, or the read fails: a
    failed read never prints another session's run.
    """
    sid = native_session_id(payload)
    if sid is None:
        return None
    try:
        status = _status_store().read(sid)
    except Exception:  # noqa: BLE001
        return None
    if status is None:
        return None
    from coordinator_core.tui_status.fields import footer

    return footer(status.run)


def status_fields(payload: dict) -> dict:
    """The canonical status fields of one agy statusLine payload.

    Spend is the payload `cost`, else lifetime tokens priced from the engine price table (marked partial).
    """
    cost = usd_or_none(payload.get("cost"))
    spend = spend_text(cost) if cost is not None else spend_text(priced_lifetime_usd(payload), partial=True)
    return {"name": resolve_name("agy", [payload.get("session_id"), payload.get("conversation_id")]),
            "model": payload_model(payload), "effort": payload_effort(payload),
            "context_pct": context_pct(payload), "spend": spend, "workflow": workflow_token(payload)}


def line(payload: dict) -> str:
    """The status line for one agy statusLine payload, through the one canonical formatter."""
    return canonical_line(**status_fields(payload))
