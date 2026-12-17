"""Render Codex telemetry snapshots through the shared status model."""
from __future__ import annotations

from coordinator_core.tui_status.fields import (
    CONTEXT_BASES, PARTIAL_MARK, SEPARATOR, UNKNOWN, _columns, footer, resolve_name, run_label,
)
from coordinator_core.tui_status.model import GROUP_EM_GLYPH, REFERENCE, StatusModel, render as render_model


MODEL_NOT_OBSERVED = "model not yet observed"


def registered_alias(sid: str, *thread_ids: str) -> str | None:
    """The session's Unimatrix name, resolved by its session id or any of the rollout thread ids; None unless unique."""
    return resolve_name("codex", [sid, *thread_ids])


def to_model(value: dict, *, label: bool = False) -> StatusModel:
    """The shared `StatusModel` for a Codex snapshot; context is unknown unless `value` carries
    `context_percent`, used toward compaction (100 is the auto-compact limit) or, with
    `context_percent_basis` window, of the whole window.

    With `label`, the run carries its short id and omits freshness and next-action text.
    """
    partial = bool(value.get("warnings") or value.get("unpriced_events") or
                   not all(value.get("coverage", {}).values()) or not value.get("backlog_complete", False))
    usd = value["usd"] if value.get("priced_events") else None
    run = value.get("workflow")
    if label and isinstance(run, dict) and run.get("run_id"):
        run = {**run, "run_id": run_label(str(run["run_id"])), "next_action": None, "freshness": None}
    return StatusModel(
        name=value.get("alias"), context_pct=value.get("context_percent"),
        context_basis=value.get("context_percent_basis") or "compaction",
        usd=usd, partial=partial, run=run, model=value.get("model") or MODEL_NOT_OBSERVED,
        effort=value.get("effort") or UNKNOWN,
        extras=tuple(value.get("extras") or ()))


def render(value: dict, *, label: bool = False, columns: int | None = None, styled: bool = False) -> str:
    """Codex status line from the shared `StatusModel`; see `to_model` for the field semantics.

    A bounded plain label keeps observed identity and telemetry together for the native title.
    Styled lines use the shared renderer.
    """
    if label and columns is not None and not styled:
        if value.get("group_em_holder") is True:
            columns -= _columns(f"{GROUP_EM_GLYPH} ")
        return render_native_title(value, columns)
    status = to_model(value, label=label)
    if styled:
        return render_line(status, columns)
    return render_model(status, family="codex", columns=columns)


def render_native_title(value: dict, columns: int) -> str:
    """Keep observed identity and telemetry together within the native title's width.

    invariant: the session name is the Unimatrix address, so it is never shortened. An observed model and effort
    follow it; when the line overflows, context goes first, then cost, then the workflow label, then effort, then model."""
    status = to_model(value, label=True)
    title = _native_title(status, columns)
    if (not status.name or not status.model or not status.effort
            or status.model == MODEL_NOT_OBSERVED or status.effort == UNKNOWN):
        return title
    identity = [status.name, status.model, status.effort]
    parts = title.split(SEPARATOR)
    if parts[:3] == identity and _columns(title) <= columns:
        return title
    run = footer(status.run, compact=True, label=True)
    if run not in parts:
        run = None
    context = None if status.context_pct is None else f"{status.context_pct:.0f}% {CONTEXT_BASES[status.context_basis]}"
    cost = None if status.usd is None else f"~${status.usd:.2f}" + ("+" if status.partial else "")
    shown = tuple(part for part in parts if part not in identity)
    if run is None:
        shown = tuple(part for part in shown if not part.startswith("wf "))
    for tail in (shown, (context, cost, run), (cost, run), (run,), (context, cost), (cost,), ()):
        line = SEPARATOR.join((*identity, *(part for part in tail if part)))
        if _columns(line) <= columns:
            return line
    while len(identity) > 1 and _columns(SEPARATOR.join(identity)) > columns:
        identity.pop()
    return SEPARATOR.join(identity)


def _native_title(status: StatusModel, columns: int) -> str:
    title = render_model(status, family="codex", columns=columns)
    if (not status.name or status.model in (None, MODEL_NOT_OBSERVED)
            or status.effort in (None, UNKNOWN)
            or status.context_pct is None or status.usd is None):
        return title
    identity = (status.name, status.model, status.effort)
    run = footer(status.run, compact=True, label=True)
    shows_run = run is not None and run in title.split(SEPARATOR)
    shows_identity = title.startswith(SEPARATOR.join(identity) + SEPARATOR)
    if shows_identity and (run is None or shows_run):
        return title

    context = f"{status.context_pct:.0f}% {CONTEXT_BASES[status.context_basis]}"
    estimate = f"~${status.usd:.2f}"
    cost = estimate + (PARTIAL_MARK if status.partial else "")
    compact = SEPARATOR.join((*identity, context, cost))
    narrow = SEPARATOR.join((*identity, context, f"{estimate}+")) if status.partial else compact
    if _columns(narrow) > columns:
        return title
    if run:
        for line in (compact, narrow):
            with_run = SEPARATOR.join((line, run))
            if _columns(with_run) <= columns:
                return with_run
    if shows_run or shows_identity:
        return title
    return compact if _columns(compact) <= columns else narrow


def render_line(status: StatusModel, columns: int | None = None, reserve: int = 0) -> str:
    """The production render step for `status`: the shared renderer, styled, as this family's line is emitted."""
    return render_model(status, family="codex", columns=columns, reserve=reserve, styled=True)


def reference_model() -> StatusModel:
    """The Codex adapter's reading of the cross-family reference snapshot."""
    return to_model({
        "alias": REFERENCE.name, "context_percent": REFERENCE.context_pct,
        "context_percent_basis": REFERENCE.context_basis, "usd": REFERENCE.usd, "priced_events": 1,
        "backlog_complete": True, "coverage": {"subagents": True},
        "workflow": dict(REFERENCE.run), "model": REFERENCE.model, "effort": REFERENCE.effort,
        "extras": REFERENCE.extras})
