"""Roll-call delivery: one detached worker sends the ask to every local and far addressee.

``launch(record_path)`` starts ``sys.executable -m coordinator_core.group_em.roll_call_deliver
<record_path>`` (closed argv, ``shell=False``, no stdio, never awaited) so the op that opened the
roll call returns inside its budget. The worker delivers each local row through ``deliver_local``
and calls ``send_pass.send_to_peer`` once per reachable far addressee (it never raises), merging each
``{ok, reason, state}`` into the record through ``roll_call.record_deliveries`` (under
``atomic_record.holder_lock``). A key already ``ok`` or enqueued far-side (``unconfirmed``) is not sent
again, so a re-run is safe; a ``failed`` row, including a claude row never drained, is sent again.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Optional

from coordinator_core.group_em import roll_call

ADMISSION_KEY = "roll-call-deliver"
ADMISSION_PEAK_GIB = 0.25
LOCAL_SENDER = "coordinator-roll-call"
CONFIRM_WAIT_S = 10.0
_POLL_S = 0.2
_ROUTED_OK = ("delivered", "handed-off", "queued")

Sender = Callable[[str, str, Optional[str]], dict]


def detach_kwargs(os_name: Optional[str] = None) -> dict:
    """Popen keyword arguments that detach the child, per platform."""
    if (os_name or os.name) == "nt":
        # Trap: DETACHED_PROCESS must not be ORed in; Win32 then ignores CREATE_NO_WINDOW.
        return {
            "creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        }
    return {"start_new_session": True}


def worker_argv(record_path: Path) -> list:
    """The closed argv the worker runs under."""
    return [sys.executable, "-m", "coordinator_core.group_em.roll_call_deliver", str(record_path)]


def launch(record_path: Path, popen: Any = None, admit: Any = None) -> dict:
    """Admit, then start the delivery worker detached; return at once, never raising.

    Returns ``{launched: True, pid}`` or ``{launched: False, reason}``. ``popen`` and ``admit``
    are test seams (``subprocess.Popen`` and ``admit_before_spawn`` by default).
    """
    try:
        from coordinator_core.bash_guards import _heavy_command_class as capacity

        host = capacity._load_box_memory_host()
        admission = (admit or capacity.admit_before_spawn)(
            ADMISSION_KEY, ADMISSION_PEAK_GIB, host=host, register_pid=os.getpid()
        )
        if not admission.admitted:
            return {"launched": False, "reason": f"spawn held: {admission.reason}"}
        package_root = str(Path(__file__).resolve().parents[2])
        env = dict(os.environ)
        env["PYTHONPATH"] = os.pathsep.join(filter(None, [package_root, env.get("PYTHONPATH")]))
        try:
            proc = (popen or subprocess.Popen)(  # noqa: S603 -- closed argv, shell=False
                worker_argv(Path(record_path)),
                cwd=package_root,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
                **detach_kwargs(),
            )
            capacity.register_spawn(ADMISSION_KEY, admission.peak_gib, proc.pid, host)
        finally:
            capacity.release_spawn(ADMISSION_KEY, os.getpid(), host)
        return {"launched": True, "pid": proc.pid}
    except Exception as exc:  # noqa: BLE001 -- a launch failure is a reply, never a raise
        return {"launched": False, "reason": f"launch_failed:{type(exc).__name__}:{exc}"}


def deliver_local(
    record: dict,
    append: Optional[Callable] = None,
    route: Optional[Callable] = None,
    resolve: Optional[Callable] = None,
    on_outcome: Optional[Callable[[str, dict], None]] = None,
    receipts: Optional[Callable[[str], dict]] = None,
) -> dict:
    """``{session_id: {ok, reason, state}}`` for every ``record["addressees"]["local"]`` row; never raises.

    A claude row is appended to its agent_pipe mailbox and is ``ok`` only once
    ``inbox_receipts.read(roll_call_id)`` holds a receipt for its message id before the shared
    ``CONFIRM_WAIT_S`` deadline (else ``failed``/``not_picked_up``, carrying the ``message_id``); any other kind is routed through
    the bridge by its bound name, and a handed-off leg that has not finished by the same deadline is
    ``failed``. One deadline, ``CONFIRM_WAIT_S`` after the last send, bounds the handed-off waits
    and the receipt poll together, so the confirm phase never exceeds ``CONFIRM_WAIT_S`` in total.
    ``on_outcome(key, outcome)`` fires once an outcome is final, never at append. Writes
    nothing to the record. ``receipts`` is a test seam for the receipt reader.
    """
    import time
    import uuid
    from datetime import datetime, timezone

    outcomes: dict = {}
    pending: list = []
    held: dict = {}

    def _final(key: str, outcome: dict) -> None:
        outcomes[key] = outcome
        if on_outcome is not None:
            try:
                on_outcome(key, outcome)
            except Exception:  # noqa: BLE001 -- recording trouble never stops delivery
                pass

    text = record.get("text", "")
    rc_id = record.get("roll_call_id") or "roll-call"
    for row in record.get("addressees", {}).get("local", []):
        key = row.get("session_id")
        if not key:
            continue
        try:
            if (row.get("kind") or "claude") == "claude":
                from coordinator_core.agent_pipe import mailbox
                from coordinator_core.agent_pipe.contract import PipeMessage

                msg = PipeMessage(
                    id=uuid.uuid4().hex,
                    sender_agent=LOCAL_SENDER,
                    sender_conversation=rc_id,
                    to_session=key,
                    content=text,
                    ts=datetime.now(timezone.utc).isoformat(),
                )
                (append or mailbox.append)(msg)
                held[key] = msg.id
                continue
            else:
                from coordinator_core.agent_pipe import bridge, roster

                name = row.get("name") or ""
                if not (resolve or roster.resolve)(name):
                    outcome = {"ok": False, "reason": "no_binding"}
                else:
                    delivery = (route or bridge.route)(bridge.make_message(LOCAL_SENDER, name, text))
                    ok = delivery.status in _ROUTED_OK
                    outcome = {"ok": ok, "reason": None if ok else f"{delivery.status}:{delivery.reason}"}
                    if ok and delivery.status == "handed-off":
                        pending.append((key, delivery))
                        continue
        except Exception as exc:  # noqa: BLE001 -- one bad addressee never stops the rest
            outcome = {"ok": False, "reason": f"local_failed:{type(exc).__name__}:{exc}"}
        outcome["state"] = "confirmed" if outcome["ok"] else "failed"
        _final(key, outcome)
    deadline = time.monotonic() + CONFIRM_WAIT_S
    for key, delivery in pending:
        try:
            delivery.wait(max(0.0, deadline - time.monotonic()))
            done = _leg_finished(delivery)
        except Exception:  # noqa: BLE001
            done = False
        if done:
            _final(key, {"ok": True, "reason": None, "state": "confirmed"})
        else:
            _final(key, {"ok": False, "reason": "handoff_not_completed", "state": "failed"})
    if held:
        if receipts is None:
            from coordinator_core.agent_pipe import inbox_receipts

            receipts = inbox_receipts.read
        while held:
            try:
                seen = receipts(rc_id)
            except Exception:  # noqa: BLE001 -- an unreadable store is no receipt yet
                seen = {}
            for key in [k for k, mid in held.items() if mid in seen]:
                del held[key]
                _final(key, {"ok": True, "reason": None, "state": "confirmed"})
            if not held or time.monotonic() >= deadline:
                break
            time.sleep(min(_POLL_S, max(0.0, deadline - time.monotonic())))
        for key in list(held):
            _final(key, {"ok": False, "reason": "not_picked_up", "state": "failed", "message_id": held[key]})
    return outcomes


def _leg_finished(delivery: Any) -> bool:
    """True when a handed-off leg's thread or process has ended (a handle-less delivery counts as ended)."""
    handle = getattr(delivery, "handle", None)
    if isinstance(handle, subprocess.Popen):
        return handle.poll() is not None
    is_alive = getattr(handle, "is_alive", None)
    return not (callable(is_alive) and is_alive())


def _far_outcome(reply: Any) -> dict:
    """Classify a ``send_pass.send_to_peer`` reply as box_transport.send_outcome does.

    Outer ``ok`` False or a malformed reply is ``failed``; ``sent`` not True is ``failed``
    (``far_declined``); ``sent`` True is ``unconfirmed`` (enqueued, arrival not witnessed).
    ``sent`` is read from the nested transport ``reply`` dict when present, else from the reply itself.
    """
    if not isinstance(reply, dict):
        return {"ok": False, "reason": "bad_reply", "state": "failed"}
    if not reply.get("ok"):
        return {"ok": False, "reason": reply.get("reason") or "transport_failed", "state": "failed"}
    inner = reply["reply"] if isinstance(reply.get("reply"), dict) else reply
    if inner.get("sent") is not True:
        return {"ok": False, "reason": inner.get("reason") or "far_declined", "state": "failed"}
    return {"ok": False, "reason": "enqueued_unconfirmed", "state": "unconfirmed"}


def deliver(record_file: Path, send: Optional[Sender] = None, now: Optional[float] = None, **local_seams: Any) -> dict:
    """Deliver the record's ask to every addressee not yet ``ok``; return the outcomes by key.

    Local rows go through ``deliver_local`` (``local_seams``: append, route, resolve); far rows
    through ``send`` (``send_pass.send_to_peer`` by default); a far row flagged ``unreachable``
    records ``box_unreachable`` without a send. Each outcome is recorded as soon as it returns, so
    ``status`` shows progress.
    """
    record_file = Path(record_file)
    roll_call_id = record_file.stem
    home = record_file.parent.parent
    record = roll_call.load_record(roll_call_id, home)
    if record is None:
        return {"ok": False, "reason": "unknown_roll_call"}
    text = record.get("text", "")
    done = _settled(record)
    outcomes: dict = {}

    def _record(key: str, outcome: dict) -> None:
        outcomes[key] = outcome
        roll_call.record_deliveries(roll_call_id, {key: outcome}, now=now, home=home)

    addressed = record.get("addressees", {})
    _confirm_late_receipts(roll_call_id, record, done, local_seams.get("receipts"), _record)
    local_rows = [r for r in addressed.get("local", []) if r.get("session_id") and r["session_id"] not in done]
    if local_rows:
        deliver_local(
            {"roll_call_id": roll_call_id, "text": text, "addressees": {"local": local_rows}},
            on_outcome=_record,
            **local_seams,
        )
    far_rows = [r for r in addressed.get("far", []) if r.get("key") and r["key"] not in done]
    for row in far_rows:
        if row.get("unreachable"):
            _record(row["key"], {"ok": False, "reason": "box_unreachable", "state": "failed"})
    if send is None:
        from coordinator_core.group_em import send_pass

        send = send_pass.send_to_peer
    for row in far_rows:
        key = row["key"]
        if row.get("unreachable"):
            continue
        try:
            outcome = _far_outcome(send(key, text, None))
        except Exception as exc:  # noqa: BLE001 -- one bad send never stops the rest
            outcome = {"ok": False, "reason": f"send_failed:{type(exc).__name__}:{exc}", "state": "failed"}
        _record(key, outcome)
    return {"ok": True, "sent": len(outcomes), "outcomes": outcomes}


def _confirm_late_receipts(rc_id: str, record: dict, done: set, receipts: Optional[Callable], record_fn: Callable) -> None:
    """Confirm a ``not_picked_up`` claude row whose earlier message was drained since; add it to ``done``.

    A re-run then never resends an ask the addressee already received. Only the latest ``message_id``
    is kept per key, so a receipt for an earlier, superseded message is not matched.
    """
    late = {
        k: v["message_id"]
        for k, v in record.get("deliveries", {}).items()
        if k not in done and v.get("reason") == "not_picked_up" and v.get("message_id")
    }
    if not late:
        return
    try:
        if receipts is None:
            from coordinator_core.agent_pipe import inbox_receipts

            receipts = inbox_receipts.read
        seen = receipts(rc_id)
    except Exception:  # noqa: BLE001 -- an unreadable store is no receipt
        return
    for key, mid in late.items():
        if mid in seen:
            record_fn(key, {"ok": True, "reason": None, "state": "confirmed"})
            done.add(key)


def _settled(record: dict) -> set:
    """Keys a re-run must not resend: ``ok`` ones and those enqueued far-side (``unconfirmed``)."""
    return {
        k for k, v in record.get("deliveries", {}).items() if v.get("ok") or v.get("state") == "unconfirmed"
    }


def record_worker_failure(record_file: Path, exc: BaseException, now: Optional[float] = None) -> dict:
    """Stamp every addressee key not yet ``ok`` with ``worker_failed:<type>:<msg>``; never raises."""
    try:
        record_file = Path(record_file)
        roll_call_id = record_file.stem
        home = record_file.parent.parent
        record = roll_call.load_record(roll_call_id, home)
        if record is None:
            return {"ok": False, "reason": "unknown_roll_call"}
        done = _settled(record)
        addressed = record.get("addressees", {})
        keys = [r.get("session_id") for r in addressed.get("local", [])]
        keys += [r.get("key") for r in addressed.get("far", [])]
        reason = f"worker_failed:{type(exc).__name__}:{exc}"[:500]
        failed = {k: {"ok": False, "reason": reason, "state": "failed"} for k in keys if k and k not in done}
        return roll_call.record_deliveries(roll_call_id, failed, now=now, home=home)
    except Exception as inner:  # noqa: BLE001 -- the failure recorder must not mask the original
        return {"ok": False, "reason": f"record_failed:{type(inner).__name__}:{inner}"}


def main(argv: Optional[list] = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print("usage: python -m coordinator_core.group_em.roll_call_deliver <record_path>", file=sys.stderr)
        return 2
    try:
        result = deliver(Path(args[0]))
    except Exception as exc:  # noqa: BLE001 -- stdio is DEVNULL; the record is the only trace
        record_worker_failure(Path(args[0]), exc)
        return 1
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
