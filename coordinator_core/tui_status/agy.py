"""Agy statusLine renderer for session name, context used toward compaction, and estimated spend."""
from __future__ import annotations

from math import isfinite
from typing import TYPE_CHECKING, Any

from coordinator_core.tui_status.fields import resolve_name, terminal_columns
from coordinator_core.tui_status.model import REFERENCE, StatusModel, render
from coordinator_core.usage.price_table import estimate_usd

if TYPE_CHECKING:
    from coordinator_core.tui_status.session_status import SessionStatusStore

MIN_VISIBLE_USD = 0.005  # a cost below one rounded cent is unpriced, not "$0.00"


def _pct(raw: object) -> float | None:
    return None if isinstance(raw, bool) or not isinstance(raw, (int, float)) else float(raw)


def context_pct(payload: dict) -> tuple[float | None, str]:
    """`(percent, basis)`: percent used toward compaction when a threshold is observed, else percent of the window used.

    The percent is None when no usage was observed.
    """
    window = payload.get("context_window")
    window = window if isinstance(window, dict) else payload
    remaining = _pct(window.get("remaining_percentage"))
    if remaining is None:
        used = _pct(window.get("used_percentage"))
        if used is not None and isfinite(used):
            remaining = max(0.0, min(100.0, 100.0 - used))
    threshold = window.get("auto_compact_threshold_percent")
    if threshold is None:
        threshold = payload.get("auto_compact_threshold_percent")
    from coordinator_core.tui_status.grok import budget_used, tokens_budget_used, window_used

    used_budget = tokens_budget_used(window, threshold)
    if used_budget is None:
        used_budget = budget_used(remaining, threshold)
    if used_budget is not None:
        return used_budget, "compaction"
    return window_used(remaining), "window"


def _token_total_label(payload: dict) -> str | None:
    window = payload.get("context_window")
    if not isinstance(window, dict):
        return None
    inp = window.get("total_input_tokens")
    out = window.get("total_output_tokens")
    total = 0.0
    for v in (inp, out):
        if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
            total += float(v)
    if total <= 0:
        return None
    if total >= 1_000_000:
        return f"{total / 1_000_000:.1f}M tok"
    if total >= 1_000:
        return f"{total / 1_000:.1f}k tok"
    return f"{int(total)} tok"


def usd_or_none(raw: object) -> float | None:
    """A finite cost at or above MIN_VISIBLE_USD, else None; a dict contributes `total_usd`, else `total_cost_usd`."""
    if isinstance(raw, dict):
        raw = raw.get("total_usd") if "total_usd" in raw else raw.get("total_cost_usd")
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


def workflow_run(payload: dict) -> Any:
    """The run published to exactly this native session's current registration.

    None when the payload names no native UUID, the UUID is unregistered, no run is published, or the
    read fails: a failed read never yields another session's run.
    """
    sid = native_session_id(payload)
    if sid is None:
        return None
    try:
        status = _status_store().read(sid)
    except Exception:  # noqa: BLE001
        return None
    return status.run if status is not None else None


_UNSET: Any = object()


def to_model(payload: dict, *, name: Any = _UNSET, run: Any = _UNSET, extras: tuple[str, ...] = ()) -> StatusModel:
    """Build the `StatusModel` for one agy statusLine payload.

    `name` and `run` default to the router-published name and the session store's run for this
    payload; a caller may pass them to supply facts the native payload cannot carry.
    """
    if name is _UNSET:
        name = resolve_name("agy", [payload.get("session_id"), payload.get("conversation_id")])
    if run is _UNSET:
        run = workflow_run(payload)
    ctx, basis = context_pct(payload)
    cost = usd_or_none(payload.get("cost"))
    priced = priced_lifetime_usd(payload) if cost is None else None
    if cost is None and priced is None and (tok := _token_total_label(payload)) is not None:
        extras = (*extras, tok)
    raw_model = payload.get("model")
    effort = payload.get("effort") or (raw_model.get("effort") if isinstance(raw_model, dict) else None)
    return StatusModel(name=name, context_pct=ctx, context_basis=basis,
                       usd=cost if cost is not None else priced, partial=priced is not None, run=run,
                       model=_model_id(payload), effort=effort if isinstance(effort, str) and effort else None,
                       extras=extras)


def render_line(status: StatusModel, columns: int | None = None, reserve: int = 0) -> str:
    """The shared styled status line for conformance and single-line renders."""
    return render(status, family="agy", columns=columns, reserve=reserve, styled=True)


def _fit_segments(segments: tuple[str, ...], columns: int) -> str:
    from coordinator_core.tui_status.fields import _columns

    kept: list[str] = []
    for seg in segments:
        if not seg:
            continue
        cand = " · ".join((*kept, seg)) if kept else seg
        if not kept or _columns(cand) <= columns:
            kept.append(seg)
    return " · ".join(kept)[:columns] if kept and _columns(kept[0]) > columns else " · ".join(kept)


def line(payload: dict) -> str:
    """The status block for one agy statusLine payload, consolidating onto two lines when wide."""
    from coordinator_core.tui_status.fields import _columns, format_line
    from coordinator_core.tui_status.model import IDLE_TOKEN as _IDLE

    status = to_model(payload)
    columns = terminal_columns()
    full = render(status, family="agy", columns=None)
    if columns is None or _columns(full) <= columns:
        return render(status, family="agy", columns=columns)
    meta = tuple(part for part in (status.model, status.effort, *status.extras) if part)
    if status.name and meta and columns >= 40:
        top = _fit_segments((status.name, *meta), columns)
        bottom_middle = (_IDLE,) if status.run is None else ()
        bottom = format_line(
            None, status.context_pct, status.usd, status.partial, bottom_middle,
            basis=status.context_basis, run=status.run, columns=columns, run_slot=True,
        )
        return f"{top}\n{bottom}"
    return render(status, family="agy", columns=columns)


def reference_model() -> StatusModel:
    """`model.REFERENCE` carried through a native payload and back through `to_model`."""
    ctx = REFERENCE.context_pct
    payload = {"context_window": {"remaining_percentage": 100 - ctx, "auto_compact_threshold_percent": 100},
               "cost": REFERENCE.usd, "model": REFERENCE.model, "effort": REFERENCE.effort}
    return to_model(payload, name=REFERENCE.name, run=REFERENCE.run, extras=REFERENCE.extras)
