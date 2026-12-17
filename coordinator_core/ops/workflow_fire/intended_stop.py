"""Typed intended stops of a headless fire: a halt the run chose, told apart from a fault.

Keys on the digest's typed `halted_by` fields (`halted`/`kind`, `route`,
`belt_commissions_open`), never on message text. A fire that stops this way records exit 0 and its own
outcome, so no reader that branches on `outcome == "failed"` or a nonzero exit refires or drops it.
"""
from __future__ import annotations

import json
from typing import Optional

OUTCOME_PARKED = "parked"
OUTCOME_HANDED_OVER = "handed_over"
OUTCOME_WAITING = "waiting_for_answer"
INTENDED_STOP_OUTCOMES = (OUTCOME_PARKED, OUTCOME_HANDED_OVER, OUTCOME_WAITING)

_WAITING_KINDS = ("needs_context", "touchpoint")


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) and value.strip() else ""


def classify(result: object) -> Optional[tuple]:
    """`(outcome, plain reason, halt kind)` when the workflow's return value stopped on purpose, else None."""
    if not isinstance(result, dict):
        return None
    halted = result.get("halted_by")
    if not isinstance(halted, dict):
        return None
    kind = _text(halted.get("halted")) or _text(halted.get("kind"))
    reason = _text(halted.get("reason"))
    if kind == "parked":
        return OUTCOME_PARKED, reason or "parked on purpose", kind
    if kind == "research" and halted.get("route") == "research" and halted.get("fire"):
        call = halted["fire"][0] if isinstance(halted["fire"], list) else halted["fire"]
        call = call if isinstance(call, str) else json.dumps(call, sort_keys=True)
        return OUTCOME_HANDED_OVER, f"the sizing handed over to its research run; next call: {call}", kind
    if kind in _WAITING_KINDS or halted.get("belt_commissions_open") is True:
        return OUTCOME_WAITING, reason or "waiting for an answer", kind or "belt_commissions_open"
    return None
