"""Resolve a path-only blocker reason in a halt record to the report's own reason line.

The emitted run script names a blocker whose reply was only a report path as
``blocker report <path>``; the engine, which can read files, swaps that for the
report's status and first reason line. Bounded, repo-contained, never raises.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Iterable

_PATH_REASON_RE = re.compile(r"blocker report (\S+\.(?:md|json))")
_STATUS_RE = re.compile(r"^[\s>#*_`\"-]*(?:status\s*[:=]\s*)?[*_`]{0,2}(PARTIAL|BLOCKED)[*_`]{0,2}\b[:\s-]*(.*)$", re.IGNORECASE)
_NAMED_RE = re.compile(r"^[\s>#*_`-]*(?:reason|blocker|cause|remaining|remedy)[*_`]{0,2}\s*:[*_`]{0,2}\s*(.+)$", re.IGNORECASE)
_READ_CAP = 16384
_REASON_CAP = 400


def _line_reason(text: str) -> str:
    """``<STATUS>: <reason>`` from the first status or labelled reason line of ``text``, else ''."""
    status = ""
    for raw in text.splitlines()[:80]:
        line = raw.strip()
        m = _STATUS_RE.match(line)
        if m and not status:
            status = m.group(1).upper()
            if m.group(2).strip(" *_`"):
                return f"{status}: {m.group(2).strip(' *_`')}"[:_REASON_CAP]
            continue
        n = _NAMED_RE.match(line)
        if n and n.group(1).strip(" *_`"):
            return (f"{status}: " if status else "") + n.group(1).strip(" *_`")[:_REASON_CAP]
    return status


def resolve_report_reason(roots: Iterable[Path], rel: str) -> str:
    """The report at repo-relative ``rel`` reduced to one reason line; '' when unreadable, outside every root or reasonless."""
    try:
        if not rel or rel.startswith(("/", "\\")) or ".." in Path(rel).parts or Path(rel).drive:
            return ""
        for root in roots:
            base = Path(root).resolve()
            path = (base / rel).resolve()
            if base not in path.parents or not path.is_file():
                continue
            with path.open("rb") as fh:
                text = fh.read(_READ_CAP).decode("utf-8", "replace")
            return _line_reason(text)
    except Exception:  # noqa: BLE001 -- a reason lookup must never fail a halt
        return ""
    return ""


def resolve_halt_reasons(halted: dict, roots: Iterable[Path]) -> dict:
    """``halted`` with each ``blocker report <path>`` in its ``reason`` and ``next_action`` replaced by the
    report's ``<STATUS>: <reason>`` and ``(report <path>)``. An unresolvable path stays as written."""
    roots = list(roots)

    def swap(m: "re.Match[str]") -> str:
        why = resolve_report_reason(roots, m.group(1))
        return f"{why} (report {m.group(1)})" if why else m.group(0)

    out: Any = dict(halted)
    for key in ("reason", "next_action"):
        value = out.get(key)
        if isinstance(value, str) and "blocker report " in value:
            out[key] = _PATH_REASON_RE.sub(swap, value)
    return out
