"""
coordinator_core.group_em.slot_grant -- the live Group EM's memory-slot grant: record, issue,
revoke, and the fail-closed reader a run's wait consults before a step over the slot threshold.

Record: ``<settings-home>/state/group-em/slot-grants/<issuer_sid>/<grantee_sid>.<run>.json`` -- under
the ISSUER's key, beside the suite grants. Agent-Klabauter-owned.

NEGATIVE SPEC:

  - The issuer is the CALLING session (``core.resolve_session_id``), never an argument. Issue
    refuses unless that sid is the verified, live box holder (``nomination.box_holder``).
  - The reader names the grant path under the CURRENT verified live holder's key and that grant's
    receipt path. No glob, no scan, no spawn. A displaced or departed holder's grants stop
    authorizing with no revocation sweep, receipt or not.
  - ``slot_id`` is echoed on the holder's START line (``admission_post.post``) as an audit field the
    Group EM reads from the admission ledger; no in-process reader compares it to the grant.
    Receipts of expired grants are swept on the grantee's next issue.
  - A receipt (``slot-receipts/<grantee>/<slot_id>.json``) is written only by the grantee's own
    session on its first read, first write wins. An observer never plants one.
  - Fail closed: any error, malformed record, or unresolvable sid reads UNGRANTED. ``check`` never
    raises.
  - ``expires_at - issued_at`` above ``TTL_CEILING_MINUTES`` reads UNGRANTED.
  - The record authorizes one run's declared-peak step only; it never raises a budget or cap.
  - A grant is keyed (grantee, run) and is not consumed by use: steps sharing a run label share it.
  - A test slot (``test_slot`` true) whose ``headless`` is not True and whose ``render_reason``
    is empty is refused (``RENDER_REASON_REQUIRED``) and writes nothing. Other slots keep today's defaults.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from pathlib import Path
from typing import Optional

from coordinator_core._settings_home import settings_home
from coordinator_core.atomic_replace import atomic_write_bytes
from coordinator_core.group_em import box_registry, nomination
from coordinator_core.group_em.admission_post import valid_peak_mb
from coordinator_core.group_em.suite_grant import (
    GRANTEE_NOT_LIVE,
    GRANTEE_UNRESOLVED,
    GROUP_EM_NOT_LIVE,
    ISSUER_UNRESOLVED,
    NOT_GROUP_EM,
    NOTE_EMPTY,
    TTL_OUT_OF_RANGE,
    IssueResult,
    _box_ok,
    _iso,
    _parse_iso,
    _resolve_grantee,
    _safe_sid,
)
from coordinator_core.session import core
from coordinator_core.session.liveness import session_live

SCHEMA_VERSION = 1
KIND = "group-em-slot-grant"
TTL_DEFAULT_MINUTES = 60
TTL_CEILING_MINUTES = 240
#: Seconds after the grantee's first observation of a grant during which its slot may still start.
START_WINDOW_S = 900
RECEIPT_KIND = "group-em-slot-receipt"

VACANT_SEAT = "vacant_seat"

RUN_INVALID = "RUN_INVALID"
PEAK_INVALID = "PEAK_INVALID"
RENDER_REASON_REQUIRED = "render_reason required for a rendering test slot"

#: Generator-provenance declaration: records live under the operator home, never in this repo.
GENERATES = []


def _grants_dir(directory: Optional[Path]) -> Path:
    base = directory if directory is not None else settings_home() / "state" / "group-em"
    return base / "slot-grants"


def _grant_path(issuer_sid: str, grantee_sid: str, run: str, directory: Optional[Path]) -> Path:
    return _grants_dir(directory) / issuer_sid / f"{grantee_sid}.{run}.json"


def _receipt_path(grantee_sid: str, slot_id: str, directory: Optional[Path]) -> Path:
    return _grants_dir(directory).parent / "slot-receipts" / grantee_sid / f"{slot_id}.json"


def _drop_receipt(record: object, directory: Optional[Path]) -> None:
    """Best-effort unlink of the receipt belonging to ``record``'s slot id."""
    try:
        if isinstance(record, dict) and _safe_sid(record.get("slot_id")) and _safe_sid(record.get("grantee_session_id")):
            _receipt_path(record["grantee_session_id"], record["slot_id"], directory).unlink()
    except Exception:
        pass


def _sweep_receipts(grantee_sid: str, current: float, directory: Optional[Path]) -> None:
    """Best-effort unlink of ``grantee_sid``'s receipts no grant can still honor (received more than
    ``TTL_CEILING_MINUTES * 60 + START_WINDOW_S`` ago, or unreadable). Never raises."""
    try:
        folder = _receipt_path(grantee_sid, "x", directory).parent
        for path in folder.glob("*.json"):
            try:
                received = _parse_iso(json.loads(path.read_text(encoding="utf-8")).get("received_at"))
            except Exception:
                received = None
            if received is None or current > received + TTL_CEILING_MINUTES * 60 + START_WINDOW_S:
                path.unlink(missing_ok=True)
    except Exception:
        pass


def _record_receipt(grantee_sid: str, slot_id: str, current: float, directory: Optional[Path]) -> None:
    """Write the grantee's first-observation receipt once (O_EXCL; an existing file wins). Never raises."""
    path = _receipt_path(grantee_sid, slot_id, directory)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema_version": SCHEMA_VERSION,
            "kind": RECEIPT_KIND,
            "slot_id": slot_id,
            "grantee_session_id": grantee_sid,
            "received_at": _iso(current),
        }
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    except Exception:
        return
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write((json.dumps(payload, indent=2) + "\n").encode("utf-8"))
    except Exception:
        try:
            path.unlink()
        except OSError:
            pass


def _read_receipt(grantee_sid: str, slot_id: str, directory: Optional[Path]) -> tuple[bool, Optional[float]]:
    """``(valid, received_at)``: ``(True, None)`` when no receipt exists, ``(False, None)`` when malformed."""
    try:
        data = json.loads(_receipt_path(grantee_sid, slot_id, directory).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return True, None
    except (OSError, ValueError):
        return False, None
    if not (
        isinstance(data, dict)
        and data.get("schema_version") == SCHEMA_VERSION
        and data.get("kind") == RECEIPT_KIND
        and data.get("slot_id") == slot_id
        and data.get("grantee_session_id") == grantee_sid
    ):
        return False, None
    received = _parse_iso(data.get("received_at"))
    return (received is not None), received


def _clean_render_reason(value: object) -> Optional[str]:
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text or None


def issue_slot_grant(
    grantee: str,
    run: str,
    declared_peak_mb: float,
    note: str,
    *,
    ttl_minutes: int = TTL_DEFAULT_MINUTES,
    directory: Optional[Path] = None,
    now: Optional[float] = None,
    test_slot: bool = False,
    headless: Optional[bool] = None,
    render_reason: Optional[str] = None,
) -> IssueResult:
    """Write the calling live verified box holder's slot grant for ``run`` to ``grantee`` (a
    session id, or a registry name resolving to exactly one session). Reissuing overwrites.

    A test slot whose ``headless`` is not True needs a non-empty ``render_reason``; that refusal
    writes nothing and does not depend on the caller being the box holder.
    """
    reason_text = _clean_render_reason(render_reason)
    if test_slot and headless is not True and reason_text is None:
        return IssueResult(False, RENDER_REASON_REQUIRED, None)
    recorded_headless = headless if type(headless) is bool else None
    sid = core.resolve_session_id()
    if not _safe_sid(sid):
        return IssueResult(False, ISSUER_UNRESOLVED, None)
    holder = nomination.box_holder(directory, now)
    if holder is None or str(holder.get("session_id") or "") != sid:
        return IssueResult(False, NOT_GROUP_EM, None)
    if not holder.get("live"):
        return IssueResult(False, GROUP_EM_NOT_LIVE, None)
    if not isinstance(note, str) or not note.strip():
        return IssueResult(False, NOTE_EMPTY, None)
    if not _safe_sid(run):
        return IssueResult(False, RUN_INVALID, None)
    peak = valid_peak_mb(declared_peak_mb)
    if peak is None:
        return IssueResult(False, PEAK_INVALID, None)
    if (
        isinstance(ttl_minutes, bool)
        or not isinstance(ttl_minutes, int)
        or not 1 <= ttl_minutes <= TTL_CEILING_MINUTES
    ):
        return IssueResult(False, TTL_OUT_OF_RANGE, None)
    grantee_sid, row = _resolve_grantee(grantee)
    if not _safe_sid(grantee_sid):
        return IssueResult(False, GRANTEE_UNRESOLVED, None)
    if not session_live(grantee_sid):
        return IssueResult(False, GRANTEE_NOT_LIVE, None)
    issued = time.time() if now is None else now
    record = {
        "schema_version": SCHEMA_VERSION,
        "kind": KIND,
        "issuer_session_id": sid,
        "issuer_name": nomination._holder_name(holder),
        "grantee_session_id": grantee_sid,
        "grantee_name": row.name if row is not None else "",
        "run": run,
        "slot_id": uuid.uuid4().hex,
        "declared_peak_mb": peak,
        "box_id": box_registry.local_box_id(),
        "issued_at": _iso(issued),
        "expires_at": _iso(issued + ttl_minutes * 60),
        "note": note.strip(),
        "test_slot": bool(test_slot),
        "headless": recorded_headless,
        "render_reason": reason_text,
    }
    target = _grant_path(sid, grantee_sid, run, directory)
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        previous = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        previous = None
    atomic_write_bytes(target, (json.dumps(record, indent=2) + "\n").encode("utf-8"))
    _drop_receipt(previous, directory)
    _sweep_receipts(grantee_sid, issued, directory)
    return IssueResult(True, "issued", record)


def revoke_slot_grant(grantee: str, run: str, *, directory: Optional[Path] = None) -> IssueResult:
    """Remove the calling session's own grant of ``run`` to ``grantee``; idempotent."""
    sid = core.resolve_session_id()
    if not _safe_sid(sid):
        return IssueResult(False, ISSUER_UNRESOLVED, None)
    grantee_sid, _row = _resolve_grantee(grantee)
    if grantee_sid is None and _safe_sid(grantee):
        grantee_sid = grantee
    if not _safe_sid(grantee_sid):
        return IssueResult(False, GRANTEE_UNRESOLVED, None)
    if not _safe_sid(run):
        return IssueResult(False, RUN_INVALID, None)
    path = _grant_path(sid, grantee_sid, run, directory)
    try:
        previous = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        previous = None
    try:
        path.unlink()
    except FileNotFoundError:
        return IssueResult(True, "absent", None)
    _drop_receipt(previous, directory)
    return IssueResult(True, "revoked", None)


def check_slot_grant(
    session_id: str,
    run: str,
    directory: Optional[Path] = None,
    now: Optional[float] = None,
    peak_mb: Optional[float] = None,
) -> tuple[bool, Optional[dict]]:
    """``(granted, record)``: does the current live verified box holder's grant name ``session_id``
    for ``run``? ``record`` is the parsed grant whenever one was read, granted or not. With
    ``peak_mb`` given the grant's ``declared_peak_mb`` must cover it. A grant with a ``slot_id`` stays
    valid until ``max(expires_at, received_at + START_WINDOW_S)``, ``received_at`` being the grantee's
    first read (first read within ``TTL_CEILING_MINUTES`` of issue); a grant without one keeps the
    nominal window. Only the grantee's own session writes the receipt. Never raises."""
    try:
        if not _safe_sid(session_id) or not _safe_sid(run):
            return False, None
        holder = nomination.box_holder(directory, now)
        if holder is None or not holder.get("live"):
            return False, None
        holder_sid = str(holder.get("session_id") or "")
        if not _safe_sid(holder_sid):
            return False, None
        try:
            record = json.loads(_grant_path(holder_sid, session_id, run, directory).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False, None
        if not isinstance(record, dict):
            return False, None
        current = time.time() if now is None else now
        issued, expires = _parse_iso(record.get("issued_at")), _parse_iso(record.get("expires_at"))
        ceiling_s = TTL_CEILING_MINUTES * 60
        slot_id = record.get("slot_id")
        window_ok = issued is not None and expires is not None and issued <= current < expires
        if slot_id is not None and issued is not None and expires is not None:
            if not _safe_sid(slot_id) or not (issued <= current < issued + ceiling_s):
                window_ok = False
            else:
                if core.resolve_session_id() == session_id:
                    _record_receipt(session_id, slot_id, current, directory)
                receipt_ok, received = _read_receipt(session_id, slot_id, directory)
                if not receipt_ok:
                    window_ok = False
                elif received is None:
                    window_ok = issued <= current < expires
                else:
                    effective = max(expires, received + START_WINDOW_S)
                    window_ok = (
                        issued <= received < issued + ceiling_s
                        and received <= current < effective
                        and effective - received <= ceiling_s
                    )
        ok = (
            record.get("schema_version") == SCHEMA_VERSION
            and record.get("kind") == KIND
            and record.get("issuer_session_id") == holder_sid
            and record.get("grantee_session_id") == session_id
            and record.get("run") == run
            and _box_ok(record)
            and valid_peak_mb(record.get("declared_peak_mb")) is not None
            and (peak_mb is None or record["declared_peak_mb"] >= peak_mb)
            and window_ok
            and expires - issued <= ceiling_s
            and session_live(session_id)
        )
        return bool(ok), record
    except Exception:
        return False, None


def seat_vacant(directory: Optional[Path] = None, now: Optional[float] = None) -> bool:
    """True when no live Group EM holds the seat on this box or the fleet. A fault reads False."""
    try:
        return nomination.fleet_holder(directory, now) is None
    except Exception:
        return False


def check_admission(
    session_id: str,
    run: str,
    directory: Optional[Path] = None,
    now: Optional[float] = None,
    peak_mb: Optional[float] = None,
) -> tuple[bool, str, Optional[dict]]:
    """``(admitted, basis, record)``: may independent work start without waiting on a grant?

    ``basis`` is ``grant`` (``check_slot_grant`` granted), ``vacant_seat`` (no live Group EM exists
    to issue one, so the caller's measured headroom alone governs; ``record`` None) or ``ungranted``.
    A live holder with no grant for this run is ``ungranted``: contention still waits. Never raises.
    Never changes ``check_slot_grant``, which stays the only authority a grant record carries."""
    granted, record = check_slot_grant(session_id, run, directory, now, peak_mb)
    if granted:
        return True, "grant", record
    try:
        if _safe_sid(session_id) and _safe_sid(run) and seat_vacant(directory, now):
            return True, VACANT_SEAT, None
    except Exception:
        pass
    return False, "ungranted", record


def own_admission_selector(session_id: str, run: str, peak_mb: float) -> dict:
    """Validate the exact caller/run credit against the real local Group EM store.

    Called inside the admission ledger lock. A copied admission channel must not
    redirect holder or grant verification into a copied settings tree.
    """
    peak = valid_peak_mb(peak_mb)
    if peak is None or peak <= 0:
        raise ValueError("admission peak must be positive and finite")
    granted, record = check_slot_grant(session_id, run, peak_mb=peak)
    if not granted or record is None:
        raise ValueError("own reservation credit requires a live matching Group EM slot grant covering the peak")
    return {"kind": "own-grant", "session_id": session_id, "run": run, "grant": record}


def parent_pool_admission_selector(session_id: str, run: str, parent_run: str, peak_mb: float) -> dict:
    """Explicit selection uses native lineage and the parent's registered pool, never ambient parent env."""
    peak = valid_peak_mb(peak_mb)
    if not _safe_sid(run) or not _safe_sid(parent_run) or peak is None or peak <= 0:
        raise ValueError("parent pool selection requires safe run names and a positive finite peak")
    parent = box_registry.admission_parent(session_id)
    parent_sid = parent["session_id"]

    def validate_parent_peak(registered_peak_mb) -> None:
        from coordinator_core.group_em.slot_wait import SLOT_THRESHOLD_MB

        if registered_peak_mb > SLOT_THRESHOLD_MB and not check_slot_grant(
            parent_sid, parent_run, peak_mb=registered_peak_mb
        )[0]:
            raise ValueError("parent pool requires a current live Group EM grant covering its registered peak")

    return {"kind": "parent-pool", "session_id": session_id, "run": run,
            "pool_session_id": parent_sid, "pool_run": parent_run,
            "validate_parent_peak": validate_parent_peak}
