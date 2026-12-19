"""Agy statusLine renderer for session name, context used toward compaction, and estimated spend."""
from __future__ import annotations

import json
import os
import re
from math import isfinite
from pathlib import Path
from typing import TYPE_CHECKING, Any

from coordinator_core.tui_status.fields import clean_model_effort, resolve_name, terminal_columns
from coordinator_core.tui_status.model import REFERENCE, StatusModel, render
from coordinator_core.usage.price_table import estimate_usd

if TYPE_CHECKING:
    from coordinator_core.tui_status.session_status import SessionStatusStore

MIN_VISIBLE_USD = 0.005  # a cost below one rounded cent is unpriced, not "$0.00"

# external-constraint: Agy's CASCADE_USE_EXPERIMENT_CHECKPOINTER sets max_token_limit = 512000 on 1M-window Gemini 3.8/4 profiles and 50% of context_window_size on smaller ones (33 auto-compactions observed at 512k tokens).
AGY_CHECKPOINTER_LIMIT_TOKENS = 512_000
AGY_1M_WINDOW_TOKENS = 1_048_576
AGY_WINDOW_MATCH_TOLERANCE = 65_536
AGY_SMALL_WINDOW_COMPACT_FRACTION = 0.5
AGY_AUTO_COMPACT_ENV = "AGY_AUTO_COMPACT_WINDOW"
TRANSCRIPT_TAIL_BYTES = 65_536

_GEMINI_1M_MODEL = re.compile(r"gemini[\s_-]*(?:3[\s._-]*8|4)\b", re.IGNORECASE)
_EFFORT_WORDS = ("minimal", "low", "medium", "high", "xhigh", "max")


def _pct(raw: object) -> float | None:
    return None if isinstance(raw, bool) or not isinstance(raw, (int, float)) else float(raw)


def _positive(raw: object) -> float | None:
    value = _pct(raw)
    return value if value is not None and isfinite(value) and value > 0 else None


def _brain_dir() -> Path:
    if os.environ.get("AGY_BRAIN_DIR"):
        return Path(os.environ["AGY_BRAIN_DIR"])
    if os.environ.get("ANTIGRAVITY_APP_DATA_DIR"):
        return Path(os.environ["ANTIGRAVITY_APP_DATA_DIR"]) / "brain"
    return Path.home() / ".gemini" / "antigravity-cli" / "brain"


def _transcript_usage(payload: dict) -> tuple[float | None, str | None]:
    """`(live prompt tokens, model slug)` from the newest PLANNER_RESPONSE or CHECKPOINT row in the last 64 KiB of this conversation's transcript.

    Prompt tokens are `input_tokens + cache_read_tokens` of that row, never a byte-size estimate. Any
    unreadable, absent or unparseable transcript yields `(None, None)`.
    """
    conv = native_session_id(payload)
    if conv is None:
        return None, None
    path = _brain_dir() / conv / ".system_generated" / "logs" / "transcript.jsonl"
    try:
        with path.open("rb") as stream:
            size = stream.seek(0, os.SEEK_END)
            stream.seek(max(0, size - TRANSCRIPT_TAIL_BYTES))
            tail = stream.read(TRANSCRIPT_TAIL_BYTES)
    except OSError:
        return None, None
    for raw in reversed(tail.splitlines()):
        try:
            row = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(row, dict) or row.get("type") not in ("PLANNER_RESPONSE", "CHECKPOINT"):
            continue
        parts = [row.get(key) for key in ("input_tokens", "cache_read_tokens")]
        counts = [float(p) for p in parts if isinstance(p, int) and not isinstance(p, bool) and p >= 0]
        if not counts:
            continue
        model = row.get("model")
        return sum(counts) or None, model if isinstance(model, str) and model else None
    return None, None


def _live_tokens(window: dict) -> float | None:
    usage = window.get("current_usage")
    if not isinstance(usage, dict):
        return None
    total = sum(p for key in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
                if (p := _positive(usage.get(key))) is not None)
    return total or None


def _number_text(text: str) -> float | None:
    try:
        return float(text.strip())
    except ValueError:
        return None


def _compaction_threshold_tokens(window_size: float) -> float:
    override = _positive(_number_text(os.environ.get(AGY_AUTO_COMPACT_ENV, "")))
    if override is not None:
        return override
    if abs(window_size - AGY_1M_WINDOW_TOKENS) <= AGY_WINDOW_MATCH_TOLERANCE:
        return float(AGY_CHECKPOINTER_LIMIT_TOKENS)
    return AGY_SMALL_WINDOW_COMPACT_FRACTION * window_size


def _observe_context(payload: dict) -> tuple[float | None, str, str | None]:
    """`(percent, basis, transcript model)`; see `context_pct`."""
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
        return used_budget, "compaction", None

    tokens, seen_model = _live_tokens(window), None
    if tokens is None:
        tokens, seen_model = _transcript_usage(payload)
    if tokens is not None:
        size = _positive(window.get("context_window_size"))
        if size is None and _GEMINI_1M_MODEL.search(f"{_model_id(payload) or ''} {seen_model or ''}"):
            size = float(AGY_1M_WINDOW_TOKENS)
        if size is not None:
            return tokens / _compaction_threshold_tokens(size) * 100.0, "compaction", seen_model
    if remaining is None:
        return None, "compaction", seen_model
    return window_used(remaining), "window", seen_model


def context_pct(payload: dict) -> tuple[float | None, str]:
    """`(percent, basis)`: percent used toward compaction, else percent of the window used.

    Order: an explicit `auto_compact_threshold_percent` from the payload; else live prompt tokens
    (`current_usage`, or the newest transcript PLANNER_RESPONSE/CHECKPOINT row) over Agy's checkpointer
    limit; else a bare percentage as `(percent, "window")`. The percent is None, with basis
    `"compaction"`, when nothing was observed.
    """
    pct, basis, _model = _observe_context(payload)
    return pct, basis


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


def _model_display(payload: dict) -> str | None:
    """The human-readable model name: `display_name` when the payload carries one, else the id."""
    model = payload.get("model")
    if isinstance(model, dict):
        model = model.get("display_name") or model.get("id")
    return model if isinstance(model, str) and model.strip() else None


def _humanize_slug(slug: str) -> tuple[str, str | None]:
    """`gemini-4-carbon-medium` -> `("Gemini 4 Carbon", "medium")`; a trailing effort word fills the effort slot."""
    words = [w for w in re.split(r"[-_\s]+", slug.strip()) if w]
    effort = words.pop().lower() if len(words) > 1 and words[-1].lower() in _EFFORT_WORDS else None
    joined: list[str] = []
    for word in words:
        if joined and word.isdigit() and joined[-1].replace(".", "").isdigit():
            joined[-1] += f".{word}"
        else:
            joined.append(word if word.isdigit() else word.capitalize())
    return " ".join(joined), effort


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
    adopted_sid: str | None = None
    if name is _UNSET:
        ids = [payload.get("session_id"), payload.get("conversation_id")]
        if any(isinstance(i, str) and i for i in ids):
            name = resolve_name("agy", ids)
        else:
            from coordinator_core.session import external_registry

            adopted = external_registry.adopt_idle_agy_session(payload)
            if adopted is not None:
                raw_sid = adopted.get("session_id")
                if isinstance(raw_sid, str) and raw_sid:
                    adopted_sid = raw_sid
                    name = resolve_name("agy", [raw_sid]) or adopted.get("name")
                else:
                    name = adopted.get("name")
            else:
                name = None
    if run is _UNSET:
        run_payload = {**payload, "conversation_id": adopted_sid} if adopted_sid else payload
        run = workflow_run(run_payload)
    ctx, basis, seen_model = _observe_context(payload)
    cost = usd_or_none(payload.get("cost"))
    priced = priced_lifetime_usd(payload) if cost is None else None
    if cost is None and priced is None and (tok := _token_total_label(payload)) is not None:
        extras = (*extras, tok)
    raw_model = payload.get("model")
    effort = payload.get("effort") or (raw_model.get("effort") if isinstance(raw_model, dict) else None)
    model = _model_display(payload)
    if model is None and seen_model is not None:
        model, slug_effort = _humanize_slug(seen_model)
        effort = effort or slug_effort
    model, effort = clean_model_effort(model, effort)
    return StatusModel(name=name, context_pct=ctx, context_basis=basis,
                       usd=cost if cost is not None else priced, partial=priced is not None, run=run,
                       model=model, effort=effort, extras=extras)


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
