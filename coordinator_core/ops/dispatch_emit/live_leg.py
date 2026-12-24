"""Pure classifier for a live-measure leg: an em_run/needs_slot row that restarts a serve/daemon and runs a backticked measure command."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, List, Mapping, Optional

from coordinator_core.ops.dispatch_emit.prompt_pointer import strip_glued_pointers

LIVE_MEASURE_REASON = "live-measure"

_RESTART = re.compile(
    r"\b(?:re-?start(?:s|ed|ing)?|re-?launch(?:es|ed|ing)?|bounce|re-?load)\b", re.IGNORECASE
)
_SERVE = re.compile(r"\b(?:serve|server|daemon|service)\b", re.IGNORECASE)
_MEASURE = re.compile(
    r"\b(?:measure(?:s|d|ment|ments)?|probe|benchmark|bench|latency|profile|live[- ]measure)\b",
    re.IGNORECASE,
)
_BACKTICKED = re.compile(r"`([^`\n]+)`")
_SEGMENT_SPLIT = re.compile(r"(?<=[.;!?])\s+|\n+")
_GIB_MB = 1024


@dataclass(frozen=True)
class LiveLeg:
    """A classified live-measure leg: the backticked restart command (empty when the restart is prose only), the measure command, the row's acceptance and its declared peak in MB (None when undeclared)."""

    row_id: str
    restart_command: str
    measure_command: str
    acceptance: str
    peak_mb: Optional[int]


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _declared_peak_mb(raw: Mapping[str, Any]) -> Optional[int]:
    leg = raw.get("leg")
    if not isinstance(leg, Mapping):
        return None
    gib = leg.get("expected_peak_gib")
    if isinstance(gib, bool) or not isinstance(gib, (int, float)) or gib <= 0:
        return None
    return int(round(gib * _GIB_MB))


def _segments(text: str) -> List[str]:
    return [s for s in _SEGMENT_SPLIT.split(text) if s and s.strip()]


def classify_live_leg(raw: Mapping[str, Any]) -> Optional[LiveLeg]:
    """Return a `LiveLeg` for an `em_run: true` or `needs_slot: true` row whose body or acceptance names a serve/daemon restart and a backticked measure command, else None."""
    if not isinstance(raw, Mapping):
        return None
    if raw.get("em_run") is not True and raw.get("needs_slot") is not True:
        return None
    acceptance = strip_glued_pointers(_text(raw.get("acceptance")))
    text = "\n".join(t for t in (_text(raw.get("body")), acceptance) if t)
    restart: Optional[str] = None
    measure: Optional[str] = None
    for segment in _segments(text):
        spans = [m.strip() for m in _BACKTICKED.findall(segment) if m.strip()]
        is_restart = bool(_RESTART.search(segment) and _SERVE.search(segment))
        if is_restart and restart is None:
            restart = spans[0] if spans else ""
            if spans:
                spans = spans[1:]
        if measure is None and spans and _MEASURE.search(segment):
            measure = spans[-1]
    if restart is None or measure is None:
        return None
    return LiveLeg(
        row_id=_text(raw.get("id")),
        restart_command=restart,
        measure_command=measure,
        acceptance=acceptance,
        peak_mb=_declared_peak_mb(raw),
    )
