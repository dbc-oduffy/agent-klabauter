"""coordinator_core.injector_budget -- the byte cap and record-row detector for injected context.

``INJECTOR_CAP_BYTES`` answers "is this context a pointer or a paste";
``pastes_records`` answers "does this context carry record rows"; ``measure``
and ``violation`` apply both to one hook envelope or one text.

Hot-path footprint: none. Imported by the injector census and its tests only.
"""

from __future__ import annotations

import re
from typing import Any, List, Optional

#: UTF-8 bytes of model-facing context per envelope, after the provenance marker. Shrink-only.
INJECTOR_CAP_BYTES = 300

_MARKER = "[coordinator]"
_TABLE_ROW = re.compile(r"^\s*\|.*\|\s*$")
_MORE_TAIL = re.compile(r"(?:\.\.\.|\u2026)\s*and\s+\d+\s+more\b", re.IGNORECASE)
_RECORD_ID = re.compile(
    r"(?<![\w/.\\-])"
    r"(?:DR-\d+(?:-[a-z0-9]+)*|R\d+:|\d{4}-\d{2}-\d{2}-[a-z0-9][a-z0-9-]*)"
    r"[\s:\-\u2013\u2014(]+(?=[\"'\u201c\u2018]?[A-Za-z]{2})"
)


def _strip_marker(text: str) -> str:
    stripped = text.strip()
    if stripped.startswith(_MARKER):
        stripped = stripped[len(_MARKER):]
    return stripped.strip()


def context_texts(envelope: Any) -> List[str]:
    """The model-facing strings of a hook envelope, marker stripped, empties dropped.

    A string is its own single text. ``systemMessage`` (top-level, or inside an
    ``injectSteps`` step) is counted: a host may deliver it to the model.
    """
    if isinstance(envelope, str):
        raw = [envelope]
    elif isinstance(envelope, dict):
        raw = []
        hso = envelope.get("hookSpecificOutput")
        if isinstance(hso, dict):
            raw += [hso.get("additionalContext"), hso.get("permissionDecisionReason")]
        raw.append(envelope.get("reason"))
        raw.append(envelope.get("additionalContext"))
        raw.append(envelope.get("systemMessage"))
        steps = envelope.get("injectSteps")
        for step in steps if isinstance(steps, list) else []:
            message = step.get("systemMessage") if isinstance(step, dict) else None
            raw.append(message.get("systemMessage") if isinstance(message, dict) else message)
    else:
        raw = []
    return [t for t in (_strip_marker(r) for r in raw if isinstance(r, str)) if t]


def measure(envelope: Any) -> int:
    """UTF-8 bytes of the envelope's model-facing context, provenance marker excluded."""
    return len("\n".join(context_texts(envelope)).encode("utf-8"))


def pastes_records(text: str) -> bool:
    """True when ``text`` holds record rows: 2+ pipe-separated or table lines, an ``... and N more``
    tail, or 2+ record ids (``DR-n``, ``Rn:``, dated slugs) each followed by summary text."""
    if not text:
        return False
    lines = text.splitlines()
    piped = sum(1 for ln in lines if " | " in ln or _TABLE_ROW.match(ln))
    if piped >= 2:
        return True
    if _MORE_TAIL.search(text):
        return True
    return len({m.group(0).strip() for m in _RECORD_ID.finditer(text)}) >= 2


def violation(envelope: Any, cap: int = INJECTOR_CAP_BYTES) -> Optional[str]:
    """``None`` when the envelope is a thin pointer, else ``over-cap`` or ``records``."""
    if pastes_records("\n".join(context_texts(envelope))):
        return "records"
    if measure(envelope) > cap:
        return "over-cap"
    return None
