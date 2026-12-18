"""Durable stage machine for one roll-call run: collecting -> assembled -> rewrite_pending -> done.

The state lives under ``run`` on the roll-call record (``{stage, pm_invocation, caller_session_id,
started_at, document_path, brief_path, package_path}``) and moves only through ``advance`` on the
same roll-call id. Fan-out stays with ``roll_call_deliver``; assembly with ``roll_call_document``;
the package with ``roll_call_package``. Nothing here sends, spawns or waits: a call returns the
stage it reached.
"""

from __future__ import annotations

import hashlib
import time
from pathlib import Path
from typing import Any, Optional

from coordinator_core.group_em import atomic_record, roll_call, roll_call_document, roll_call_package

STAGES = ("collecting", "assembled", "rewrite_pending", "done")
ID_PREFIX = "rc-pm-"


def _now() -> float:
    return time.time()


def invocation_roll_call_id(pm_invocation: str) -> str:
    """The one roll-call id of a PM invocation: the same turn ref always names the same id."""
    digest = hashlib.sha256(pm_invocation.strip().encode("utf-8")).hexdigest()[:12]
    return f"{ID_PREFIX}{digest}"


def _who(row: dict) -> str:
    return str(row.get("name") or row.get("key") or "(unnamed)")


def _matched(record: dict, info: dict) -> list:
    """``[(kind, row)]`` for each addressee any alias of which replied: one entry per session."""
    replied = set(info.get("replied", []))
    out = []
    for kind in ("local", "far"):
        keys = roll_call._addressee_ids({kind: (record.get("addressees") or {}).get(kind, [])})
        for (_key, ids), row in zip(keys, (record.get("addressees") or {}).get(kind, [])):
            if ids & replied:
                out.append((kind, row))
    return out


def box_coverage(record: dict, status: dict) -> dict:
    """``{box_id: {phase: {replied, total}}}``: one count per addressed session, by the box it lives on."""
    addressees = record.get("addressees") or {}
    out: dict = {}
    for kind in ("local", "far"):
        for row in addressees.get(kind, []):
            slot = out.setdefault(roll_call_package._box_of(kind, row), {p: {"replied": 0, "total": 0} for p in roll_call.PHASES})
            for phase in roll_call.PHASES:
                slot[phase]["total"] += 1
    for phase in roll_call.PHASES:
        for kind, row in _matched(record, (status.get("phases") or {}).get(phase) or {}):
            out[roll_call_package._box_of(kind, row)][phase]["replied"] += 1
    return out


def coverage(status: dict, record: Optional[dict] = None) -> dict:
    """``{phase: {replied, missing, late, deadline}}``: replied is a count, missing names the EMs.

    With ``record`` the count is of addressed sessions, so a session that replied under two aliases counts once.
    """
    out = {}
    for phase in roll_call.PHASES:
        info = (status.get("phases") or {}).get(phase) or {}
        out[phase] = {
            "replied": len(_matched(record, info)) if record is not None else len(info.get("replied", [])),
            "missing": sorted(_who(row) for row in info.get("missing", [])),
            "late": sorted(str(key) for key in info.get("late", [])),
            "deadline": info.get("deadline"),
        }
    return out


def _gap_lines(status: dict) -> list:
    lines = ["## Coverage gaps (engine-computed)", ""]
    gaps = 0
    for phase, info in coverage(status).items():
        title = phase.capitalize()
        if info["missing"]:
            lines.append(f"- {title} missing: {', '.join(info['missing'])}")
            gaps += 1
        if info["late"]:
            lines.append(f"- {title} late: {', '.join(info['late'])}")
            gaps += 1
    for row in status.get("undelivered", []) or []:
        lines.append(f"- Undelivered: {_who(row)} ({row.get('state')})")
        gaps += 1
    if not gaps:
        lines.append("- none: every addressee replied in both phases")
    lines.append("")
    return lines


def _write_brief(roll_call_id: str, status: dict, home: Optional[Path]) -> tuple:
    base = roll_call_document.write_rewrite_brief(roll_call_id, home)
    text = base.read_text(encoding="utf-8").rstrip("\n") + "\n\n" + "\n".join(_gap_lines(status))
    roll_call_document._write_text_atomic(base, text)
    return base, text


def _update_run(roll_call_id: str, home: Optional[Path], **fields: Any) -> Optional[dict]:
    path = roll_call.record_path(roll_call_id, home)
    with atomic_record.holder_lock(path):
        record = atomic_record.read_json_tolerant(path)
        if record is None:
            return None
        run = record.setdefault("run", {})
        run.update(fields)
        atomic_record.write_json_atomic(path, record)
        return dict(run)


def mark_started(
    roll_call_id: str,
    pm_invocation: str,
    caller_session_id: str,
    home: Optional[Path] = None,
    now: Optional[float] = None,
) -> Optional[dict]:
    """Stamp ``run`` (stage ``collecting``, the PM invocation) on the record once; None when it is absent.

    A record that already carries ``run`` is returned unchanged, so a repeat never rewrites the invocation.
    """
    path = roll_call.record_path(roll_call_id, home)
    with atomic_record.holder_lock(path):
        record = atomic_record.read_json_tolerant(path)
        if record is None:
            return None
        if isinstance(record.get("run"), dict):
            return dict(record["run"])
        run = {
            "stage": "collecting",
            "pm_invocation": pm_invocation,
            "caller_session_id": caller_session_id,
            "started_at": _now() if now is None else now,
        }
        record["run"] = run
        atomic_record.write_json_atomic(path, record)
        return dict(run)


def _ready(status: dict, when: float) -> bool:
    phases = status.get("phases") or {}
    if all(not (phases.get(p) or {}).get("missing") for p in roll_call.PHASES):
        return True
    return all(when >= (phases.get(p) or {}).get("deadline", float("inf")) for p in roll_call.PHASES)


def _view(record: dict, status: dict, run: dict) -> dict:
    return {
        "ok": True,
        "roll_call_id": record.get("roll_call_id"),
        "stage": run.get("stage"),
        "pm_invocation": run.get("pm_invocation"),
        "coverage": coverage(status, record),
        "box_coverage": box_coverage(record, status),
    }


def advance(
    roll_call_id: str,
    exec_text: Optional[str] = None,
    home: Optional[Path] = None,
    now: Optional[float] = None,
    ds_dir: Optional[Path] = None,
) -> dict:
    """Move the run as far as its inputs allow and return the stage reached; never blocks or sends.

    ``collecting`` waits until every addressee replied in both phases or both phase deadlines passed,
    then assembles the document and the single rewrite brief (per-phase gaps named) and stops at
    ``rewrite_pending``, returning ``rewrite: {agent_type, brief_path, brief_text, output_path}``.
    At ``rewrite_pending`` a call with ``exec_text`` stores the rewrite, builds the package and
    reaches ``done`` (``package_path``, ``source``); without it the same brief is returned. ``done``
    returns the package again and changes nothing. Refusals: ``unknown_roll_call``,
    ``not_a_started_roll_call`` (no ``run`` on the record), ``rewrite_not_ready`` (``exec_text``
    before the brief was returned), ``empty_exec_text``.
    """
    record = roll_call.load_record(roll_call_id, home)
    if record is None:
        return {"ok": False, "reason": "unknown_roll_call"}
    run = record.get("run")
    if not isinstance(run, dict):
        return {"ok": False, "reason": "not_a_started_roll_call"}
    stage = run.get("stage")
    status = roll_call.status(roll_call_id, home)
    if exec_text is not None and (not isinstance(exec_text, str) or not exec_text.strip()):
        return {"ok": False, "reason": "empty_exec_text", "stage": stage}
    if exec_text is not None and stage != "rewrite_pending" and stage != "done":
        return {"ok": False, "reason": "rewrite_not_ready", "stage": stage}
    if stage == "done":
        return _done_view(record, status, run, home)
    if stage in ("collecting", "assembled"):
        when = _now() if now is None else now
        if stage == "collecting" and not _ready(status, when):
            return _view(record, status, run) | {"waiting": True}
        document = roll_call_document.write_document(roll_call_id, home)
        _update_run(roll_call_id, home, stage="assembled", document_path=str(document))
        brief, _text = _write_brief(roll_call_id, status, home)
        run = _update_run(roll_call_id, home, stage="rewrite_pending", brief_path=str(brief)) or run
        return _pending_view(record, status, run, home)
    if exec_text is None:
        return _pending_view(record, status, run, home)
    roll_call_document.store_exec_rewrite(roll_call_id, exec_text, home)
    index = roll_call_package.build_package(roll_call_id, home, ds_dir)
    run = _update_run(roll_call_id, home, stage="done", package_path=str(index)) or run
    return _done_view(record, status, run, home)


def _pending_view(record: dict, status: dict, run: dict, home: Optional[Path]) -> dict:
    rc_id = record["roll_call_id"]
    brief = Path(run.get("brief_path") or roll_call_document.rewrite_brief_path(rc_id, home))
    return _view(record, status, run) | {
        "document_path": run.get("document_path"),
        "rewrite": {
            "agent_type": roll_call_document.REWRITE_AGENT_TYPE,
            "brief_path": str(brief),
            "brief_text": brief.read_text(encoding="utf-8"),
            "output_path": str(roll_call_document.exec_path(rc_id, home)),
        },
    }


def _done_view(record: dict, status: dict, run: dict, home: Optional[Path]) -> dict:
    rc_id = record["roll_call_id"]
    index = Path(run["package_path"])
    return _view(record, status, run) | {
        "package_path": str(index),
        "exec_path": str(roll_call_document.exec_path(rc_id, home)),
        "source": {
            "record": str(index.parent / "source" / "record.json"),
            "receipts": str(index.parent / "source" / "receipts.json"),
        },
    }
