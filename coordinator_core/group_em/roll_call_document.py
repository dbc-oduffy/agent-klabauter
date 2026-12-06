"""Deterministic Markdown document and executive-rewrite brief for one roll-call record.

Pure string assembly over ``roll_call.load_record`` and ``roll_call.status``: no spawn, no clock.
Files sit beside the record in ``<gem-home>/roll-call/``: ``<id>.md`` (document),
``<id>.exec-brief.md`` (rewrite brief), ``<id>.exec.md`` (stored rewrite). Two renders of one
record are byte-identical.
"""

from __future__ import annotations

import datetime
import json
import os
import tempfile
from pathlib import Path
from typing import Any, Optional

from coordinator_core.group_em import roll_call

REWRITE_AGENT_TYPE = "coordinator:lean-reader"
_PHASE_TITLES = {"checkin": "Check-in", "scout": "Scout"}
_NO_NAME = "(unnamed)"


def _iso(ts: Any) -> str:
    if not isinstance(ts, (int, float)) or isinstance(ts, bool) or ts in (float("inf"), float("-inf")) or ts != ts:
        return "none"
    return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _text(value: Any) -> str:
    if isinstance(value, str):
        return value
    return json.dumps(value, sort_keys=True, ensure_ascii=False)


def _cell(value: Any) -> str:
    return _text(value).replace("|", "\\|").replace("\n", " ")


def _addressee_rows(record: dict) -> list:
    """``[(key, name, ids)]`` for every local and far addressee, sorted by key."""
    addressees = record.get("addressees", {}) or {}
    rows = []
    for row in addressees.get("local", []):
        key = row.get("session_id")
        rows.append((key, row.get("name"), {key, row.get("name")} - {None, ""}))
    for row in addressees.get("far", []):
        key = row.get("key")
        rows.append((key, row.get("name"), {key, row.get("name")} - {None, ""}))
    return sorted(rows, key=lambda r: str(r[0]))


def _sections(record: dict) -> list:
    """``[(key, name, {phase: entry})]`` ordered by key; reply keys no addressee claims follow, ordered."""
    replies = record.get("replies", {}) or {}
    claimed = set()
    out = []
    for key, name, ids in _addressee_rows(record):
        entries: dict = {}
        for rkey in sorted(ids & set(replies), key=str):
            claimed.add(rkey)
            for phase, entry in roll_call.phase_entries(replies[rkey]).items():
                entries.setdefault(phase, entry)
        out.append((key, name, entries))
    for rkey in sorted(set(replies) - claimed, key=str):
        out.append((rkey, None, roll_call.phase_entries(replies[rkey])))
    return out


def _who(row: dict) -> str:
    return str(row.get("name") or row.get("key") or _NO_NAME)


def _phase_table(phase: str, info: dict) -> list:
    lines = [
        f"### {_PHASE_TITLES[phase]} coverage",
        "",
        f"Deadline: {_iso(info.get('deadline'))}",
        "",
        "| Addressee | State |",
        "| --- | --- |",
    ]
    rows = [(_who(row), "missing") for row in info.get("missing", [])]
    rows += [(str(key), "late") for key in info.get("late", [])]
    if not rows:
        rows = [("-", "none missing or late")]
    lines += [f"| {_cell(who)} | {state} |" for who, state in sorted(rows)]
    lines.append("")
    return lines


def _goal_lines(goal: dict) -> list:
    head = f"- Goal {_text(goal.get('goal_id'))}"
    lines = [head]
    for field in ("target", "measured_now", "gap", "next_lever", "expected_gain", "owner", "eta", "blocked_on"):
        if goal.get(field) is not None:
            lines.append(f"  - {field}: {_text(goal[field])}")
    return lines


def _entry_lines(phase: str, entry: Optional[dict]) -> list:
    lines = [f"### {_PHASE_TITLES[phase]}", ""]
    if entry is None:
        return lines + ["No reply received.", ""]
    stamp = f"Received: {_iso(entry.get('received_at'))}"
    lines.append(stamp + (" (late)" if entry.get("late") else ""))
    lines.append("")
    goals = entry.get("goals") or []
    if goals:
        lines.append("Goals:")
        for goal in goals:
            lines += _goal_lines(goal)
        if entry.get("priority_goal_id"):
            lines.append(f"Priority goal: {_text(entry['priority_goal_id'])}")
        lines.append("")
    report = entry.get("report")
    if isinstance(report, dict):
        lines.append("Report:")
        for field in roll_call.REPORT_FIELDS:
            if field in report:
                lines.append(f"- {field}: {_text(report[field])}")
        lines.append("")
    for field in ("jobs", "queued", "eta"):
        if field in entry:
            lines.append(f"{field}: {_text(entry[field])}")
    if any(f in entry for f in ("jobs", "queued", "eta")):
        lines.append("")
    return lines


def render(record: dict, status: dict) -> str:
    """The roll-call document: header, per-phase Missing/Late tables, one section per addressee."""
    phases = status.get("phases", {})
    lines = [
        f"# Roll call {record.get('roll_call_id')}",
        "",
        f"Created: {_iso(record.get('created'))}",
    ]
    for phase in roll_call.PHASES:
        lines.append(f"{_PHASE_TITLES[phase]} deadline: {_iso((phases.get(phase) or {}).get('deadline'))}")
    lines.append("")
    for phase in roll_call.PHASES:
        lines += _phase_table(phase, phases.get(phase) or {})
    for key, name, entries in _sections(record):
        lines += [f"## {name or key or _NO_NAME}", "", f"Key: {key}", ""]
        for phase in roll_call.PHASES:
            lines += _entry_lines(phase, entries.get(phase))
    return "\n".join(lines).rstrip("\n") + "\n"


def _write_text_atomic(target: Path, text: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    handle, tmp = tempfile.mkstemp(dir=str(target.parent), suffix=".tmp")
    tmp_path = Path(tmp)
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        os.replace(tmp, target)
    except BaseException:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


def document_path(roll_call_id: str, home: Optional[Path] = None) -> Path:
    """``<gem-home>/roll-call/<id>.md``."""
    return roll_call.record_path(roll_call_id, home).with_suffix(".md")


def rewrite_brief_path(roll_call_id: str, home: Optional[Path] = None) -> Path:
    """``<gem-home>/roll-call/<id>.exec-brief.md``."""
    return roll_call.record_path(roll_call_id, home).with_suffix(".exec-brief.md")


def exec_path(roll_call_id: str, home: Optional[Path] = None) -> Path:
    """``<gem-home>/roll-call/<id>.exec.md``."""
    return roll_call.record_path(roll_call_id, home).with_suffix(".exec.md")


def _load(roll_call_id: str, home: Optional[Path]) -> tuple:
    record = roll_call.load_record(roll_call_id, home)
    if record is None:
        raise ValueError(f"unknown roll call: {roll_call_id}")
    return record, roll_call.status(roll_call_id, home)


def write_document(roll_call_id: str, home: Optional[Path] = None) -> Path:
    """Render the record and write ``<id>.md`` atomically; ValueError for an unknown or unsafe id."""
    record, status = _load(roll_call_id, home)
    target = document_path(roll_call_id, home)
    _write_text_atomic(target, render(record, status))
    return target


def write_rewrite_brief(roll_call_id: str, home: Optional[Path] = None) -> Path:
    """Write ``<id>.exec-brief.md``: the read-only executive-rewrite instruction for ``<id>.md``."""
    _load(roll_call_id, home)
    doc = document_path(roll_call_id, home)
    text = "\n".join(
        [
            f"# Executive rewrite brief for roll call {roll_call_id}",
            "",
            f"Agent type: {REWRITE_AGENT_TYPE} (read-only)",
            f"Source document: {doc}",
            "",
            "Rewrite the source document for an executive audience. Read it in full, then:",
            "",
            "- Lead with what changed and what needs a decision; keep every EM's Check-in and Scout evidence attributable by name.",
            "- Name each addressee missing or late per phase, exactly as the coverage tables list them.",
            "- Cross-reference EMs that share a goal or a blocker owner, and state the shared item once with all names.",
            "- Quote no figure or date the source document does not contain.",
            "",
            "Return the rewrite as text in your reply. Do not write, edit or create any file; the caller stores your text.",
            "",
        ]
    )
    target = rewrite_brief_path(roll_call_id, home)
    _write_text_atomic(target, text)
    return target


def store_exec_rewrite(roll_call_id: str, text: str, home: Optional[Path] = None) -> Path:
    """Write the rewrite ``text`` to ``<id>.exec.md``; ValueError for an unknown id or non-text."""
    if not isinstance(text, str):
        raise ValueError("exec rewrite text must be a string")
    _load(roll_call_id, home)
    target = exec_path(roll_call_id, home)
    _write_text_atomic(target, text if text.endswith("\n") else text + "\n")
    return target
