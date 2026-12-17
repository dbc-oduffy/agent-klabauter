"""Grok native status line for peer name, context used toward compaction, and estimated spend."""
from __future__ import annotations

import json
import os
import urllib.parse
from math import isfinite
from pathlib import Path
from typing import TYPE_CHECKING, Any

from coordinator_core.tui_status.agy import usd_or_none
from coordinator_core.tui_status.fields import SEPARATOR, clean_model_effort, resolve_name, terminal_columns
from coordinator_core.tui_status.model import BADGE_COLUMNS, GROUP_EM_GLYPH, REFERENCE, StatusModel, render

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
    (input + cache creation + cache read), else Grok's `context_tokens`, over
    `context_window_size * threshold / 100`.

    Independent of `used_percentage`, whose basis (cumulative totals, or a window other than
    the model's) varies by harness. None unless the window size, a threshold in `(0, 100]` and
    positive live tokens are all present.
    """
    threshold = _pct(threshold)
    if not isinstance(window, dict) or threshold is None or not 0 < threshold <= 100:
        return None
    size, usage = _pct(window.get("context_window_size")), window.get("current_usage")
    if size is None or not isfinite(size) or size <= 0:
        return None
    tokens = 0.0
    if isinstance(usage, dict):
        for key in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"):
            part = _pct(usage.get(key))
            if part is not None and isfinite(part) and part > 0:
                tokens += part
    else:
        part = _pct(window.get("context_tokens"))
        if part is not None and isfinite(part) and part > 0:
            tokens = part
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


def _holds_group_em(payload: dict) -> bool:
    """True only when the authoritative holder for this payload's cwd is this payload's session.

    A missing cwd, a missing session id, or a read error is false.
    """
    cwd = payload.get("cwd")
    session_id = payload.get("session_id")
    if not isinstance(cwd, str) or not cwd or not isinstance(session_id, str) or not session_id:
        return False
    try:
        from coordinator_core.group_em.nomination import read_authoritative
        record = read_authoritative(cwd)
    except Exception:  # noqa: BLE001 - a holder read must not blank the status line
        return False
    return isinstance(record, dict) and record.get("session_id") == session_id


def to_model(payload: dict, *, name: Any = _UNSET, run: Any = _UNSET, extras: tuple[str, ...] = ()) -> StatusModel:
    """Build the `StatusModel` for one Grok statusLine payload.

    `name` and `run` default to the router-published name and the session store's run for this
    payload; a caller may pass them to supply facts the native payload cannot carry.
    `group_em` is true only when `read_authoritative` for `cwd` names this `session_id`.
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
    model = model if isinstance(model, str) and model else None
    model, effort = clean_model_effort(model, effort)
    if model is None or effort is None:
        facts = _session_summary_facts(payload.get("session_id"), payload)
        model, effort = clean_model_effort(model or facts.get("current_model_id"),
                                           effort or facts.get("reasoning_effort"))
    return StatusModel(name=name, context_pct=pct, context_basis=basis, usd=usd, run=run,
                       model=model, effort=effort, extras=extras,
                       group_em=_holds_group_em(payload) or _holds_seat(payload.get("session_id")))


def _holds_seat(session_id: object) -> bool:
    """True when `session_id` is the live Group EM seat holder. Read-only; any fault is False."""
    if not isinstance(session_id, str) or not session_id:
        return False
    try:
        from coordinator_core.group_em import gem_home

        holder = gem_home.gem_holder()
    except Exception:  # noqa: BLE001 - a status line never fails on a seat read
        return False
    return isinstance(holder, dict) and holder.get("live") is True and holder.get("session_id") == session_id


SUMMARY_MAX_BYTES = 1 << 20


def _grok_home() -> Path:
    return Path(os.environ.get("GROK_HOME") or Path.home() / ".grok")


def _summary_path(session_id: str, payload: dict) -> Path | None:
    """`<grok home>/sessions/<quoted cwd>/<session_id>/summary.json`: by the payload or registry cwd without a scan, else the first group that holds the session."""
    sessions = _grok_home() / "sessions"
    cwd = payload.get("cwd")
    workspace = payload.get("workspace")
    if not isinstance(cwd, str) and isinstance(workspace, dict):
        cwd = workspace.get("current_dir") or workspace.get("project_dir")
    if not isinstance(cwd, str) or not cwd:
        try:
            from coordinator_core.session import host_session_registry

            row = host_session_registry.lookup(session_id)
            cwd = row.get("cwd") if isinstance(row, dict) else None
        except Exception:  # noqa: BLE001 - the registry is a hint, never a requirement
            cwd = None
    if isinstance(cwd, str) and cwd:
        direct = sessions / urllib.parse.quote(cwd, safe="") / session_id / "summary.json"
        if direct.is_file():
            return direct
    try:
        return next(sessions.glob(f"*/{session_id}/summary.json"), None)
    except OSError:
        return None


def _session_summary_facts(session_id: object, payload: dict | None = None) -> dict:
    """`current_model_id` and `reasoning_effort` that Grok's own `summary.json` records for this native session; `{}` for a non-UUID id or any failed read."""
    from coordinator_core.tui_status.session_status import _is_native_uuid

    if not isinstance(session_id, str) or not _is_native_uuid(session_id):
        return {}
    try:
        path = _summary_path(session_id, payload or {})
        if path is None:
            return {}
        with path.open("rb") as stream:
            row = json.loads(stream.read(SUMMARY_MAX_BYTES))
    except (OSError, ValueError):
        return {}
    if not isinstance(row, dict):
        return {}
    return {key: row[key] for key in ("current_model_id", "reasoning_effort")
            if isinstance(row.get(key), str) and row[key]}


def session_model(session_id: str) -> StatusModel:
    """The `StatusModel` for one Grok session from what is on disk: its name, published run and `summary.json` model and effort; context and spend stay unobserved."""
    facts = _session_summary_facts(session_id)
    model, effort = clean_model_effort(facts.get("current_model_id"), facts.get("reasoning_effort"))
    return StatusModel(name=resolve_name("grok", [session_id]), run=_workflow_run(session_id),
                       model=model, effort=effort, group_em=_holds_seat(session_id))


def line(payload: dict) -> str:
    """The status line for one Grok statusLine payload.

    The seat glyph leads the unstyled line when this session holds the Group EM seat.
    Absent context and cost stay the `unknown` slots.
    """
    status = to_model(payload)
    reserve = BADGE_COLUMNS if status.group_em else 0
    text = render(status, family="grok", columns=terminal_columns(), reserve=reserve)
    if not status.group_em:
        return text
    return f"{GROUP_EM_GLYPH}{SEPARATOR}{text}"


def render_line(status: StatusModel, columns: int | None = None, reserve: int = 0) -> str:
    """The shared styled status line for conformance and single-line renders."""
    return render(status, family="grok", columns=columns, reserve=reserve, styled=True)


def reference_model() -> StatusModel:
    """`model.REFERENCE` carried through a native payload and back through `to_model`."""
    payload = {"context_window": {"remaining_percentage": 100 - REFERENCE.context_pct,
                                  "auto_compact_threshold_percent": 100},
               "cost": {"total_cost_usd": REFERENCE.usd}, "model": REFERENCE.model, "effort": REFERENCE.effort}
    return to_model(payload, name=REFERENCE.name, run=REFERENCE.run, extras=REFERENCE.extras)
