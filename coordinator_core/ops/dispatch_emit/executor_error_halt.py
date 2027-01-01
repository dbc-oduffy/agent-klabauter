"""Executor-error halt facts: halt kinds, the agent spawn index, a provider-refusal scan, other-row paths, next_action.

An agent number in an AgentFailed reason (`agents/<n>/stderr.txt`) is a spawn index, never a row id. The row is the
`_runRow` id the caller already holds; this module derives only what the agent's own artifacts show.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

from coordinator_core.agent_pipe.contract import _event_error_text
from coordinator_core.ops.dispatch_emit import halt_refire
from coordinator_core.ops.dispatch_emit.ask_contract import refire_next_action_for

HALT_EXECUTOR_ERROR = "executor_error"
HALT_PROVIDER_REFUSAL = "provider_refusal"
KINDS = (HALT_EXECUTOR_ERROR, HALT_PROVIDER_REFUSAL)

_AGENT_INDEX_RE = re.compile(r"agents[/\\](\d+)[/\\]")
_STDERR_PATH_RE = re.compile(r"(\S*agents[/\\]\d+[/\\])stderr\.txt")
# Never bare `policy`: codex approval and sandbox-policy errors are mechanical, not a provider refusal.
_REFUSAL_RE = re.compile(r"cyber|safety|content[ _-]?filter|refus", re.IGNORECASE)
_REFUSAL_EVENT_TYPES = ("error", "turn.failed")
_LINE_CAP = 2000
_READ_CAP = 8 * 1024 * 1024


def agent_index_of(reason: object) -> Optional[int]:
    """The spawn-dir index `<n>` of the first `agents/<n>/` (either separator) in an AgentFailed text, else None."""
    if not isinstance(reason, str):
        return None
    m = _AGENT_INDEX_RE.search(reason)
    return int(m.group(1)) if m else None


_STOP_RULE_KIND = "stop_rule"
_FIRED_STOP_RE = re.compile(r"STOP-RULE-FIRED|^\s*stop rule fired on (?!\S+: returned nothing\s*$)")
_FAILED_ROW_RE = re.compile(r"\bon row ([A-Za-z0-9][\w.-]*):")
_NULL_REPLY_RE = re.compile(r"returned nothing|null reply|no reply", re.IGNORECASE)


def true_stop_kind(halted: str, reason: object) -> str:
    """`halted`, or the kind a `stop_rule` halt really has when its reason shows no fired stop rule.

    trap: the composed script files every text halt it has no kind for as `stop_rule`, so a dead executor read as the
    run's own stop and waited for an answer nobody could give. It also opens with `stop rule fired on <row>:` when the
    row returned nothing. A reasonless halt keeps `stop_rule`."""
    if halted != _STOP_RULE_KIND or not isinstance(reason, str) or not reason.strip() or _FIRED_STOP_RE.search(reason):
        return halted
    return "executor_null_reply" if _NULL_REPLY_RE.search(reason) else HALT_EXECUTOR_ERROR


def failed_row_of(reason: object) -> Optional[str]:
    """The row an executor-failure reason names (`... on row C1: ...`), else None."""
    m = _FAILED_ROW_RE.search(reason) if isinstance(reason, str) else None
    return m.group(1) if m else None


def agent_output_paths(reason: object, artifact_dir: str | Path | None = None) -> Optional[tuple[Path, Path]]:
    """`(stderr.txt, stdout.jsonl)` of the agent dir the reason names, else None.

    A relative path resolves against `artifact_dir` when given.
    """
    if not isinstance(reason, str):
        return None
    m = _STDERR_PATH_RE.search(reason)
    if not m:
        return None
    stderr = Path(m.group(1) + "stderr.txt")
    if not stderr.is_absolute() and artifact_dir is not None:
        stderr = Path(artifact_dir) / stderr
    return stderr, stderr.with_name("stdout.jsonl")


def provider_refusal_event(stdout_path: str | Path) -> Optional[dict[str, Any]]:
    """`{path, line_no, line}` of the first error/turn.failed JSONL event whose error text is a provider refusal.

    line_no is 1-based. An unreadable or absent file yields None (fail closed to a generic executor error).
    """
    try:
        with open(stdout_path, encoding="utf-8", errors="replace") as fh:
            for line_no, raw in enumerate(fh, start=1):
                text = raw.strip()
                if not text.startswith("{"):
                    continue
                try:
                    ev = json.loads(text)
                except ValueError:
                    continue
                if not isinstance(ev, dict) or (ev.get("type") or ev.get("event")) not in _REFUSAL_EVENT_TYPES:
                    continue
                err = _event_error_text(ev)
                if err and _REFUSAL_RE.search(err):
                    return {"path": str(stdout_path), "line_no": line_no, "line": text[:_LINE_CAP]}
    except OSError:
        return None
    return None


def _read_text(path: str | Path | None) -> str:
    if path is None:
        return ""
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read(_READ_CAP).replace("\\", "/")
    except OSError:
        return ""


def touched_row_paths(
    stderr_path: str | Path | None,
    stdout_path: str | Path | None,
    row_writes: Mapping[str, Sequence[str]],
    own_row: str,
) -> list[dict[str, str]]:
    """Sorted `[{row, path}]` for paths named in the agent's output that belong to another row's writes.

    A path that is also in `own_row`'s writes is the own row's, not another's. Never decides the row.
    """
    text = _read_text(stderr_path) + "\n" + _read_text(stdout_path)
    own = {str(p).replace("\\", "/") for p in row_writes.get(own_row, ())}
    found: set[tuple[str, str]] = set()
    for row, paths in row_writes.items():
        if row == own_row:
            continue
        for raw in paths:
            path = str(raw).replace("\\", "/")
            if not path or path in own:
                continue
            if re.search(r"(?<![\w.\-])" + re.escape(path) + r"(?![\w\-])", text):
                found.add((row, path))
    return [{"row": r, "path": p} for r, p in sorted(found)]


def provider_refusal_reason(row: str, event: Mapping[str, Any]) -> str:
    """The halt reason of a provider refusal: names the event line and PM review, and forbids retry/reword/re-route."""
    return (
        f"provider_refusal on row {row}: the model provider's safety filter refused the agent's turn "
        f"({event.get('path')} line {event.get('line_no')}). Needs PM review; the refused turn is not retried, "
        "reworded or re-routed."
    )


def next_action_for(kind: str, run_id: str, sizing_rel: str, reason: str, row: str | None = None) -> dict:
    """The halt record's `next_action`: a refire for executor_error, a PM-review exit for provider_refusal."""
    if kind == HALT_EXECUTOR_ERROR:
        return refire_next_action_for(HALT_EXECUTOR_ERROR, run_id=run_id, sizing_rel=sizing_rel, detail=reason)
    if kind == HALT_PROVIDER_REFUSAL:
        target = row or "<row>"
        call = f"workflow.revise {{run_id: {run_id}, park_rows: [{{row: {target}, reason: <PM review ruling>}}]}}"
        return halt_refire.exit_next_action(
            reason=f"{reason} PM review decides; a refire would re-dispatch the refused row.".strip(),
            route=halt_refire.ROUTE_REVISE,
            call=call,
        )
    raise ValueError(f"unknown executor halt kind: {kind!r}")
