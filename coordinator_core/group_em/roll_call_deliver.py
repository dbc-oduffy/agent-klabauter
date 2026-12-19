"""Roll-call delivery: one detached worker sends the ask to every local and far addressee.

``launch(record_path)`` starts ``sys.executable -m coordinator_core.group_em.roll_call_deliver
<record_path>`` (closed argv, ``shell=False``, no stdio, never awaited) so the op that opened the
roll call returns inside its budget. The worker sends each claude row and each far row with
``via: "unimatrix"`` through one in-process router ``op: send`` (the route unimatrix-send uses) and
records it ``handed-off``; a re-run confirms it on a reply in the record, or fails it
``not_picked_up`` after ``CLAUDE_PICKUP_WINDOW_S``. Other local rows go through ``deliver_local`` and
other far rows through ``send_pass.send_to_peer`` (it never raises). Each ``{ok, reason, state}`` is
merged into the record through ``roll_call.record_deliveries`` (under ``atomic_record.holder_lock``).
A key already ``ok`` or enqueued far-side (``unconfirmed``) is not sent again, so a re-run is safe;
a ``failed`` row is sent again.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Optional

from coordinator_core.group_em import roll_call

ADMISSION_KEY = "roll-call-deliver"
ADMISSION_PEAK_GIB = 0.25
SENDER_PREFIX = "roll-call-"
CONFIRM_WAIT_S = 10.0
CLAUDE_PICKUP_WINDOW_S = roll_call.CLAUDE_PICKUP_WINDOW_S
_ROUTED_OK = ("delivered", "handed-off", "queued")
_ROUTER_FILE = "unimatrix-peer-router.py"

Sender = Callable[[str, str, Optional[str]], dict]
RouterSend = Callable[[str, str, str], dict]
_router_module: Any = None


def _via_router(row: dict) -> bool:
    """True for a local row sent through the unimatrix-send router: claude, a row with a Unimatrix address, or a ``peer-`` face row."""
    return (
        (row.get("kind") or "claude") == "claude"
        or bool(row.get("unimatrix_address"))
        or _is_face_row(row)
    )


def _is_face_row(row: dict) -> bool:
    """True for a local row held only by its ``peer-`` router face (a Grok with no real session row)."""
    return str(row.get("session_id") or "").startswith(roll_call.ROUTER_FACE_PREFIX)


def _ask_for(row: dict, text: str) -> str:
    """The ask for one routed row. A face row replies under its own name: its session id is not the row's."""
    ask = roll_call.localize_ask(text, row.get("kind") or (None if row.get("via") else "claude"))
    if not row.get("via") and _is_face_row(row) and row.get("name"):
        ask += f"\n\nReply with session_key = {row['name']} (your roll call row's name), not your own session id."
    return ask


def _local_target(row: dict) -> str:
    """The name a local row is addressed by: its address minus an IP-label suffix (a local session registers by bare name), else its name."""
    address = row.get("unimatrix_address") or ""
    stripped = roll_call._IP_SUFFIX_RE.sub("", address)
    return stripped or row.get("name") or ""


def sender_for(roll_call_id: str) -> str:
    """The per-call return identity ``roll-call-<roll_call_id>``; no standing sender exists."""
    return SENDER_PREFIX + roll_call_id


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
) -> dict:
    """``{session_id: {ok, reason, state}}`` for every non-claude ``record["addressees"]["local"]`` row; never raises.

    A claude row, or any row with a Unimatrix address, is skipped here: ``deliver`` sends it through
    the unimatrix-send router. Any other kind is routed through the bridge by its bound name.
    ``confirmed`` only when the bridge wrote the message (``delivered``) or a handed-off leg ended
    without ``leg_error``; a ``queued`` row is ``queued``, a leg still running ``CONFIRM_WAIT_S``
    after the last send is ``handed-off`` (``leg_running``), a leg that ended in error is ``failed``. ``on_outcome(key, outcome)`` fires once an
    outcome is final. Writes nothing to the record.
    """
    outcomes: dict = {}
    pending: list = []

    def _final(key: str, outcome: dict) -> None:
        outcomes[key] = outcome
        if on_outcome is not None:
            try:
                on_outcome(key, outcome)
            except Exception:  # noqa: BLE001 -- recording trouble never stops delivery
                pass

    text = record.get("text", "")
    sender = sender_for(record.get("roll_call_id") or "")
    for row in record.get("addressees", {}).get("local", []):
        key = row.get("session_id")
        if not key or _via_router(row):
            continue
        try:
            from coordinator_core.agent_pipe import bridge, roster

            name = row.get("name") or ""
            if not (resolve or roster.resolve)(name):
                outcome = {"ok": False, "reason": "no_binding"}
            else:
                ask = roll_call.localize_ask(text, row.get("kind") or "claude")
                delivery = (route or bridge.route)(bridge.make_message(sender, name, ask))
                ok = delivery.status in _ROUTED_OK
                outcome = {"ok": ok, "reason": None if ok else f"{delivery.status}:{delivery.reason}"}
                if ok and delivery.status == "handed-off":
                    pending.append((key, delivery))
                    continue
        except Exception as exc:  # noqa: BLE001 -- one bad addressee never stops the rest
            outcome = {"ok": False, "reason": f"local_failed:{type(exc).__name__}:{exc}"}
        outcome["state"] = "failed" if not outcome["ok"] else ("queued" if delivery.status == "queued" else "confirmed")
        _final(key, outcome)
    deadline = time.monotonic() + CONFIRM_WAIT_S
    for key, delivery in pending:
        try:
            delivery.wait(max(0.0, deadline - time.monotonic()))
            done = _leg_finished(delivery)
        except Exception:  # noqa: BLE001
            done = False
        error = (getattr(delivery, "leg_error", None) or {}).get("error")
        if done and error:
            _final(key, {"ok": False, "reason": f"leg_failed:{error}"[:500], "state": "failed"})
        elif done:
            _final(key, {"ok": True, "reason": None, "state": "confirmed"})
        else:
            _final(key, {"ok": True, "reason": "leg_running", "state": "handed-off"})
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


def router_send(name: str, text: str, roll_call_id: str) -> dict:
    """One in-process ``op: send`` to the peer router as ``roll-call-<roll_call_id>``; the router's reply dict.

    The router accepts that sender only while the roll call is open on this box. Raises ``OSError``
    when the router endpoint is unreachable and ``FileNotFoundError`` when the
    router script is absent; ``deliver`` records either as that row's failure.
    """
    global _router_module
    if _router_module is None:
        import importlib.util

        root = Path(__file__).resolve().parents[2]
        script = next(
            (p for p in (root / "coordinator" / "bin" / _ROUTER_FILE, root / "bin" / _ROUTER_FILE) if p.is_file()),
            None,
        )
        if script is None:
            raise FileNotFoundError(_ROUTER_FILE)
        spec = importlib.util.spec_from_file_location("unimatrix_peer_router", script)
        if spec is None or spec.loader is None:
            raise FileNotFoundError(_ROUTER_FILE)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _router_module = module
    endpoint = _router_module.endpoint_path(_router_module.ROUTER_ENDPOINT_SEED, None)
    return _router_module.request_line(
        endpoint,
        {"op": "send", "to": name, "text": text, "as": sender_for(roll_call_id), "roll_call_id": roll_call_id},
    )


def _router_outcome(reply: Any) -> dict:
    """``handed-off`` (ok) when the router accepted the send; else ``failed`` with the router's error."""
    if not isinstance(reply, dict):
        return {"ok": False, "reason": "bad_reply", "state": "failed"}
    if not reply.get("ok"):
        return {"ok": False, "reason": str(reply.get("error") or "router_refused"), "state": "failed"}
    return {"ok": True, "reason": None, "state": "handed-off"}


def _confirm_handed_off(record: dict, done: set, now: float, record_fn: Callable) -> None:
    """Flip each ``handed-off`` row to ``confirmed`` on a reply in the record, or to ``not_picked_up`` once the window ends.

    The window runs from the row's send time (its delivery ``at``); a row flipped to ``failed`` is
    resent by the next worker run, not this one.
    """
    ids = dict(roll_call._addressee_ids(record.get("addressees", {})))
    replied = set(record.get("replies", {}))
    for key, row in record.get("deliveries", {}).items():
        if row.get("state") not in ("handed-off", "queued"):
            continue
        if ids.get(key, {key}) & replied:
            record_fn(key, {"ok": True, "reason": None, "state": "confirmed"})
        elif isinstance(row.get("at"), (int, float)) and now - row["at"] > CLAUDE_PICKUP_WINDOW_S:
            record_fn(key, {"ok": False, "reason": "not_picked_up", "state": "failed"})
        else:
            continue
        done.add(key)


def deliver(
    record_file: Path,
    send: Optional[Sender] = None,
    now: Optional[float] = None,
    router: Optional[RouterSend] = None,
    **local_seams: Any,
) -> dict:
    """Deliver the record's ask to every addressee not yet settled; return the outcomes by key.

    A claude local row and a far row with ``via: "unimatrix"`` go through ``router`` (``router_send``
    by default, one in-process router ``op: send`` each) and are recorded ``handed-off``; the worker
    never waits for the reply. A re-run confirms a ``handed-off`` row once the record holds a reply
    for it, or fails it ``not_picked_up`` after ``CLAUDE_PICKUP_WINDOW_S``. Other local rows go
    through ``deliver_local`` (``local_seams``: route, resolve); other far rows through ``send``
    (``send_pass.send_to_peer`` by default); a far row flagged ``unreachable`` records
    ``box_unreachable`` without a send. Each outcome is recorded as soon as it returns, so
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
    _confirm_handed_off(record, done, time.time() if now is None else now, _record)
    local_rows = [r for r in addressed.get("local", []) if r.get("session_id") and r["session_id"] not in done]
    if local_rows:
        deliver_local(
            {"roll_call_id": roll_call_id, "text": text, "addressees": {"local": local_rows}},
            on_outcome=_record,
            **local_seams,
        )
    far_rows = [r for r in addressed.get("far", []) if r.get("key") and r["key"] not in done]
    routed = [(r["session_id"], r) for r in local_rows if _via_router(r)]
    routed += [(r["key"], r) for r in far_rows if r.get("via") == roll_call.VIA_UNIMATRIX and not r.get("unreachable")]
    for key, row in routed:
        try:
            if row.get("via"):
                target = row.get("unimatrix_address") or row.get("name") or ""
            else:
                target = _local_target(row)
            ask = _ask_for(row, text)
            outcome = _router_outcome((router or router_send)(target, ask, roll_call_id))
        except Exception as exc:  # noqa: BLE001 -- one bad send never stops the rest
            outcome = {"ok": False, "reason": f"router_failed:{type(exc).__name__}:{exc}", "state": "failed"}
        _record(key, outcome)
    far_rows = [r for r in far_rows if r.get("via") != roll_call.VIA_UNIMATRIX]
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
            outcome = _far_outcome(send(key, roll_call.localize_ask(text, row.get("kind")), sender_for(roll_call_id)))
        except Exception as exc:  # noqa: BLE001 -- one bad send never stops the rest
            outcome = {"ok": False, "reason": f"send_failed:{type(exc).__name__}:{exc}", "state": "failed"}
        _record(key, outcome)
    return {"ok": True, "sent": len(outcomes), "outcomes": outcomes}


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
