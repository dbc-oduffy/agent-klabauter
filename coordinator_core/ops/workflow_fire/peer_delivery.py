"""Pending peer deliveries of a fire: find them in a run result, open a record, settle it from the router's journals.

A coordination run that hands a message to a peer whose mail is unread ends `handed_over` with `delivery_pending`;
the fire record then carries `peer_delivery: {state, messages: [{recipient, msg_id, state, evidence, settled_at}]}`.
`settle` reads each pending message's verdict and never resends anything.
"""
from __future__ import annotations

import copy
import importlib
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

_BIN_DIR = Path(__file__).resolve().parents[3] / "coordinator" / "bin"
PENDING, DELIVERED, LOST = "pending", "delivered", "lost"


def _message_status() -> object:
    """`_unimatrix.message_status`, imported off the vendored bin dir."""
    if "_unimatrix" not in sys.modules and str(_BIN_DIR) not in sys.path:
        sys.path.insert(0, str(_BIN_DIR))
    return importlib.import_module("_unimatrix.message_status")


def _verdict(key: str) -> tuple:
    return _message_status().delivery_verdict(key)


def _describe(result: dict) -> str:
    return _message_status().describe(result)


def _own_entries(holder: object) -> list:
    entries = holder.get("delivery_pending") if isinstance(holder, dict) else None
    out = []
    for entry in entries if isinstance(entries, list) else ():
        if not isinstance(entry, dict):
            continue
        msg_id = entry.get("msg_id")
        if isinstance(msg_id, str) and msg_id.strip():
            recipient = entry.get("recipient")
            out.append({"recipient": recipient if isinstance(recipient, str) else "", "msg_id": msg_id.strip()})
    return out


def pending_deliveries(result: object) -> list:
    """`[{recipient, msg_id}]` a run result still owes: its own `delivery_pending` and that of each `runs[]` and `launchers[]` child.

    A child is read from itself and from its `result`; an entry with no message id is dropped."""
    if not isinstance(result, dict):
        return []
    found = _own_entries(result)
    for key in ("runs", "launchers"):
        children = result.get(key)
        for child in children if isinstance(children, list) else ():
            if not isinstance(child, dict):
                continue
            for holder in (child, child.get("result")):
                if isinstance(holder, dict):
                    found.extend(pending_deliveries(holder))
    seen, unique = set(), []
    for entry in found:
        if entry["msg_id"] not in seen:
            seen.add(entry["msg_id"])
            unique.append(entry)
    return unique


def open_record(result: object) -> Optional[dict]:
    """The `peer_delivery` dict for a run result's pending deliveries, every message and the whole `pending`; None when it has none."""
    entries = pending_deliveries(result)
    if not entries:
        return None
    return {"state": PENDING, "messages": [
        {"recipient": e["recipient"], "msg_id": e["msg_id"], "state": PENDING, "evidence": None, "settled_at": None}
        for e in entries]}


def _whole_state(messages: list) -> str:
    states = [m.get("state") for m in messages]
    if LOST in states:
        return LOST
    return PENDING if PENDING in states else DELIVERED


def settle(record: dict, verdict: Optional[Callable] = None) -> dict:
    """`record` with each pending message's verdict stamped (`state`, `evidence`, `settled_at`); the same object when nothing changed.

    Whole state is `lost` if any message is, else `pending` if any is, else `delivered`. A lost message sets
    `outcome: failed`, `exit_code: 1` and a basis naming it, and drops `notified_at` so the idle tick sends
    the changed outcome (the notice ledger keys on the text, so nothing is sent twice); a delivered one leaves outcome and basis alone.
    A lookup that raises leaves its message pending."""
    pd = record.get("peer_delivery") if isinstance(record, dict) else None
    messages = pd.get("messages") if isinstance(pd, dict) else None
    if not isinstance(messages, list):
        return record
    verdict = verdict or _verdict
    updated = copy.deepcopy(record)
    changed, newly_lost = False, []
    for message in updated["peer_delivery"]["messages"]:
        if not isinstance(message, dict) or message.get("state") != PENDING or not message.get("msg_id"):
            continue
        try:
            kind, result = verdict(message["msg_id"])
        except Exception:
            continue
        if kind not in (DELIVERED, LOST):
            continue
        message.update(state=kind, evidence=(result or {}).get("evidence"),
                       settled_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
        changed = True
        if kind == LOST:
            try:
                why = _describe(result)
            except Exception:
                why = str((result or {}).get("evidence") or "no delivery evidence")
            newly_lost.append(f"peer message {message['msg_id']} to {message.get('recipient') or 'the peer'} was not delivered: {why}")
    whole = _whole_state(updated["peer_delivery"]["messages"])
    if whole != updated["peer_delivery"].get("state"):
        updated["peer_delivery"]["state"] = whole
        changed = True
    if newly_lost:
        updated.update(outcome="failed", exit_code=1, outcome_basis="; ".join(newly_lost))
        updated.pop("notified_at", None)
    return updated if changed else record


def owed(record: object) -> bool:
    """True for an exited fire record whose `peer_delivery.state` is still `pending`."""
    pd = record.get("peer_delivery") if isinstance(record, dict) else None
    return (isinstance(record, dict) and record.get("state") == "exited"
            and isinstance(pd, dict) and pd.get("state") == PENDING)


def refresh(path: Path) -> Optional[dict]:
    """Settle the fire record at `path` under its lock and persist only a change; the record read, or None when the lock is held elsewhere.

    The headless executor's record is saved with `headless._save_record`, any other with `fire._write_record`."""
    from coordinator_core.locked_write import LockTimeout, held_lock
    from coordinator_core.ops.workflow_fire import fire, headless

    path = Path(path)
    try:
        with held_lock(path.resolve(), timeout=0, holder_label="workflow.fire peer delivery"):
            current = fire._read_record(path)
            if not isinstance(current, dict) or not owed(current):
                return current if isinstance(current, dict) else None
            settled = settle(current)
            if settled is current:
                return current
            if settled.get("executor") == "headless":
                headless._save_record(path, settled)
                return settled
            return fire._write_record(path, settled)
    except LockTimeout:
        return None
