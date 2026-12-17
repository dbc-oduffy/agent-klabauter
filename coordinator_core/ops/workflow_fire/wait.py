"""
coordinator_core.ops.workflow_fire.wait -- JSON-RPC "workflow.fire_wait".

Purpose: ONE non-blocking read answering "has this fire exited, and what did it
land". It refreshes the record through ``fire.fire_status`` and never sleeps; the
blocking loop lives in the cold ``coordinator-invoke`` client, so no warm handler
is held past ``ipc._timeout_for``.

Wire params:
    fire_id (str, optional)           -- the ``fire_id`` from a ``workflow.fire`` reply. Omitted:
                                          the caller session's own open runs in this repo only.
    poll_interval_s (number, optional) -- read by the client loop only (default 5,
                                          clamped 1..60); accepted and ignored here.

Reply (always these keys): ``fire_id``, ``found``, ``state``, ``outcome``, ``run_id``,
``commit_sha``, ``commit_sha_reason``, ``timed_out``, ``exit_code``, ``timeout_s``,
``deadline_at``, ``reason`` (why an exited fire failed, else None), ``run_view``
(``run_feed.run_view``; None when no repo is known). A no-fire_id reply adds ``runs``:
one such reply per open run; exactly one open run also fills the top-level keys, none or
several leave ``found: False`` with the reason.

Lookup failure vs observed failed fire: ``found: False`` (with ``reason``) means the lookup
failed; ``found: True`` with ``state: exited`` and a nonzero ``exit_code`` / failed ``outcome``
means the lookup succeeded and the fire failed. ``fire_status`` exit semantics are not touched here.

A headless fire's run_view takes its stage from the fire state and its phase from the journal when the run-stage row carries none.

Negative-spec:
  - Never waits: a running fire replies ``state: running`` with no git spawn.
  - ``commit_sha`` is resolved only once ``state`` is ``exited``: the record's landing
    sha first, else one ``git log --all --grep "Session-Id: <driver_session_id>"``.
    A zero there is a question, never a verdict (``fire.fire_status`` docstring).
"""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Optional

from coordinator_core.git.run import run_git
from coordinator_core.ipc import CallerFacingValidationError, register_op
from coordinator_core.ops.workflow_fire import fire
from coordinator_core.ops.workflow_fire.intended_stop import INTENDED_STOP_OUTCOMES

DEFAULT_TIMEOUT_S = 14400
LANDED_VERIFY_INDETERMINATE = "landed-verify-indeterminate"
LANDED_VERIFY_INDETERMINATE_EXIT = 3


def _deadline(record: dict) -> tuple[Optional[float], Optional[float]]:
    timeout_s = record.get("timeout_s")
    if not isinstance(timeout_s, (int, float)) or isinstance(timeout_s, bool):
        timeout_s = DEFAULT_TIMEOUT_S
    start = record.get("started_at") or record.get("reserved_at")
    if not isinstance(start, (int, float)):
        return timeout_s, None
    return timeout_s, start + timeout_s


def _commit_sha(record: dict, cwd: Optional[str]) -> tuple[Optional[str], Optional[str]]:
    if record.get("outcome") == "not_landed":
        return None, "run did not land"
    if record.get("outcome") in INTENDED_STOP_OUTCOMES:
        return None, f"run stopped: {record['outcome']}"
    if record.get("outcome") == "chained":
        child = (record.get("chained") or {}).get("child_run_id")
        return None, f"run chained to {child}"
    landing = record.get("landing")
    if isinstance(landing, dict) and landing.get("sha") and landing.get("committed") is not False:
        return str(landing["sha"]), None
    session_id = record.get("driver_session_id")
    if not session_id:
        return None, "no landing sha and no driver session id"
    done = run_git(
        ["log", "--all", "--fixed-strings", "--grep", f"Session-Id: {session_id}", "-n1", "--format=%H"],
        cwd=cwd,
    )
    sha = done.stdout.strip() if done.returncode == 0 else ""
    if sha:
        return sha, None
    return None, "nothing landed" if done.returncode == 0 else "git log failed"


def _failure_reason(record: dict) -> Optional[str]:
    """Why an exited fire failed, from the record's own evidence; None when it did not fail.

    Failed means a nonzero ``exit_code`` or a non-clean settled ``outcome``. The parts are
    the outcome, its recorded error, failure subtype and basis, the execution note, then the last startup-log
    line, so a nonzero exit never reaches the caller as a bare number.
    """
    if record.get("state") != "exited":
        return None
    code = record.get("exit_code")
    outcome = record.get("outcome")
    if outcome == LANDED_VERIFY_INDETERMINATE:
        return None
    failed_code = isinstance(code, int) and not isinstance(code, bool) and code != 0
    if not failed_code and outcome not in ("failed", "denied", "truncated", "not_landed"):
        return None
    parts = []
    if failed_code:
        parts.append(f"workflow exit_code={code}")
    if outcome:
        parts.append(f"outcome={outcome}")
    for key in ("error", "failure_subtype", "outcome_basis", "execution_note"):
        value = record.get(key)
        if isinstance(value, str) and value.strip():
            parts.append(f"{key}={value.strip()}")
    tail = record.get("startup_log_tail")
    if isinstance(tail, str):
        lines = [ln.strip() for ln in tail.splitlines() if ln.strip()]
        if lines:
            parts.append(f"log tail: {lines[-1]}")
    return "; ".join(parts) if parts else "workflow failed; the fire record carries no reason"


def _headless_view(record: dict) -> dict | None:
    from coordinator_core.ops._path_guard import safe_id
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage
    from coordinator_core.ops.workflow_fire.session_runs import _project_fire

    run_id, fire_id, root = record.get("run_id"), record.get("fire_id"), record.get("repo_root")
    if (
        record.get("executor") != "headless"
        or not isinstance(run_id, str)
        or not safe_id(run_id)
        or not isinstance(fire_id, str)
        or not safe_id(fire_id)
    ):
        return None
    if not isinstance(root, str) or not Path(root).is_absolute():
        return None
    try:
        stage = read_run_stage(Path(root), run_id) or {}
        projected = _project_fire(fire._registry_dir(root), record, stage)
    except (OSError, RuntimeError, ValueError):
        return None
    stage_name = stage.get("stage") if stage.get("fire_id") == fire_id else record.get("state")
    return {
        "fire_id": fire_id, "run_id": run_id, "stage": stage_name or projected.stage,
        "phase": projected.stage if projected.terminal_outcome is None and projected.stage != stage_name else None,
        "terminal_outcome": projected.terminal_outcome, "observed_at": record.get("status_checked_at_iso"),
    }


@register_op("workflow.fire_wait")
def _workflow_fire_wait(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "workflow.fire_wait" handler -- see module docstring for the wire contract."""
    fire_id = params.get("fire_id")
    cwd = str(repo_root) if repo_root is not None else None
    if not fire_id:
        return _own_open_runs(cwd, repo_root)
    record = fire.fire_status(fire_id, cwd=cwd)
    if record is None:
        return _not_found(fire_id, "no record for fire_id")
    return _reply(fire_id, record, repo_root)


def _not_found(fire_id: Optional[str], reason: str) -> dict:
    return {
        "fire_id": fire_id, "found": False, "state": None, "outcome": None, "run_id": None,
        "commit_sha": None, "commit_sha_reason": reason, "timed_out": False,
        "exit_code": None, "timeout_s": None, "deadline_at": None,
        "reason": reason, "run_view": None,
    }


def _run_view(record: dict, repo_root: Optional[Path]) -> Optional[dict]:
    root = repo_root if repo_root is not None else record.get("repo_root")
    if not root:
        return None
    from coordinator_core.ops.workflow_fire.run_feed import run_view

    view = run_view(Path(root), record)
    headless = _headless_view(record)
    if headless is not None:
        view = {
            **view,
            "stage": headless["stage"],
            "phase": view["phase"] or headless["phase"],
            "terminal_outcome": view["terminal_outcome"] or headless["terminal_outcome"],
            "observed_at": _later_stamp(view["observed_at"], headless["observed_at"]),
        }
    fire_key = view.get("fire_id") or record.get("fire_id")
    if isinstance(fire_key, str):
        view = {**view, "observed_at": _high_water_stamp(fire_key, view.get("observed_at"))}
    return view


_OBSERVED_HIGH_WATER: dict[str, str] = {}
_OBSERVED_HIGH_WATER_CAP = 256


def _high_water_stamp(fire_id: str, observed_at: Optional[str]) -> Optional[str]:
    """The latest ``observed_at`` seen for ``fire_id`` in this process, so a later poll never reports an earlier instant."""
    kept = _later_stamp(_OBSERVED_HIGH_WATER.get(fire_id), observed_at)
    if kept is not None:
        if fire_id not in _OBSERVED_HIGH_WATER and len(_OBSERVED_HIGH_WATER) >= _OBSERVED_HIGH_WATER_CAP:
            _OBSERVED_HIGH_WATER.pop(next(iter(_OBSERVED_HIGH_WATER)))
        _OBSERVED_HIGH_WATER[fire_id] = kept
    return kept


def _later_stamp(first: Optional[str], second: Optional[str]) -> Optional[str]:
    """The later of two ISO stamps, returned as the original string; the parseable one when only one parses, None when neither is set."""
    from datetime import datetime, timezone

    def parse(value: Optional[str]) -> Optional[datetime]:
        if not isinstance(value, str):
            return None
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)

    first_at, second_at = parse(first), parse(second)
    if first_at is not None and second_at is not None:
        return first if first_at >= second_at else second
    if first_at is not None:
        return first
    if second_at is not None:
        return second
    return first or second


def _owner_live_record(record: dict) -> dict:
    """The record with a stored dead-owner settle retracted while the owner's PID+birth still match; unchanged otherwise.

    Not persisted here: ``notify.refresh_record`` owns persistence. The verdict is probed only for a dead-owner settle.
    """
    from coordinator_core.ops.workflow_fire import notify

    if notify._dead_owner_exit(record) and notify._headless_owner_verdict(record) == "live":
        return notify._retract_dead_owner(record)
    return record


def _reply(fire_id: str, record: dict, repo_root: Optional[Path]) -> dict:
    record = _owner_live_record(record)
    state = record.get("state")
    timeout_s, deadline_at = _deadline(record)
    sha, reason = (None, "run not exited")
    if state == "exited":
        sha, reason = _commit_sha(record, str(repo_root) if repo_root is not None else record.get("repo_root"))
    return {
        "reason": _failure_reason(record),
        "fire_id": fire_id,
        "found": True,
        "state": state,
        "outcome": record.get("outcome"),
        "outcome_basis": record.get("outcome_basis"),
        "run_id": record.get("run_id"),
        "commit_sha": sha,
        "commit_sha_reason": reason,
        "timed_out": state != "exited" and deadline_at is not None and time.time() > deadline_at,
        "exit_code": record.get("exit_code"),
        "timeout_s": timeout_s,
        "deadline_at": deadline_at,
        "run_view": _run_view(record, repo_root),
    }


def _own_open_runs(cwd: Optional[str], repo_root: Optional[Path]) -> dict:
    from coordinator_core.ops.workflow_fire import authority
    from coordinator_core.ops.workflow_fire.session_runs import open_runs_for_session

    if repo_root is None:
        return {**_not_found(None, "no repo_root: cannot resolve the caller's runs"), "runs": []}
    try:
        session_id = authority.fire_record_caller_session_id(authority.caller_principal(cwd))
    except Exception:  # noqa: BLE001 -- an unresolvable caller owns no run
        session_id = None
    if not session_id:
        return {**_not_found(None, "caller session unresolved: pass fire_id"), "runs": []}
    runs = []
    for open_run in open_runs_for_session(repo_root, session_id):
        fid = open_run.get("fire_id")
        record = fire.fire_status(fid, cwd=cwd) if fid else None
        if record is not None:
            runs.append(_reply(fid, record, repo_root))
    if len(runs) == 1:
        return {**runs[0], "runs": runs}
    reason = "no open run owned by this session in this repo" if not runs else (
        f"{len(runs)} open runs owned by this session; pass fire_id to pick one")
    return {**_not_found(None, reason), "runs": runs}


@register_op("headless.execute", params_schema={
    "type": "object",
    "properties": {"fire_id": {"type": "string", "pattern": "^[0-9a-f]{32}$"}},
    "required": ["fire_id"],
    "additionalProperties": False,
})
def _headless_execute(params: dict, repo_root: Optional[Path] = None) -> dict:
    """Report the broker's halt commit or refusal for an existing headless fire.

    Supply only the fire_id from the launcher. The report state is missing,
    pending, terminal-no-halt, committed, or refused.
    A committed or refused report includes the broker request_id for that run,
    plus the verified sha or sanitized refusal code.
    """
    fire_id = params.get("fire_id")
    if not isinstance(fire_id, str) or not re.fullmatch(r"[0-9a-f]{32}", fire_id):
        raise CallerFacingValidationError("headless.execute requires a 32-character lowercase hex fire_id")

    record = fire.fire_status(fire_id, cwd=str(repo_root) if repo_root is not None else None)
    reply = {"fire_id": fire_id, "run_id": None, "state": "missing", "committed": False}
    if record is None:
        return reply
    if record.get("fire_id") != fire_id or record.get("executor") != "headless":
        raise CallerFacingValidationError("headless.execute requires a matching headless fire")

    emitted_root = record.get("emitted_root") or {}
    run_id = emitted_root.get("run_id") or record.get("run_id")
    reply.update(run_id=run_id, state="pending")
    if record.get("state") != "exited":
        return reply

    reply["state"] = "terminal-no-halt"
    outcome = record.get("halt_commit_outcome")
    if not isinstance(outcome, dict) or not isinstance(run_id, str) or not run_id:
        return reply
    if outcome.get("fire_id") != fire_id or outcome.get("run_id") != run_id:
        return reply
    request_id = outcome.get("request_id")
    if not isinstance(request_id, str) or not request_id:
        return reply

    sha = outcome.get("sha")
    if (
        outcome.get("committed") is True
        and isinstance(sha, str)
        and re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", sha)
    ):
        reply.update(state="committed", request_id=request_id, committed=True, sha=sha)
        if isinstance(outcome.get("scope_drift"), dict):
            reply["scope_drift"] = outcome["scope_drift"]
    elif outcome.get("committed") is False:
        from coordinator_core.ops.workflow_fire.headless import _HALT_CONTRACT_REFUSALS

        refused = outcome.get("refused")
        if isinstance(refused, str) and (refused in _HALT_CONTRACT_REFUSALS or refused == "halt-worker-refused"):
            reply.update(state="refused", request_id=request_id, refused=refused)
    return reply
