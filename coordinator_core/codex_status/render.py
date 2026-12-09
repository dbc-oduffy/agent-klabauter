"""Render Codex telemetry snapshots through the shared status model."""
from __future__ import annotations

from coordinator_core.tui_status.fields import UNKNOWN, resolve_name, run_label
from coordinator_core.tui_status.model import REFERENCE, StatusModel, render as render_model


MODEL_NOT_OBSERVED = "model not yet observed"


def registered_alias(sid: str, *thread_ids: str) -> str | None:
    """The session's Unimatrix name, resolved by its session id or any of the rollout thread ids; None unless unique."""
    return resolve_name("codex", [sid, *thread_ids])


def to_model(value: dict, *, label: bool = False) -> StatusModel:
    """The shared `StatusModel` for a Codex snapshot; context is unknown unless `value` carries
    `context_percent`, used toward compaction (100 is the auto-compact limit) or, with
    `context_percent_basis` window, of the whole window.

    With `label`, the run carries its `run_label` and no tail, so a cropped native title keeps the run's distinguishing suffix.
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

    `styled` and `columns` pass through to the shared renderer, so a styled line is the Claude design byte for byte.
    """
    status = to_model(value, label=label)
    if styled:
        return render_line(status, columns)
    return render_model(status, family="codex", columns=columns)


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
