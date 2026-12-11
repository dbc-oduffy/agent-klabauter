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

from datetime import datetime, timezone
import json
import sys
from typing import Any, Callable
from pathlib import Path

from coordinator_core.agent_pipe import notice_ledger

FROM_IDENTITY = "workflow.fire"
_NON_TERMINAL = ("pending", "running")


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


def _landing_view(record: dict) -> Any:
    """The record's landing for the notice: the refusal brief when the landing or result carries a halt or refusal, else the landing unchanged."""
    from coordinator_core.ops import refusal_brief

    landing = record.get("landing")
    for candidate in (landing, record.get("result")):
        if isinstance(candidate, dict):
            brief = refusal_brief.brief(candidate)
            if brief is not None:
                return brief
    return landing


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
        text = (f"{label}: fire_id={record['fire_id']} exit_code={exit_code} "
                f"outcome={record.get('outcome', 'unknown')} journal={record.get('journal_path')} "
                f"landing={json.dumps(_landing_view(record))}")
        return f"{text}\n{_validation_line(record)}" if validation else text
    if record.get("execution_started") is None and record.get("execution_note"):
        return (f"workflow.fire reservation expired (execution-unknown): fire_id={record.get('fire_id')}. "
                f"{record['execution_note']}")
    text = (
        f"workflow.fire driver finished (driver-done, not run-completed): "
        f"fire_id={record.get('fire_id')} state={record.get('state')} "
        f"exit_code={'unknown' if exit_code is None else exit_code} "
        f"log={record.get('log_path') or 'unknown'}. "
        f"Check workflow.fire_status({record.get('fire_id')}) for the run outcome."
    )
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


def _headless_owner_live(record: dict) -> bool:
    """Defer to an active writer; an explicit release transfers notification ownership."""
    from coordinator_core.ops.workflow_fire import fire

    if record.get("notify_owner_released") is True:
        return False
    pid = record.get("notify_owner_pid", record.get("pid"))
    birth = record.get("notify_owner_birth", record.get("pid_birth"))
    if type(pid) is not int or pid <= 0:
        return False
    if sys.platform == "win32" and birth is not None and fire._driver_live({"pid": pid, "pid_birth": birth}):
        return True

    import psutil

    try:
        owner = psutil.Process(pid)
        if not owner.is_running() or owner.status() == psutil.STATUS_ZOMBIE:
            return False
        if birth is None:
            return record.get("pid_birth_denied") is True
        return fire._birth_matches(pid, birth)
    except psutil.NoSuchProcess:
        return False
    except psutil.AccessDenied:
        return True


def _refresh_headless(record: dict) -> dict:
    if _headless_owner_live(record) or record.get("state") not in _NON_TERMINAL:
        return record
    if record.get("state") == "pending":
        import time
        from coordinator_core.ops.workflow_fire import fire
        if time.time() - record.get("reserved_at", 0) <= fire._PENDING_RECLAIM_TIMEOUT_S:
            return record
    return {**record, "state": "exited", "exit_code": None, "outcome": "unknown",
            "outcome_basis": "headless owner exited before terminal checkpoint"}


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
            out["notify_error"] = f"{delivery.status}: {delivery.reason}"
            out.pop("notified_at", None)
        else:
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
    """True when a non-headless fire that ended without landing still owes its run a halt marker or a halt commit."""
    from coordinator_core.ops.dispatch_emit import failed_fire_halt

    if record.get("executor") == "headless" or record.get("state") != "exited":
        return False
    if "unlanded_halt" not in record:
        return bool(record.get("halt_on_exit") and record.get("run_id") and record.get("repo_root")
                    and record.get("outcome") in failed_fire_halt.UNLANDED_OUTCOMES)
    return _halt_commit_owed(record)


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


def _halt_unlanded(path: Path, current: dict, refreshed: dict) -> dict:
    """Write the halt marker once for the transition to an unlanded exit, then start (or retry) its commit off-thread."""
    from coordinator_core.ops.dispatch_emit import failed_fire_halt
    from coordinator_core.ops.workflow_fire import fire

    if refreshed.get("executor") == "headless" or refreshed.get("state") != "exited":
        return refreshed
    if "unlanded_halt" not in refreshed:
        transitioned = current.get("state") != "exited"
        if not ((transitioned or refreshed.get("halt_on_exit")) and refreshed.get("run_id") and refreshed.get("repo_root")
                and refreshed.get("outcome") in failed_fire_halt.UNLANDED_OUTCOMES):
            return refreshed
        refreshed = fire._write_record(path, {**refreshed, "unlanded_halt": failed_fire_halt.halt_unlanded_fire(refreshed)})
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


def refresh_record(path: Path, record: dict, *, notify: bool = True, observe_live: bool = False) -> dict:
    """Refresh/persist a fire and serialize terminal delivery across processes.

    A busy notifier is skipped immediately, never waited on. Kernel-backed locking
    releases on process death on both Windows and POSIX; the record remains retryable.
    """
    from coordinator_core.locked_write import LockTimeout, held_lock
    from coordinator_core.ops.workflow_fire import fire

    terminal_checkpoint = None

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
            if _headless_owner_live(current):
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
        if record.get("state") == "running" and _headless_owner_live(record):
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
    return result
