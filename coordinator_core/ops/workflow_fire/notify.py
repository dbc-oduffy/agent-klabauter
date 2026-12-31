"""workflow_fire.notify -- one-shot completion message from a finished fire to its ``notify_to`` roster identity.

``notify_terminal`` routes through ``agent_pipe.bridge`` (claude mailbox, codex/agy/grok legs).
Codex notices wait for persistent queue acceptance, never a remote turn; agy/grok hand off detached.
Trap: a ``handed-off`` Delivery means the leg started, not that the peer received the text; a later
``leg-failed`` lands in bridge.log.jsonl. ``notify_status`` records the Delivery status verbatim.
``queued`` means Codex accepted the notice in its inbox, not that its TUI consumed it.
Legacy notices report driver exit, not workflow completion. Headless notices use
the persisted result/landing truth after its writer releases notification ownership, and end with the
run-end validation line (result.validation, else landing.close.validation, else ``not held``).
Trap: an outcome whose pre-validation text the ledger holds as delivered is not resent for the added line.
"""
from __future__ import annotations

from coordinator_core.timestamps import with_age as _with_age

from datetime import datetime, timezone
import json
import sys
import threading
from typing import Any, Callable
from pathlib import Path

from coordinator_core.agent_pipe import notice_ledger, unreached

FROM_IDENTITY = "workflow.fire"
from coordinator_core.ops.workflow_fire.intended_stop import INTENDED_STOP_OUTCOMES

_STOP_LABELS = {"parked": "Workflow parked", "handed_over": "Workflow handed over",
                "waiting_for_answer": "Workflow waiting for an answer"}
_NON_TERMINAL = ("pending", "running")
#: Set when the recipient stayed out of reach for `completion.GIVE_UP_AFTER_S`: the notice is not tried again.
GIVEN_UP_FIELD = "notify_given_up_at"


def ensure_firer_binding(identity: str | None) -> bool:
    """Make the firing EM's identity routable; True when a binding exists after the call.

    An identity with no live roster entry is its recorded session, registered once as a claude binding
    (mailbox delivery to that session). An existing binding is never replaced. Never raises.
    """
    if not identity:
        return False
    try:
        from coordinator_core.agent_pipe import roster
        from coordinator_core.agent_pipe.contract import KIND_CLAUDE

        if roster.resolve(identity) is not None:
            return True
        roster.bind(identity, KIND_CLAUDE, identity)
        return True
    except Exception:  # noqa: BLE001 - an unbindable identity stays owed and reports unroutable at send
        return False


def _validation_line(record: dict) -> str:
    """The run-end validation line from the record's own result or landing close; ``not held`` when absent or malformed."""
    from coordinator_core.ops.dispatch_emit import run_end_validation

    result, landing = record.get("result"), record.get("landing")
    close = landing.get("close") if isinstance(landing, dict) else None
    block = None
    for candidate in (result.get("validation") if isinstance(result, dict) else None,
                      close.get("validation") if isinstance(close, dict) else None):
        if isinstance(candidate, dict):
            block = candidate
            break
    try:
        return run_end_validation.render_line(block)
    except Exception:  # noqa: BLE001 - a malformed older record reads as not held and still delivers
        return run_end_validation.render_line(None)


_LANDING_BRIEF_CAP_BYTES = 240
_LANDING_SUMMARY_KEYS = ("committed", "sha", "run_id", "outcome", "status", "error", "refused", "halted")


def _landing_view(record: dict) -> Any:
    """The record's landing for the notice: the refusal brief when the landing or result carries a halt or refusal, else a bounded summary when oversized."""
    from coordinator_core.ops import refusal_brief

    landing = record.get("landing")
    for candidate in (landing, record.get("result")):
        if isinstance(candidate, dict):
            brief = refusal_brief.brief(candidate)
            if brief is not None:
                return brief
    if isinstance(landing, dict) and len(json.dumps(landing).encode("utf-8")) > _LANDING_BRIEF_CAP_BYTES:
        summary = {k: landing[k] for k in _LANDING_SUMMARY_KEYS if k in landing}
        if summary:
            return summary
    return landing


def _split_suffix(record: dict) -> str:
    """``"\\n<split wake line>"`` for a split-halted record, else ``""``; never raises."""
    try:
        from coordinator_core.ops.dispatch_emit import split_wake

        line = split_wake.split_wake_line(Path(record["repo_root"]), record)
    except Exception:  # noqa: BLE001 - the wake still delivers without the line
        return ""
    return f"\n{line}" if line else ""


def _text(record: dict, *, validation: bool = True) -> str:
    from coordinator_core.ops.workflow_fire.wait import LANDED_VERIFY_INDETERMINATE

    exit_code = record.get("exit_code")
    if record.get("executor") == "headless":
        if record.get("outcome_basis") == "headless preflight failed before execution":
            return f"Workflow failed before execution: fire_id={record['fire_id']} error={record.get('error')}"
        label = "Workflow incomplete"
        if record.get("state") == "exited" and exit_code is not None:
            if exit_code == 0 and record.get("outcome") == "clean":
                label = "Workflow completed"
            elif record.get("outcome") == LANDED_VERIFY_INDETERMINATE:
                label = "Workflow landed, verify indeterminate"
            elif record.get("outcome") == "failed":
                label = "Workflow failed"
            elif record.get("outcome") in INTENDED_STOP_OUTCOMES:
                label = f'{_STOP_LABELS[record["outcome"]]} ({record.get("outcome_basis")})'
        text = (f"{label}: fire_id={record['fire_id']} exit_code={exit_code} "
                f"outcome={record.get('outcome', 'unknown')} journal={record.get('journal_path')} "
                f"landing={json.dumps(_landing_view(record))}") + _split_suffix(record)
        return f"{text}\n{_validation_line(record)}" if validation else text
    if record.get("execution_started") is None and record.get("execution_note"):
        return (f"workflow.fire reservation expired (execution-unknown): fire_id={record.get('fire_id')}. "
                f"{record['execution_note']}")
    if record.get("failure_subtype") == "login_required":
        if record.get("run_id") in (record.get("unlanded_halt") or {}).get("runs", []):
            return f"Run {record['run_id']} needs a Claude login. Sign in and resume it manually."
        return f"The driver needs a Claude login. Check workflow.fire_status({record.get('fire_id')})."
    if record.get("failure_subtype") == "no_terminal_envelope" and record.get("run_id"):
        return (f"The driver of {record['run_id']} exited without a result. "
                f"Check workflow.fire_status({record.get('fire_id')}).")
    text = (
        f"workflow.fire driver finished (driver-done, not run-completed): "
        f"fire_id={record.get('fire_id')} state={record.get('state')} "
        f"exit_code={'unknown' if exit_code is None else exit_code} "
        f"log={record.get('log_path') or 'unknown'}. "
        f"Check workflow.fire_status({record.get('fire_id')}) for the run outcome."
    ) + _split_suffix(record)
    if not validation:
        return text
    from coordinator_core.ops.dispatch_emit.run_end_validation import EM_DUTY
    return f"{text}\nValidation: {EM_DUTY} No run result is held here; read it from workflow.fire_status."


def _sent_before_validation(record: dict, target: str) -> bool:
    """True when the ledger holds this outcome's pre-validation text as delivered, so adding the block never resends it."""
    from coordinator_core.agent_pipe import notice_ledger

    if not record.get("notified_at"):
        return False
    try:
        entry = notice_ledger._read(notice_ledger._path(record["fire_id"], FROM_IDENTITY, target)).get(
            notice_ledger._sha(_text(record, validation=False)))
    except Exception:  # noqa: BLE001 - an unreadable ledger falls through to deliver, which owns that error
        return False
    return isinstance(entry, dict) and entry.get("state") == notice_ledger.DELIVERED


def _owner_gone_witnessed(pid: int) -> str:
    """Verdict once the kernel positively reports pid gone: ``live`` on a live descendant, ``doubt`` when the process table is unreadable, else ``dead``."""
    from coordinator_core.warm import owner_liveness

    descendant = owner_liveness._live_descendant(pid)
    if descendant:
        return "live"
    return "doubt" if descendant is None else "dead"


def _headless_owner_verdict(record: dict) -> str:
    """``live`` | ``dead`` | ``doubt`` for a headless record's notification owner.

    ``dead`` only on a positive witness: released or no pid, a gone or zombie process, a readable birth that
    mismatches, or (win32) the kernel's invalid-pid / exit-code with no live descendant. An unreadable
    birth, psutil AccessDenied, or a win32 access-denied-unlisted read is ``doubt`` (a restricted caller
    produces all three); a fresh heartbeat on the record's log upgrades ``doubt`` to ``live``.
    An unrecorded birth reads dead unless ``pid_birth_denied``; a malformed one reads dead.
    """
    import time

    import psutil

    from coordinator_core.ask_spool import record as pid_record
    from coordinator_core.ops.workflow_fire import fire
    from coordinator_core.warm import owner_liveness

    if record.get("notify_owner_released") is True:
        return "dead"
    pid = record.get("notify_owner_pid", record.get("pid"))
    birth = record.get("notify_owner_birth", record.get("pid_birth"))
    if type(pid) is not int or pid <= 0:
        return "dead"
    win32 = sys.platform == "win32"
    kernel_gone = False
    if win32:
        state, reason = pid_record.win_pid_evidence(pid)
        kernel_gone = state is False and reason in ("invalid-pid", "exit-code")
    outcome = "doubt"
    try:
        owner = psutil.Process(pid)
        if not owner.is_running() or owner.status() == psutil.STATUS_ZOMBIE:
            return "dead"
        if birth is None:
            return "doubt" if record.get("pid_birth_denied") is True else "dead"
        if type(birth) not in (int, float):
            return "dead"
        if fire._pid_birth(pid) is not None:
            return "live" if fire._birth_matches(pid, birth) else "dead"
        if kernel_gone:
            outcome = _owner_gone_witnessed(pid)
    except psutil.NoSuchProcess:
        if not win32:
            return "dead"
        if kernel_gone:
            outcome = _owner_gone_witnessed(pid)
    except psutil.AccessDenied:
        pass
    if outcome == "doubt" and owner_liveness._fresh_heartbeat((record.get("log_path"),), time.time()) is not None:
        return "live"
    return outcome


def _headless_owner_live(record: dict) -> bool:
    """Defer to an active writer: True unless the owner is proven dead; an explicit release transfers notification ownership."""
    return _headless_owner_verdict(record) != "dead"


DEAD_OWNER_BASIS = "headless owner exited before terminal checkpoint"
_NO_EXIT_CODE_REASON = ("the owner died before the runtime child's exit was checkpointed "
                        "and no driver receipt names an exit code")


def _dead_owner_exit(record: dict) -> bool:
    """True for a headless record settled as an owner that died before its terminal checkpoint.

    A later re-annotation can overwrite ``outcome_basis``; the settle's ``owner_death_cause`` still names it."""
    return (record.get("executor") == "headless" and record.get("state") == "exited"
            and (record.get("outcome_basis") == DEAD_OWNER_BASIS
                 or (record.get("exit_code") is None and isinstance(record.get("owner_death_cause"), dict))))


_DEAD_OWNER_FIELDS = ("exit_code", "outcome", "outcome_basis", "stderr_tail", "owner_death_cause", "exit_code_unrecoverable",
                      "owner_death_settled_at")
_OWNER_UNKNOWN_FIELDS = ("owner_state", "owner_unknown_at", "owner_unknown_reason")
_PROGRESS_SLACK_S = 2.0
OWNER_UNKNOWN_REASON = ("the owner read dead but the fire's journal or log advanced after that read, and no positive death "
                        "witness holds; watching, no refire is offered until the two agree")


def _retract_dead_owner(record: dict) -> dict:
    """The record restored to running with the dead-owner settle's terminal fields dropped; halts and notices already sent stay."""
    restored = {k: v for k, v in record.items() if k not in _DEAD_OWNER_FIELDS + _OWNER_UNKNOWN_FIELDS}
    return {**restored, "state": "running", "owner_death_retracted_at": datetime.now(timezone.utc).isoformat()}


def _progress_after_settle(path: Path, record: dict) -> bool:
    """True when the journal or log was written after the stored dead-owner settle (the settle's stamp, else the record file's mtime)."""
    settled = record.get("owner_death_settled_at")
    if type(settled) not in (int, float):
        try:
            settled = path.stat().st_mtime
        except OSError:
            return False
    for key in ("journal_path", "log_path"):
        target = record.get(key)
        if not isinstance(target, str) or not target:
            continue
        try:
            if Path(target).stat().st_mtime > settled + _PROGRESS_SLACK_S:
                return True
        except OSError:
            continue
    return False


def _owner_unknown(record: dict) -> dict:
    """A stored dead-owner settle reopened as running with ``owner_state`` unknown; a running record dedupes a duplicate start and offers no refire."""
    reopened = _retract_dead_owner(record)
    reopened.pop("owner_death_retracted_at", None)
    return {**reopened, "owner_state": "unknown", "owner_unknown_at": datetime.now(timezone.utc).isoformat(),
            "owner_unknown_reason": OWNER_UNKNOWN_REASON}


def _dead_owner_exit_code(record: dict) -> int | None:
    """The runtime child's checkpointed exit code, else the driver receipt's; None when neither is held."""
    code = record.get("runtime_exit_code")
    if type(code) is int:
        return code
    receipt = record.get("driver_receipt_path")
    if not isinstance(receipt, str) or not receipt:
        return None
    try:
        data = json.loads(Path(receipt).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    code = data.get("exit_code") if isinstance(data, dict) else None
    return code if type(code) is int else None


def _dead_owner_stderr_tail(record: dict) -> str:
    """Bounded tail of the runtime child's stderr, else the worker log; never empty."""
    from coordinator_core.ops.workflow_fire import fire

    candidates = []
    stderr_path = record.get("runtime_stderr_path")
    receipt = record.get("driver_receipt_path")
    if isinstance(stderr_path, str) and stderr_path:
        candidates.append(stderr_path)
    elif isinstance(receipt, str) and receipt:
        candidates.append(str(Path(receipt).with_name("runtime.stderr")))
    if isinstance(record.get("log_path"), str) and record["log_path"]:
        candidates.append(record["log_path"])
    tail = "(no stderr or worker log recorded)"
    for candidate in candidates:
        tail = fire._startup_log_tail(candidate)
        if tail not in ("(log unreadable)", "(log empty)"):
            break
    return tail


def _journal_last_event_epoch(record: dict) -> float | None:
    """Epoch of the fire journal's last write (its mtime); None when no journal is recorded or readable."""
    journal = record.get("journal_path")
    if not isinstance(journal, str) or not journal:
        return None
    try:
        return Path(journal).stat().st_mtime
    except OSError:
        return None


def _warm_start_epoch() -> float | None:
    """Epoch of the current warm server's recorded start (its breadcrumb `started_at`); None when unknown."""
    import calendar
    import time

    try:
        from coordinator_core.warm import breadcrumb

        started = (breadcrumb.read_breadcrumb() or {}).get("started_at")
        return float(calendar.timegm(time.strptime(started, "%Y-%m-%dT%H:%M:%SZ"))) if isinstance(started, str) else None
    except Exception:  # noqa: BLE001 - the breadcrumb is a hint; no readable start means no restart claim
        return None


def _iso_utc(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _receipt_artifacts(record: dict) -> Path | None:
    receipt = record.get("driver_receipt_path")
    return Path(receipt).parent if isinstance(receipt, str) and receipt else None


def _read_json_dict(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _epoch(value: Any) -> float | None:
    return float(value) if type(value) in (int, float) else None


def owner_death_cause(record: dict) -> dict:
    """What a dead headless owner's halt names: `{text, pid, last_event_at?, warm_restart_at?, exit_reason?}`.

    `warm_restart_at` is set only when the restart is causally linked: the owner's `warm_route.json` still reads
    `route: in-flight` with an op started before the current warm server's start, or the receipt's exit_reason
    is a signal at or after that start. Otherwise the receipt's exit_reason, when recorded, is named instead."""
    pid = record.get("pid")
    parts = [f"owner pid {pid} gone"]
    cause: dict = {"pid": pid}
    last = _journal_last_event_epoch(record)
    if last is not None:
        cause["last_event_at"] = _iso_utc(last)
        parts.append(f"last journal event {_with_age(cause['last_event_at'])}")
    artifacts = _receipt_artifacts(record)
    route = _read_json_dict(artifacts / "warm_route.json") if artifacts else {}
    receipt = _read_json_dict(artifacts / "process.json") if artifacts else {}
    reason = receipt.get("exit_reason") if isinstance(receipt.get("exit_reason"), dict) else None
    started = _warm_start_epoch()
    op_started = _epoch(route.get("started_at"))
    reason_at = _epoch(reason.get("at")) if reason else None
    in_flight_on_retired = (route.get("route") == "in-flight" and op_started is not None
                            and started is not None and op_started < started)
    signalled_after_retire = (reason is not None and reason.get("kind") == "signal"
                              and reason_at is not None and started is not None and reason_at >= started)
    if in_flight_on_retired or signalled_after_retire:
        cause["warm_restart_at"] = _iso_utc(started)
        parts.append(f"warm server restarted at {_with_age(cause['warm_restart_at'])}")
    elif reason is not None:
        cause["exit_reason"] = reason
        parts.append(f"exit reason {reason.get('kind')}: {str(reason.get('detail', '')).strip()[:200]}")
    cause["text"] = ", ".join(parts)
    return cause


def _refresh_headless(record: dict) -> dict:
    """The settled view of a headless record whose owner is gone; never writes."""
    if _headless_owner_live(record) or record.get("state") not in _NON_TERMINAL:
        return record
    if record.get("state") == "pending":
        import time
        from coordinator_core.ops.workflow_fire import fire
        if time.time() - record.get("reserved_at", 0) <= fire._PENDING_RECLAIM_TIMEOUT_S:
            return record
    import time

    code = _dead_owner_exit_code(record)
    record = {k: v for k, v in record.items() if k not in _OWNER_UNKNOWN_FIELDS}
    return {**record, "state": "exited", "exit_code": code, "owner_death_settled_at": time.time(), "outcome": "failed", "outcome_basis": DEAD_OWNER_BASIS,
            "stderr_tail": _dead_owner_stderr_tail(record), "owner_death_cause": owner_death_cause(record),
            **({} if code is not None else {"exit_code_unrecoverable": _NO_EXIT_CODE_REASON})}


def notify_terminal(record: dict) -> dict:
    """Send one bridge message to ``record['notify_to']``; return a copy with ``notified_at``/``notify_status`` set.

    No-op (record returned unchanged) when ``notify_to`` is absent, the state is pending/running, a headless
    writer still owns the record, or the notice ledger holds this exact outcome as delivered.
    ``refused``/``unroutable`` deliveries and any exception set ``notify_error``
    and leave ``notified_at`` unset (cleared when a changed outcome fails). Never raises.
    """
    try:
        target = record.get("notify_to")
        if not target or record.get("state") in _NON_TERMINAL:
            return record
        if record.get("executor") == "headless" and _headless_owner_live(record):
            return record
        if _sent_before_validation(record, target):
            return record
        out: dict[str, Any] = dict(record)
        delivery = notice_ledger.deliver(record["fire_id"], FROM_IDENTITY, target, _text(record),
                                         already_notified=bool(record.get("notified_at")))
        if delivery.status == notice_ledger.ALREADY_DELIVERED:
            if record.get("notified_at"):
                return record
            out["notify_status"] = "delivered"
            out["notified_at"] = datetime.now(timezone.utc).isoformat()
            out.pop("notify_error", None)
            return out
        out["notify_status"] = delivery.status
        if delivery.status in ("refused", "unroutable"):
            unreached.record(target, delivery.status, delivery.reason)
            out["notify_error"] = f"{delivery.status}: {delivery.reason}"
            out.pop("notified_at", None)
        else:
            unreached.record(target, delivery.status, None)
            out["notified_at"] = datetime.now(timezone.utc).isoformat()
            out.pop("notify_error", None)
        return out
    except Exception as exc:  # noqa: BLE001 - a notify failure must never break fire_status
        failed = dict(record)
        failed["notify_error"] = f"{type(exc).__name__}: {exc}"
        return failed


def _halt_commit_owed(record: dict, now: float | None = None) -> bool:
    import time

    stamped = record.get("unlanded_halt")
    if not (isinstance(stamped, dict) and stamped.get("runs") and record.get("state") == "exited"
            and not (record.get("halt_commit") or {}).get("committed")):
        return False
    try:
        not_before = float(record.get("halt_commit_not_before") or 0.0)
    except (TypeError, ValueError):
        not_before = 0.0
    return (time.time() if now is None else now) >= not_before


def _halt_owed(record: dict) -> bool:
    """True when a fire that ended without landing (a headless one only as a dead owner) still owes its run a halt marker or a halt commit."""
    if record.get("state") != "exited" or (record.get("executor") == "headless" and not _dead_owner_exit(record)):
        return False
    if "unlanded_halt" not in record:
        return bool(record.get("halt_on_exit") and record.get("run_id") and record.get("repo_root")
                    and _owes_halt_outcome(record))
    return _halt_commit_owed(record)


def _owes_halt_outcome(record: dict) -> bool:
    """True for an unlanded outcome, or a research run's `halted`."""
    from coordinator_core.ops.dispatch_emit import failed_fire_halt, returned_halt

    outcome = record.get("outcome")
    return outcome in failed_fire_halt.UNLANDED_OUTCOMES or bool(
        outcome == "halted" and returned_halt.research_run_id(record.get("run_id"), record.get("script_path")))


def _commit_stamper(path: Path) -> Callable[[dict], None]:
    from coordinator_core.locked_write import held_lock
    from coordinator_core.ops.workflow_fire import fire

    def stamp(summary: dict) -> None:
        with held_lock(path.resolve(), timeout=10, holder_label="workflow.fire halt commit"):
            current = fire._read_record(path)
            if current is not None:
                import logging
                import time

                from coordinator_core.ops.dispatch_emit import failed_fire_halt

                attempts = int(current.get("halt_commit_attempts") or 0) + 1
                now = time.time()
                extra: dict = {}
                if isinstance(summary, dict) and summary.get("committed"):
                    extra["halt_commit_not_before"] = 0.0
                else:
                    wait = failed_fire_halt.commit_backoff_secs(attempts)
                    extra["halt_commit_not_before"] = now + wait
                    last = float(current.get("halt_commit_notice_at") or 0.0)
                    if wait > 0 and now - last >= failed_fire_halt.COMMIT_NOTICE_PERIOD_SECS:
                        extra["halt_commit_notice_at"] = now
                        logging.getLogger(__name__).warning(
                            "halt commit held for fire %s after %d attempts; next try in %.0fs", path.stem, attempts, wait)
                fire._write_record(path, {**current, "halt_commit": summary, "halt_commit_attempts": attempts, **extra})

    return stamp


def _retire_minted_stage(record: dict) -> None:
    """Stamp the run stage `halted` after a dead headless owner's marker-only halt; never raises."""
    try:
        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir, stamp_run_stage_at

        stamp_run_stage_at(record_dir(Path(record["repo_root"]), record["run_id"]), "halted")
    except Exception:  # noqa: BLE001 - a stage stamp failure never blocks the halt stamp
        pass


def _bound_staged_not_landed(record: dict) -> bool:
    """True when a headless fire's run is staged, bound to this fire, and the fire exited not_landed (never raises)."""
    if record.get("outcome") != "not_landed" or not record.get("run_id") or not record.get("repo_root"):
        return False
    try:
        from coordinator_core.ops.dispatch_emit import failed_fire_halt

        return failed_fire_halt.staged_not_landed_refusal(Path(record["repo_root"]), record["run_id"], record) is None
    except Exception:  # noqa: BLE001 - an unreadable run state keeps the headless early return
        return False


def _halt_unlanded(path: Path, current: dict, refreshed: dict) -> dict:
    """Write the halt marker once for the transition to an unlanded exit, then start (or retry) its commit off-thread."""
    from coordinator_core.ops.dispatch_emit import failed_fire_halt
    from coordinator_core.ops.workflow_fire import fire

    dead_owner = _dead_owner_exit(refreshed)
    if refreshed.get("state") != "exited" or (refreshed.get("refired_as") and "unlanded_halt" not in refreshed):
        return refreshed
    if refreshed.get("executor") == "headless" and not dead_owner and not _bound_staged_not_landed(refreshed):
        return refreshed
    if "unlanded_halt" not in refreshed:
        transitioned = current.get("state") != "exited"
        if not ((transitioned or dead_owner or refreshed.get("halt_on_exit")) and refreshed.get("run_id") and refreshed.get("repo_root")
                and _owes_halt_outcome(refreshed)):
            return refreshed
        stamped = failed_fire_halt.halt_unlanded_fire(refreshed)
        if dead_owner and stamped.get("runs"):
            _retire_minted_stage(refreshed)
        refreshed = fire._write_record(path, {**refreshed, "unlanded_halt": stamped})
    if _halt_commit_owed(refreshed):
        failed_fire_halt.start_commit(refreshed["fire_id"], Path(refreshed["repo_root"]),
                                      refreshed["unlanded_halt"]["runs"], _commit_stamper(path))
    return refreshed


def _halt_notice(path: Path, refreshed: dict) -> dict:
    """Append the halt notice for the submitter when the fire's own notice was refused, unroutable or has no live recipient."""
    from coordinator_core.ask_spool import notice
    from coordinator_core.ops.dispatch_emit import failed_fire_halt
    from coordinator_core.ops.workflow_fire import completion, fire

    stamped = refreshed.get("unlanded_halt")
    runs = stamped.get("runs") if isinstance(stamped, dict) else None
    if not runs or refreshed.get("halt_notice_at"):
        return refreshed
    target = refreshed.get("notify_to")
    if target and refreshed.get("notify_status") not in ("refused", "unroutable") and not completion.recipient_ended(target):
        return refreshed
    root = Path(refreshed["repo_root"])
    sent = False
    for run_id in runs:
        session = failed_fire_halt.submitter_of(root, run_id) or target
        if session:
            sent |= notice.append_halt_notice(str(root), session, run_id,
                                              stamped.get("halted") or failed_fire_halt.HALT_RUN_FAILED,
                                              stamped.get("reason") or "")
    if not sent:
        return refreshed
    return fire._write_record(path, {**refreshed, "halt_notice_at": datetime.now(timezone.utc).isoformat()})


_REFIRING = threading.local()


def _refire_cap(record: dict) -> int:
    """The refire's turn cap: manifest rows scaled when the run manifest reads, else double the failed cap."""
    from coordinator_core.ops.dispatch_emit.ask_contract import StageManifest, record_dir
    from coordinator_core.ops.workflow_fire import fire

    prior = int(record.get("max_turns") or fire.DEFAULT_MAX_TURNS)
    try:
        manifest_path = record_dir(Path(record["repo_root"]), record["run_id"]) / "manifest.json"
        rows = len(StageManifest.from_json(json.loads(manifest_path.read_text(encoding="utf-8"))).rows)
    except Exception:  # noqa: BLE001 - an absent or unreadable manifest falls back to doubling
        return prior * 2
    return max(prior + 1, fire.DEFAULT_MAX_TURNS + rows * fire._TURNS_PER_PHASE)


def _refire_owed(record: dict) -> bool:
    """True for a non-headless fire that hit error_max_turns before any phase ran and was never refired."""
    if (record.get("executor") == "headless" or record.get("state") != "exited" or record.get("outcome") != "failed"
            or record.get("failure_subtype") != "error_max_turns" or not record.get("run_id")
            or not record.get("repo_root") or not record.get("script_path")
            or record.get("refired_as") or record.get("refire_of") or record.get("refire_error")
            or getattr(_REFIRING, "active", False)):
        return False
    try:
        from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage

        stage = read_run_stage(Path(record["repo_root"]), record["run_id"])
    except Exception:  # noqa: BLE001 - an unreadable run state is not proof that no phase ran
        return False
    return stage is None or (stage.get("stage") in ("minted", "staged") and not stage.get("phase"))


def _spawn_refire(path: Path, claimed: dict) -> None:
    """Fire the claimed record's script once more with a scaled cap, then stamp the fire ids on both records; never raises."""
    from coordinator_core.locked_write import held_lock
    from coordinator_core.ops.workflow_fire import fire

    error = None
    new_id = None
    _REFIRING.active = True
    try:
        fired = fire.fire_workflow(
            claimed["script_path"], cwd=claimed["repo_root"], run_id=claimed["run_id"],
            max_turns=_refire_cap(claimed), claude_bin=claimed.get("claude_bin") or "claude",
            model=claimed.get("model") or fire.DEFAULT_MODEL, notify_to=claimed.get("notify_to"), refire=True) or {}
        new_id = fired.get("fire_id")
        if not new_id:
            error = f"refire not started: {fired.get('refused') or fired.get('error') or 'no fire_id returned'}"
    except Exception as exc:  # noqa: BLE001 - a refire failure is recorded, never raised from refresh
        error = f"{type(exc).__name__}: {exc}"
    finally:
        _REFIRING.active = False
    try:
        with held_lock(path.resolve(), timeout=10, holder_label="workflow.fire refire stamp"):
            current = fire._read_record(path) or claimed
            if new_id:
                fire._write_record(path, {**current, "refired_as": new_id})
                new_path = path.with_name(f"{new_id}.json")
                fresh = fire._read_record(new_path)
                if fresh is not None:
                    fire._write_record(new_path, {**fresh, "refire_of": claimed["fire_id"]})
            else:
                stamped = {k: v for k, v in current.items() if k != "refired_as"}
                fire._write_record(path, {**stamped, "refire_error": error})
    except Exception as exc:  # noqa: BLE001 - a stamp failure leaves the claim; no second refire is attempted
        import logging

        logging.getLogger(__name__).warning(
            "refire stamp failed for fire %s (new fire %s): %s: %s", path.stem, new_id, type(exc).__name__, exc)


def refresh_record(path: Path, record: dict, *, notify: bool = True, observe_live: bool = False) -> dict:
    """Refresh/persist a fire and serialize terminal delivery across processes.

    A busy notifier is skipped immediately, never waited on. Kernel-backed locking
    releases on process death on both Windows and POSIX; the record remains retryable.
    """
    from coordinator_core.locked_write import LockTimeout, held_lock
    from coordinator_core.ops.workflow_fire import fire

    terminal_checkpoint = None
    refire_claims: list[dict] = []

    def persist(value: dict) -> dict:
        if value.get("executor") == "headless":
            # Preserve engine-authored run/landing truth instead of parsing a Claude log.
            from coordinator_core.ops.workflow_fire import headless
            headless._save_record(path, value)
            return value
        return fire._write_record(path, value)

    def stamp_live(current: dict) -> dict:
        observed_at = fire.time.time()
        return {**current, "status_checked_at": observed_at, "status_checked_at_iso": fire._iso(observed_at)}

    def update(current: dict) -> dict:
        nonlocal terminal_checkpoint
        if current.get("executor") == "headless":
            verdict = _headless_owner_verdict(current)
            if _dead_owner_exit(current):
                if verdict == "live":
                    return persist(_retract_dead_owner(current))
                if verdict == "doubt" and _progress_after_settle(path, current):
                    return persist(_owner_unknown(current))
            if verdict == "live" and current.get("owner_state") == "unknown":
                current = persist({k: v for k, v in current.items() if k not in _OWNER_UNKNOWN_FIELDS})
            if verdict != "dead":
                if observe_live and current.get("state") == "running":
                    return stamp_live(current)
                return current
            # The writer can finish after the initial read but before its death probe.
            current = fire._read_record(path) or current
            refreshed = _refresh_headless(current)
        else:
            refreshed = fire._refresh_record_state(current)
        if refreshed is not current:
            refreshed = persist(refreshed)
            if refreshed.get("executor") == "headless" and refreshed.get("state") == "exited":
                terminal_checkpoint = refreshed
        try:
            if _refire_owed(refreshed):
                refreshed = persist({**refreshed, "refired_as": "pending"})
                refire_claims.append(refreshed)
        except Exception:  # noqa: BLE001 - a refire claim failure never blocks the settle
            pass
        try:
            refreshed = _halt_unlanded(path, current, refreshed)
        except Exception:  # noqa: BLE001 - a halt failure never blocks the notice
            pass
        if notify and refreshed.get("notify_to") and refreshed.get("state") == "exited":
            notified = notify_terminal(refreshed)
            if notified != refreshed:
                refreshed = persist(notified)
        try:
            return _halt_notice(path, refreshed)
        except Exception:  # noqa: BLE001 - a notice failure never blocks the refresh
            return refreshed

    if observe_live and record.get("executor") == "headless" and record.get("state") == "running":
        record = fire._read_record(path) or record
        if record.get("state") == "running" and record.get("owner_state") != "unknown" and _headless_owner_live(record):
            return stamp_live(record)

    # Settled unaddressed history needs no write or lock on a registry sweep.
    if (record.get("executor") != "headless" and not record.get("notify_to") and fire._refresh_record_state(record) is record
            and not _halt_owed(record)):
        return record
    try:
        with held_lock(path.resolve(), timeout=0, holder_label="workflow.fire notification"):
            result = update(fire._read_record(path) or record)
    except LockTimeout:
        return record
    except OSError as exc:
        result = {**(terminal_checkpoint or record), "notify_error": f"Notification refresh not persisted: {exc}"}
    if terminal_checkpoint is not None:
        from coordinator_core.ops.workflow_fire import headless

        headless._refresh_owner_workflow(terminal_checkpoint)
    if refire_claims:
        _spawn_refire(path, refire_claims[0])
        result = fire._read_record(path) or result
    return result
