"""A complete companion bar; native Codex footer remains built-in items only."""
from __future__ import annotations

from coordinator_core.tui_status.fields import UNKNOWN, format_line, resolve_name


NATIVE_FOOTER = ["thread-name"]
UNREGISTERED = "unregistered"
MODEL_NOT_OBSERVED = "model not yet observed"
NATIVE_MODEL_ITEM = "model"
NATIVE_EFFORT_ITEM = "reasoning"
NATIVE_COMBINED_ITEM = "model-with-reasoning"


def registered_alias(sid: str) -> str | None:
    return resolve_name("codex", [sid])


def workflow_token(run: object) -> str | None:
    """`wf <run-id prefix> <outcome or stage>` for the current session's run, None without one."""
    if not isinstance(run, dict) or not isinstance(run.get("run_id"), str) or not run["run_id"]:
        return None
    state = run.get("terminal_outcome") or run.get("stage") or UNKNOWN
    return f"wf {run['run_id'][:8]} {state}"


def render(value: dict) -> str:
    """Codex status line; context before compact is unknown unless `value` carries an observed `before_compact_percent`.

    Model and effort are left to the native footer when `native_footer_items` lists `model` / `reasoning`.
    """
    partial = bool(value.get("warnings") or value.get("unpriced_events") or
                   not all(value.get("coverage", {}).values()) or not value.get("backlog_complete", False))
    usd = value["usd"] if value.get("priced_events") else None
    native = value.get("native_footer_items") or ()
    middle = []
    if NATIVE_MODEL_ITEM not in native and NATIVE_COMBINED_ITEM not in native:
        middle.append(value.get("model") or MODEL_NOT_OBSERVED)
    if NATIVE_EFFORT_ITEM not in native and NATIVE_COMBINED_ITEM not in native:
        middle.append(value.get("effort") or UNKNOWN)
    workflow = workflow_token(value.get("workflow"))
    if workflow:
        middle.append(workflow)
    return format_line(value.get("alias") or UNREGISTERED, value.get("before_compact_percent"), usd, partial,
                       tuple(middle))
