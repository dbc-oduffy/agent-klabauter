"""Grok native status line for peer name, context used toward compaction, and estimated spend."""
from __future__ import annotations

from math import isfinite
from typing import TYPE_CHECKING, Any

from coordinator_core.tui_status.agy import usd_or_none
from coordinator_core.tui_status.fields import resolve_name, terminal_columns
from coordinator_core.tui_status.model import REFERENCE, StatusModel, render

if TYPE_CHECKING:
    from coordinator_core.tui_status.session_status import SessionStatusStore


def _pct(raw: object) -> float | None:
    return None if isinstance(raw, bool) or not isinstance(raw, (int, float)) else float(raw)


def budget_used(remaining: object, threshold: object) -> float | None:
    """Percent of the pre-compaction budget already used: `(100 - remaining) / threshold * 100`.

    0 when the window is empty, 100 when used reaches the compact threshold, above 100 past it.
    None unless both percentages were observed and `0 < threshold <= 100`; a threshold above 100
    is unusable and the caller falls back to the window label.
    """
    remaining, threshold = _pct(remaining), _pct(threshold)
    if (remaining is None or threshold is None or not isfinite(remaining)
            or not 0 < threshold <= 100):
        return None
    used = max(0.0, 100.0 - remaining)
    return used / threshold * 100.0


def tokens_budget_used(window: object, threshold: object) -> float | None:
    """Percent of the pre-compaction budget used, from the live tokens in `current_usage`
    (input + cache creation + cache read) over `context_window_size * threshold / 100`.

    Independent of `used_percentage`, whose basis (cumulative totals, or a window other than
    the model's) varies by harness. None unless the window size, a threshold in `(0, 100]` and
    positive live tokens are all present.
    """
    threshold = _pct(threshold)
    if not isinstance(window, dict) or threshold is None or not 0 < threshold <= 100:
        return None
    size, usage = _pct(window.get("context_window_size")), window.get("current_usage")
    if size is None or not isfinite(size) or size <= 0 or not isinstance(usage, dict):
        return None
    tokens = 0.0
    for key in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"):
        part = _pct(usage.get(key))
        if part is not None and isfinite(part) and part > 0:
            tokens += part
    if tokens <= 0:
        return None
    return tokens / (size * threshold / 100.0) * 100.0


def window_used(remaining: object) -> float | None:
    """Percent of the whole context window used, 0 to 100; None unless `remaining` is a finite number."""
    remaining = _pct(remaining)
    if remaining is None or not isfinite(remaining):
        return None
    return max(0.0, min(100.0, 100.0 - remaining))


def _store() -> SessionStatusStore:
    from coordinator_core.tui_status.session_status import SessionStatusStore

    return SessionStatusStore()


def _workflow_run(session_id: object):
    """The run published to exactly this native session.

    None for a non-UUID id, no run (idle), a superseded registration, or any failed read.
    """
    from coordinator_core.tui_status.session_status import _is_native_uuid

    if not isinstance(session_id, str) or not _is_native_uuid(session_id):
        return None
    try:
        status = _store().read(session_id)
    except Exception:  # noqa: BLE001 - the workflow slot degrades to absent
        return None
    return status.run if status is not None else None


_UNSET: Any = object()


def to_model(payload: dict, *, name: Any = _UNSET, run: Any = _UNSET, extras: tuple[str, ...] = ()) -> StatusModel:
    """Build the `StatusModel` for one Grok statusLine payload.

    `name` and `run` default to the router-published name and the session store's run for this
    payload; a caller may pass them to supply facts the native payload cannot carry.
    """
    window = payload.get("context_window")
    window = window if isinstance(window, dict) else {}
    cost = payload.get("cost")
    # Grok nests the threshold under context_window; the top-level key is the older payload shape.
    threshold = window.get("auto_compact_threshold_percent")
    if threshold is None:
        threshold = payload.get("auto_compact_threshold_percent")
    if name is _UNSET:
        name = resolve_name("grok", [payload.get("session_id")])
    if run is _UNSET:
        run = _workflow_run(payload.get("session_id"))
    usd = usd_or_none(cost.get("total_cost_usd") if isinstance(cost, dict) else None)
    remaining = window.get("remaining_percentage")
    pct, basis = tokens_budget_used(window, threshold), "compaction"
    if pct is None:
        pct = budget_used(remaining, threshold)
    if pct is None:
        pct, basis = window_used(remaining), "window"
    model, effort = payload.get("model"), payload.get("effort")
    if isinstance(model, dict):
        effort = effort or model.get("effort")
        model = model.get("id") or model.get("display_name")
    return StatusModel(name=name, context_pct=pct, context_basis=basis, usd=usd, run=run,
                       model=model if isinstance(model, str) and model else None,
                       effort=effort if isinstance(effort, str) and effort else None, extras=extras)


def line(payload: dict) -> str:
    """The status line for one Grok statusLine payload."""
    return render(to_model(payload), family="grok", columns=terminal_columns())


def reference_model() -> StatusModel:
    """`model.REFERENCE` carried through a native payload and back through `to_model`."""
    payload = {"context_window": {"remaining_percentage": 100 - REFERENCE.context_pct,
                                  "auto_compact_threshold_percent": 100},
               "cost": {"total_cost_usd": REFERENCE.usd}, "model": REFERENCE.model, "effort": REFERENCE.effort}
    return to_model(payload, name=REFERENCE.name, run=REFERENCE.run, extras=REFERENCE.extras)
