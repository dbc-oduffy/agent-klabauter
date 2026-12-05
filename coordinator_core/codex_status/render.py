"""The Codex status line (thread title and companion bar), through the one canonical formatter."""
from __future__ import annotations

from coordinator_core.tui_status.fields import canonical_line, footer, resolve_name, spend_text


def registered_alias(sid: str) -> str | None:
    return resolve_name("codex", [sid])


def render(value: dict) -> str:
    """Codex status line; context is unknown unless `value` carries an observed `budget_used_percent`."""
    partial = bool(value.get("warnings") or value.get("unpriced_events") or
                   not all(value.get("coverage", {}).values()) or not value.get("backlog_complete", False))
    usd = value["usd"] if value.get("priced_events") else None
    return canonical_line(value.get("alias"), value.get("model"), value.get("effort"),
                          value.get("budget_used_percent"), spend_text(usd, partial),
                          footer(value.get("workflow")))
