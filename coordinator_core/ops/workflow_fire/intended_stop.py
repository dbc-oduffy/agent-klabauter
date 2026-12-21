"""Typed intended stops of a headless fire: a halt the run chose, told apart from a fault.

Keys on the digest's typed `halted_by` fields (`halted`/`kind`, `route`,
`belt_commissions_open`, `em_owed`), never on message text. A fire that stops this way records exit 0 and its own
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


def _em_owed_reason(owed: object) -> Optional[str]:
    """The handover reason for a well-formed `em_owed` field, else None."""
    if not isinstance(owed, dict) or not _text(owed.get("plan")) or not isinstance(owed.get("rows"), list):
        return None
    parts = []
    for row in owed["rows"]:
        if not isinstance(row, dict) or not _text(row.get("id")) or not _text(row.get("discharge")):
            return None
        detail = _text(row.get("detail"))
        parts.append((f"{row['id']} ({detail})" if detail else row["id"], row["discharge"].strip()))
    if not parts:
        return None
    waiting = owed.get("waiting")
    ids = [w for w in waiting if isinstance(w, str) and w] if isinstance(waiting, list) else []
    text = (f"an EM obligation is owed on {owed['plan'].strip()}: " + "; ".join(r for r, _ in parts)
            + "; discharge: " + "; ".join(d for _, d in parts))
    if ids:
        text += "; waiting behind it: " + ", ".join(ids)
    return text + "; then refire"


def _child_halted(child: object) -> Optional[dict]:
    """The `halted_by` of a fan child digest, read from the child or its wrapped `result`."""
    if not isinstance(child, dict):
        return None
    for holder in (child, child.get("result")):
        if isinstance(holder, dict) and holder.get("halted_by"):
            return holder["halted_by"] if isinstance(holder["halted_by"], dict) else {}
    return None


def _sibling_halted_without_em_owed(result: dict) -> bool:
    """True when a fan wrapper (`runs` or `launchers`) holds a child that halted without its own `em_owed`."""
    for key in ("runs", "launchers"):
        children = result.get(key)
        for child in children if isinstance(children, list) else ():
            halted = _child_halted(child)
            if halted is not None and _em_owed_reason(halted.get("em_owed")) is None:
                return True
    return False


def _delivery_pending(result: dict) -> Optional[tuple]:
    """The handed-over verdict for a result that only awaits peer delivery, else None.

    A fan wrapper (`runs` or `launchers`) qualifies only when every child is itself delivery-pending."""
    from coordinator_core.ops.workflow_fire import peer_delivery

    entries = peer_delivery.pending_deliveries(result)
    if not entries:
        return None
    for key in ("runs", "launchers"):
        children = result.get(key)
        for child in children if isinstance(children, list) else ():
            holders = [h for h in (child, child.get("result") if isinstance(child, dict) else None) if isinstance(h, dict)]
            if not any(peer_delivery.pending_deliveries(h) for h in holders) or _child_halted(child) is not None:
                return None
    named = "; ".join(f"{e['recipient'] or 'the peer'} (message {e['msg_id']})" for e in entries)
    checks = ", ".join(f"unimatrix-send.py --status {e['msg_id']}" for e in entries)
    return OUTCOME_HANDED_OVER, f"handed over, delivery pending: {named}; check with {checks}", "delivery_pending"


def classify(result: object) -> Optional[tuple]:
    """`(outcome, plain reason, halt kind)` when the workflow's return value stopped on purpose, else None."""
    if not isinstance(result, dict):
        return None
    halted = result.get("halted_by")
    if not halted:
        return _delivery_pending(result)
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
    if "em_owed" in halted:
        owed_reason = _em_owed_reason(halted["em_owed"])
        if owed_reason is None or _sibling_halted_without_em_owed(result):
            return None
        return OUTCOME_HANDED_OVER, owed_reason, kind or "em_owed"
    if kind in _WAITING_KINDS or halted.get("belt_commissions_open") is True:
        return OUTCOME_WAITING, reason or "waiting for an answer", kind or "belt_commissions_open"
    return None
