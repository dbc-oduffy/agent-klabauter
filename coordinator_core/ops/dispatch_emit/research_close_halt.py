"""The halt record of a failed ``research.close``, and its clearing when a corrected close commits.

``settle_close_reply`` is the one entry ``research.close`` calls on every reply; ``record_failed_close`` also
serves the raised-exception path, and ``record_returned_refusal`` the fire whose script returned the refusal.
The marker is ``halted: research_close_failed`` written through ``halted_run.write_halt_marker``; its
``next_action`` is an exit object whose call is the exact failed ``research.close`` call. Runs marked: the run named by ``run_id`` when it is an emitted pipeline run
(``state/warp/<run_id>``, created when absent) or its record dir exists, and each held ``ask-*`` parent bound to the
same sizing. A run already landed, closed or superseded, or halted for another
cause, is left alone. A failure here never replaces the close's reply: it lands as ``halt_record_error``.
"""
from __future__ import annotations

import json
import os
import posixpath
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

HALT_RESEARCH_CLOSE_FAILED = "research_close_failed"
FAILED_CLOSE_FIELD = "failed_close"

#: How many of the newest ``ask-*`` record dirs a clearing close looks through for its own markers.
CLEAR_SCAN_CAP = 300

_ENDED_STATUSES = ("landed", "closed", "superseded")
_STEP_KEYS = (
    ("secret_hits", "secrets"),
    ("rulings_refused", "rulings"),
    ("evidence_reason", "credit"),
    ("promote_error", "promote"),
    ("open_rows", "criterion"),
    ("pm_decisions", "criterion"),
    ("paths", "commit"),
)


def close_failed(reply: object) -> bool:
    """True when the close reply is a failure: a non-zero ``exit_code`` or a ``halted`` value."""
    return isinstance(reply, dict) and (reply.get("exit_code", 0) not in (0, None) or bool(reply.get("halted")))


def close_clean(reply: object) -> bool:
    """True when the close reply is a committed success carrying no ``halted`` value."""
    return isinstance(reply, dict) and reply.get("exit_code", 0) == 0 and reply.get("committed") is True and not reply.get("halted")


def failed_step(reply: object, exc: Optional[BaseException] = None) -> str:
    """Where the close stopped: ``exception``, a step named by the reply's own keys, else ``close``."""
    if exc is not None:
        return "exception"
    if not isinstance(reply, dict):
        return "close"
    if reply.get("halted") == "criterion_not_met":
        return "criterion"
    for key, step in _STEP_KEYS:
        if reply.get(key):
            return step
    if reply.get("halted") and reply.get("halted") != "pm_decision_required":
        return "rag_gate"
    return "close"


def close_call(params: dict) -> str:
    """The exact ``coordinator-invoke research.close '<params>'`` call, as one single-quoted shell argument.

    The word that ``halt_refire.is_exit_next_action`` rejects and the apostrophe are written as unicode
    escapes, which decode to the same params."""
    text = json.dumps(params, sort_keys=True, ensure_ascii=True)
    text = text.replace("Workflow", "\\u0057orkflow").replace("'", "\\u0027")
    return f"coordinator-invoke research.close '{text}'"


def _sizing_stem(sizing: object) -> Optional[str]:
    if isinstance(sizing, str) and sizing:
        return posixpath.splitext(posixpath.basename(sizing.replace("\\", "/")))[0] or None
    return None


def _run_sizing(root: Path, run_id: str, record: Optional[Path] = None) -> Optional[str]:
    """The sizing a run's ``run.json`` names, else None."""
    try:
        from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

        path = (record or root / RECORD_DIR_ROOT / run_id) / "run.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        return data.get("sizing_rel") if isinstance(data, dict) and isinstance(data.get("sizing_rel"), str) else None
    except (OSError, ValueError):
        return None


def _research_record(root: Path, run_id: str) -> Optional[Path]:
    """``state/warp/<run_id>`` of an emitted pipeline run, existing or not; None for any other id."""
    from coordinator_core.ops.dispatch_emit import pipeline_run

    if pipeline_run.emitted_pipeline_run(root, run_id) is None:
        return None
    return pipeline_run.state_run_dir(root, run_id)


def _own_record(root: Path, run_id: str) -> Optional[Path]:
    """The record dir of ``run_id`` when it exists, else None (also for an unsafe id)."""
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    try:
        record = _research_record(root, run_id) or record_dir(root, run_id)
    except ValueError:
        return None
    return record if record.is_dir() else None


def _held_parents(root: Path, run_id: str, stem: Optional[str]) -> list:
    """Record dirs of the held ``ask-*`` runs bound to the sizing ``stem``."""
    if not stem:
        return []
    from coordinator_core.ops.dispatch_emit import run_token
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

    out = []
    for rec in run_token.held_records(root):
        rid = rec.get("run_id")
        if not (isinstance(rid, str) and rid.startswith("ask-")) or rid == run_id:
            continue
        if _sizing_stem(_run_sizing(root, rid) or rec.get("sizing_rel")) != stem:
            continue
        record = root / RECORD_DIR_ROOT / rid
        if record.is_dir():
            out.append(record)
    return sorted(set(out))


def _markable(root: Path, record: Path) -> bool:
    """False for a run that landed, closed, was superseded, or is halted for another cause."""
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage

    try:
        marker = halted_run.read_strict(record)
    except ValueError:
        return False
    if marker is not None:
        if marker.get("status") in _ENDED_STATUSES:
            return False
        if marker.get("status") == halted_run.STATUS_HALTED and marker.get("halted") != HALT_RESEARCH_CLOSE_FAILED:
            return False
    stage = read_run_stage(root, record.name)
    return not (stage and stage.get("stage") == "landed")


def _prior_stage(root: Path, record: Path) -> Optional[str]:
    """The run-stage before this halt; a repeated failure keeps the first one."""
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage

    try:
        marker = halted_run.read_strict(record) or {}
    except ValueError:
        marker = {}
    kept = (marker.get(FAILED_CLOSE_FIELD) or {}).get("prior_stage") if marker.get("halted") == HALT_RESEARCH_CLOSE_FAILED else None
    if isinstance(kept, str) and kept:
        return kept
    stage = (read_run_stage(root, record.name) or {}).get("stage")
    return stage if isinstance(stage, str) else None


def record_failed_close(
    worktree: Path, params: dict, *, reply: Optional[dict] = None, exc: Optional[BaseException] = None
) -> dict:
    """Write the failed-close halt marker on each markable run; return the reply keys to merge.

    ``{"halt_record": [<repo-relative marker paths>]}``, or ``{"halt_record": None, "halt_record_reason": ...}``
    when no run dir resolves or every run is left alone. Only an emitted pipeline run has its record dir created."""
    from coordinator_core.ops.dispatch_emit import halt_refire, halted_run

    root = Path(worktree)
    run_id = str(params.get("run_id") or "")
    research = _research_record(root, run_id) if run_id else None
    if research is not None:
        research.mkdir(parents=True, exist_ok=True)
    own = _own_record(root, run_id) if run_id else None
    sizing = params.get("sizing") if isinstance(params.get("sizing"), str) else None
    stem = _sizing_stem(sizing or (_run_sizing(root, run_id, own) if own else None))
    records = ([own] if own is not None else []) + [p for p in _held_parents(root, run_id, stem) if p != own]
    if not records:
        return {"halt_record": None, "halt_record_reason": f"no record dir resolves for run {run_id!r}"}
    step = failed_step(reply, exc)
    error = f"{type(exc).__name__}: {exc}" if exc is not None else str((reply or {}).get("error") or (reply or {}).get("halted") or "research.close failed")
    reason = f"research.close failed at {step}: {error}"
    remedy = (reply or {}).get("next_action") if isinstance((reply or {}).get("next_action"), dict) else None
    written = []
    for record in records:
        if not _markable(root, record):
            continue
        fields = {"run_id": run_id, "step": step, "params": params, "prior_stage": _prior_stage(root, record)}
        if remedy is not None:
            fields["remedy"] = remedy
        marker = halted_run.write_halt_marker(
            record,
            halted=HALT_RESEARCH_CLOSE_FAILED,
            sizing_rel=sizing or _run_sizing(root, record.name, record),
            reason=reason,
            next_action=halt_refire.exit_next_action(
                reason=reason, route=halt_refire.ROUTE_RESUME, call=close_call(params)
            ),
            extra={FAILED_CLOSE_FIELD: fields},
        )
        written.append(Path(marker).relative_to(root).as_posix() if Path(marker).is_relative_to(root) else Path(marker).as_posix())
    if not written:
        return {"halt_record": None, "halt_record_reason": f"run {run_id!r} already ended or halted for another cause"}
    return {"halt_record": written}


def record_returned_refusal(repo_root: Path, run_id: str, result: object) -> list:
    """Record a research run whose script returned a refused ``research.close``; return the marker paths written.

    ``[]`` unless *run_id* is an emitted research run, *result* carries the refusal and the close call's params
    for that run, and the run has no marker yet."""
    from coordinator_core.ops.dispatch_emit import halted_run, returned_halt
    from coordinator_core.ops.workflow_fire import fire

    root = Path(repo_root)
    if returned_halt.research_run_id(run_id) is None or not isinstance(result, dict):
        return []
    error = fire._close_refusal_reason(result)
    action = result.get("next_action")
    params = action.get("params") if isinstance(action, dict) and action.get("op") == "research.close" else None
    if error is None or not isinstance(params, dict) or params.get("run_id") != run_id:
        return []
    record = _research_record(root, run_id)
    if record is None or (record / halted_run.HALTED_FILE).exists():
        return []
    return record_failed_close(root, params, reply={"exit_code": 1, "error": error}).get("halt_record") or []


def _siblings_open(worktree: Path, params: dict, run_id: str) -> bool:
    from coordinator_core.ops import _research_trail

    group = params.get("group_runs")
    if not isinstance(group, list):
        return False
    return any(isinstance(g, str) and g != run_id and _research_trail.locate_trail(worktree, g) is None for g in group)


def _marked_records(root: Path, run_id: str) -> list:
    """Record dirs holding a live ``research_close_failed`` marker of this close's ``run_id``."""
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

    candidates = []
    own = _own_record(root, run_id)
    if own is not None:
        candidates.append(own)
    base = root / RECORD_DIR_ROOT
    try:
        with os.scandir(base) as it:
            names = sorted((e.name for e in it if e.name.startswith("ask-") and e.is_dir()), reverse=True)
    except OSError:
        names = []
    candidates += [base / n for n in names[:CLEAR_SCAN_CAP] if base / n != own]
    out = []
    for record in candidates:
        try:
            marker = halted_run.read_strict(record)
        except ValueError:
            continue
        failed = (marker or {}).get(FAILED_CLOSE_FIELD)
        if (
            marker and marker.get("status") == halted_run.STATUS_HALTED
            and marker.get("halted") == HALT_RESEARCH_CLOSE_FAILED
            and isinstance(failed, dict) and failed.get("run_id") == run_id
        ):
            out.append((record, failed))
    return out


def clear_failed_close(worktree: Path, params: dict) -> list:
    """After a committed clean close, end this close's failed-close markers; return the cleared marker paths.

    A parent whose ``group_runs`` siblings are still open is retracted; any other marker is closed. A parent
    that was ``minted`` before the halt is stamped ``landed``: ``stamp_closed_research_asks`` skipped it
    because the halt had moved it off ``minted``."""
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import stamp_run_stage_at

    root = Path(worktree)
    run_id = str(params.get("run_id") or "")
    at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    reason = f"a corrected research.close for {run_id} committed"
    cleared = []
    for record, failed in _marked_records(root, run_id):
        parent = record.name.startswith("ask-")
        if parent and _siblings_open(root, params, run_id):
            done = halted_run.mark_retracted(record, reason)
        else:
            done = halted_run.mark_closed(record, reason, at)
            if done and parent and failed.get("prior_stage") == "minted":
                stamp_run_stage_at(record, "landed")
        if done:
            cleared.append((record / halted_run.HALTED_FILE).relative_to(root).as_posix())
    return cleared


def settle_close_reply(worktree: Path, params: dict, reply: dict) -> dict:
    """The close reply with its halt record: a failure writes it, a committed clean close clears it.

    Never raises: a failure of this step lands as ``halt_record_error`` on the reply."""
    try:
        if close_failed(reply):
            return {**reply, **record_failed_close(worktree, params, reply=reply)}
        if close_clean(reply):
            cleared = clear_failed_close(worktree, params)
            return {**reply, "halt_record_cleared": cleared} if cleared else reply
    except Exception as err:  # noqa: BLE001 -- the halt record never replaces the close's own reply
        return {**reply, "halt_record_error": f"{type(err).__name__}: {err}"}
    return reply


def record_raised_close(worktree: Path, params: dict, exc: BaseException) -> None:
    """Write the failed-close halt for a close that raised; never raises, the caller re-raises ``exc``."""
    try:
        record_failed_close(worktree, params, exc=exc)
    except Exception:  # noqa: BLE001 -- the original exception is the one that propagates
        pass
