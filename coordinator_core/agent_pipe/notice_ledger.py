"""agent_pipe.notice_ledger -- durable record of which notice outcomes were already sent to a bridge target.

`deliver` is the one door both notice producers (workflow.fire, ceremony.run) send through. The ledger file
`<pipe root>/notices/<sha256 of from, subject, target>.json` holds outcomes keyed by sha256(text), each
{state: attempting|delivered, message_id}. An unchanged delivered outcome is never routed again; a changed
outcome is a new key and is sent once. Legal reader states: no file, attempting, delivered.

Trap: a non-Codex crash between `bridge.route` and the delivered write leaves `attempting`, so the next call
resends with the same message_id.
Trap: an add Codex processes after an absent read-back can repeat once.
Trap: no lock; callers already serialise (held_lock, notify.lock).
"""
from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass, replace
from pathlib import Path

from coordinator_core.atomic_replace import atomic_write_bytes
from coordinator_core.agent_pipe import bridge, codex_app_server, roster
from coordinator_core.agent_pipe.contract import KIND_CODEX, _pipe_root

ATTEMPTING = "attempting"
DELIVERED = "delivered"
ALREADY_DELIVERED = "already-delivered"
_ACCEPTED = frozenset({"delivered", "handed-off", "queued"})
_CODEX_SEND_FAILED = "codex queue:"


def _sha(*parts: str) -> str:
    return hashlib.sha256("\0".join(parts).encode("utf-8")).hexdigest()


def _path(subject: str, from_identity: str, target: str) -> Path:
    return _pipe_root() / "notices" / (_sha(from_identity, subject, target) + ".json")


def _read(path: Path) -> dict:
    try:
        data = json.loads(path.read_bytes().decode("utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise ValueError(f"notice ledger {path.name} is not an object")
    return data


def _store(path: Path, outcomes: dict) -> None:
    if not outcomes:
        path.unlink(missing_ok=True)
        return
    atomic_write_bytes(path, json.dumps(outcomes, sort_keys=True, separators=(",", ":")).encode("utf-8"))


def _set(path: Path, outcomes: dict, fingerprint: str, state: str, message_id: str) -> None:
    outcomes[fingerprint] = {"state": state, "message_id": message_id}
    _store(path, outcomes)


def _codex_binding(target: str) -> dict | None:
    binding = roster.resolve(target)
    if binding and binding.get("kind") == KIND_CODEX and binding.get("argv"):
        return binding
    return None


@dataclass(frozen=True)
class _Notice:
    path: Path
    outcomes: dict
    fingerprint: str
    msg: bridge.BridgeMessage
    state: str | None

    def mark(self, state: str) -> None:
        _set(self.path, self.outcomes, self.fingerprint, state, self.msg.id)


def _notice(subject: str, from_identity: str, target: str, text: str) -> _Notice:
    fingerprint = _sha(text)
    message_id = uuid.uuid5(uuid.NAMESPACE_URL, "\0".join((from_identity, subject, target, fingerprint))).hex
    msg = replace(bridge.make_message(from_identity, target, text), id=message_id)
    path = _path(subject, from_identity, target)
    outcomes = _read(path)
    entry = outcomes.get(fingerprint)
    state = entry.get("state") if isinstance(entry, dict) else None
    return _Notice(path, outcomes, fingerprint, msg, state)


def deliver_workflow(subject: str, from_identity: str, target: str, text: str) -> bridge.Delivery:
    """A Claude start command can only be delivered to a mailbox, including after a crash."""
    return _send(_notice(subject, from_identity, target, text), workflow_only=True)


def deliver(subject: str, from_identity: str, target: str, text: str, *,
            already_notified: bool = False) -> bridge.Delivery:
    """Send an outcome once. Seed old notifications only when the ledger is empty.

    A Codex retry checks acceptance before resending. An inconclusive read leaves the attempt pending.
    """
    notice = _notice(subject, from_identity, target, text)
    if already_notified and not notice.outcomes:
        notice.mark(DELIVERED)
        return bridge.Delivery(ALREADY_DELIVERED, None, notice.msg)
    if notice.state == ATTEMPTING:
        binding = _codex_binding(target)
        if binding is not None:
            try:
                present = codex_app_server.submission_state(binding["argv"], binding["id"], notice.msg.id)
            except Exception as exc:  # noqa: BLE001 - unknown acceptance must neither resend nor mark delivered
                return bridge.Delivery("unroutable", f"codex acceptance unknown: {exc}", notice.msg)
            if present:
                notice.mark(DELIVERED)
                return bridge.Delivery("queued", "already accepted", notice.msg)
    return _send(notice, workflow_only=False)


def _send(notice: _Notice, *, workflow_only: bool) -> bridge.Delivery:
    if notice.state == DELIVERED:
        return bridge.Delivery(ALREADY_DELIVERED, None, notice.msg)
    created = notice.state != ATTEMPTING
    if created:
        notice.mark(ATTEMPTING)
    delivery = bridge.route(notice.msg, workflow_only=True) if workflow_only else bridge.route(notice.msg)
    reason = getattr(delivery, "reason", None) or ""
    if delivery.status in _ACCEPTED:
        notice.mark(DELIVERED)
    elif created and not (delivery.status == "unroutable" and reason.startswith(_CODEX_SEND_FAILED)):
        notice.outcomes.pop(notice.fingerprint, None)
        _store(notice.path, notice.outcomes)
    return delivery
