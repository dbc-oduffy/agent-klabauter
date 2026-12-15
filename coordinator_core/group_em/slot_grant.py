"""
coordinator_core.group_em.slot_grant -- the live Group EM's memory-slot grant: record, issue,
revoke, and the fail-closed reader a run's wait consults before a step over the slot threshold.

Record: ``<settings-home>/state/group-em/slot-grants/<issuer_sid>/<grantee_sid>.<run>.json`` -- under
the ISSUER's key, beside the suite grants. Agent-Klabauter-owned.

NEGATIVE SPEC:

  - The issuer is the CALLING session (``core.resolve_session_id``), never an argument. Issue
    refuses unless that sid is the verified, live box holder (``nomination.box_holder``).
  - The reader names the grant path under the CURRENT verified live holder's key and that grant's
    receipt path: one exact-path read, then a holder-directory scan only on exact miss. No spawn.
    A displaced or departed holder's grants stop
    authorizing with no revocation sweep, receipt or not.
  - ``slot_id`` is echoed on the holder's START line (``admission_post.post``) as an audit field the
    Group EM reads from the admission ledger; no in-process reader compares it to the grant.
    Receipts of expired grants are swept on the grantee's next issue.
  - A receipt (``slot-receipts/<grantee>/<slot_id>.json``) is written only by the grantee's own
    session on its first read, first write wins. An observer never plants one.
  - Fail closed: any error, malformed record, or unresolvable sid reads UNGRANTED. ``check`` never
    raises.
  - ``expires_at - issued_at`` above ``TTL_CEILING_MINUTES`` reads UNGRANTED, unless the grant is
    receipted and its grantee is live (below).
  - Liveness, not a clock, ends a receipted grant whose run is alive: while the grantee (or the
    asking session) is ``session_live``, ``expires_at``, the ceiling, the receipt START window and
    the receipt sweep do not bind it. A dead grantee, a non-live holder or a malformed record still
    reads UNGRANTED; an unreceipted grant keeps the nominal window and no receipt is ever written
    past the ceiling. This closes the gipsy ``bad_envelope`` class (a grant expiring under a live run
    and the launch refused for it) and keeps admission and ``box_memory_host._grant_holdings`` in
    agreement, so a granted run is never uncounted: the phantom-reservation class inverted.
  - An existing (grantee, run) grant is amended in place (``amend_slot_grant``, or ``issue`` over it):
    ``slot_id``, ``issued_at`` and the receipt survive. Only a lapsed, unreceipted grant is minted anew.
  - ``run_prefix`` / ``run_set`` on a record widen only which launch keys ``run`` it admits (a
    uuid-suffixed broker key under a stable grant); the lookup scans the holder's directory only on an
    exact miss, and peak, box, issuer and liveness checks are unchanged.
  - The record authorizes one run's declared-peak step only; it never raises a budget or cap.
  - A grant is keyed (grantee, run) and is not consumed by use: steps sharing a run label share it.
  - A grant for another box (``box_id`` kw) is admitted against that box's registered ``ram_mb`` and
    written only into that box's store, stamped ``box_id`` target + ``issued_on_box`` issuer. The reader
    honours such a record only when ``box_id`` is this box, ``issued_on_box`` is not, and its issuer is
    the fleet Group EM; a record naming another box never passes ``_box_ok`` on the local-holder path.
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
#: Unsigned capacity admission a vacant seat records (no grant, no signature, no issuer).
CAPACITY_KIND = "group-em-capacity-admission"
CAPACITY_WAIT_KIND = "group-em-capacity-wait"
CAPACITY_DIR = "capacity-admissions"
#: Peak a vacant-seat check assumes when the caller names none.
VACANT_DEFAULT_PEAK_MB = 4096
#: A capacity admission is re-served for this long; an unadmitted waiter's place lapses after the wait TTL.
CAPACITY_TTL_S = TTL_DEFAULT_MINUTES * 60
CAPACITY_WAIT_TTL_S = 900

RUN_INVALID = "RUN_INVALID"
PEAK_INVALID = "PEAK_INVALID"
VRAM_INVALID = "VRAM_INVALID"
RENDER_REASON_REQUIRED = "render_reason required for a rendering test slot"
UNKNOWN_BOX = "UNKNOWN_BOX"
BOX_SPECS_UNKNOWN = "BOX_SPECS_UNKNOWN"
DOES_NOT_FIT_BOX = "DOES_NOT_FIT_BOX"
BOX_ROOT_UNREACHABLE = "BOX_ROOT_UNREACHABLE"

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
    ``TTL_CEILING_MINUTES * 60 + START_WINDOW_S`` ago, or unreadable). A live grantee's receipts are
    never swept: its run may outlive the ceiling. Never raises."""
    try:
        if session_live(grantee_sid):
            return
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


def valid_vram_mb(value: object) -> Optional[float]:
    """``value`` as a positive finite float of VRAM MB under the ``valid_peak_mb`` bound, else None."""
    vram = valid_peak_mb(value)
    return vram if vram is not None and vram > 0 else None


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
    box_id: Optional[str] = None,
    run_prefix: Optional[str] = None,
    run_set: Optional[list] = None,
    declared_vram_mb: Optional[float] = None,
) -> IssueResult:
    """Write the calling live verified box holder's slot grant for ``run`` to ``grantee`` (a
    session id, or a registry name resolving to exactly one session). Issuing over a still-usable
    (grantee, run) grant amends it in place (same ``slot_id``, ``issued_at`` and receipt; reason
    ``"amended"``); only an absent or lapsed unreceipted grant is minted anew.

    ``run_prefix`` / ``run_set`` additionally admit a launch key ``run`` that starts with the prefix
    or is in the set (``RUN_INVALID`` on an unsafe value).

    A test slot whose ``headless`` is not True needs a non-empty ``render_reason``; that refusal
    writes nothing and does not depend on the caller being the box holder.

    ``box_id`` names another registered box: the grant is admitted against that box's registered
    ``ram_mb`` and written into that box's own store (``UNKNOWN_BOX`` / ``BOX_SPECS_UNKNOWN`` /
    ``DOES_NOT_FIT_BOX`` / ``BOX_ROOT_UNREACHABLE`` refuse and write nothing). ``None`` or this box
    is the local grant.

    ``declared_vram_mb`` (optional, positive) is stored on the record as the granted VRAM figure
    (``VRAM_INVALID`` when not a positive number); an amend-over-issue without it keeps the old one.
    """
    reason_text = _clean_render_reason(render_reason)
    if test_slot and headless is not True and reason_text is None:
        return IssueResult(False, RENDER_REASON_REQUIRED, None)
    recorded_headless = headless if type(headless) is bool else None
    remote_row: Optional[dict] = None
    if box_id is not None and not box_registry.same_box(box_id, box_registry.local_box_id()):
        remote_row = next(
            (b for b in box_registry.read_boxes(directory) if box_registry.same_box(b.get("box_id"), box_id)), None
        )
        if remote_row is None:
            return IssueResult(False, f"{UNKNOWN_BOX}: {box_id}", None)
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
    vram = None
    if declared_vram_mb is not None:
        vram = valid_vram_mb(declared_vram_mb)
        if vram is None:
            return IssueResult(False, VRAM_INVALID, None)
    if (
        isinstance(ttl_minutes, bool)
        or not isinstance(ttl_minutes, int)
        or not 1 <= ttl_minutes <= TTL_CEILING_MINUTES
    ):
        return IssueResult(False, TTL_OUT_OF_RANGE, None)
    run_match = _clean_run_match(run_prefix, run_set)
    if run_match is None:
        return IssueResult(False, RUN_INVALID, None)
    store = directory
    if remote_row is not None:
        target_id = remote_row["box_id"]
        ram = remote_row["capability"].get("ram_mb")
        if isinstance(ram, bool) or not isinstance(ram, (int, float)) or not ram > 0 or ram != ram:
            return IssueResult(False, f"{BOX_SPECS_UNKNOWN}: {target_id}", None)
        if peak > ram:
            return IssueResult(False, f"{DOES_NOT_FIT_BOX}: {target_id}", None)
        root = box_registry.box_root(target_id, directory)
        store = root / "state" / "group-em" if root is not None else None
        if store is None or not store.is_dir():
            return IssueResult(False, f"{BOX_ROOT_UNREACHABLE}: {target_id}", None)
        grantee_sid, row = _resolve_grantee(grantee)
        if grantee_sid is None and _safe_sid(grantee):
            grantee_sid = grantee
        if not _safe_sid(grantee_sid):
            return IssueResult(False, GRANTEE_UNRESOLVED, None)
    else:
        grantee_sid, row = _resolve_grantee(grantee)
        if not _safe_sid(grantee_sid):
            return IssueResult(False, GRANTEE_UNRESOLVED, None)
        if not session_live(grantee_sid):
            return IssueResult(False, GRANTEE_NOT_LIVE, None)
    issued = time.time() if now is None else now
    target = _grant_path(sid, grantee_sid, run, store)
    previous = _read_grant(target)
    if _amendable(previous, sid, grantee_sid, run, store, issued):
        updates = {
            "note": note.strip(),
            "declared_peak_mb": peak,
            "expires_at": _iso(_parse_iso(previous["issued_at"]) + ttl_minutes * 60),
            "test_slot": bool(test_slot),
            "headless": recorded_headless,
            "render_reason": reason_text,
            **run_match,
        }
        if vram is not None:
            updates["declared_vram_mb"] = vram
        return _write_amended(target, previous, updates, issued)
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
        "box_id": remote_row["box_id"] if remote_row is not None else box_registry.local_box_id(),
        "issued_at": _iso(issued),
        "expires_at": _iso(issued + ttl_minutes * 60),
        "note": note.strip(),
        "test_slot": bool(test_slot),
        "headless": recorded_headless,
        "render_reason": reason_text,
        **run_match,
    }
    if vram is not None:
        record["declared_vram_mb"] = vram
    if remote_row is not None:
        record["issued_on_box"] = box_registry.local_box_id()
    target.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_bytes(target, (json.dumps(record, indent=2) + "\n").encode("utf-8"))
    _drop_receipt(previous, store)
    _sweep_receipts(grantee_sid, issued, store)
    return IssueResult(True, "issued", record)


def _clean_run_match(run_prefix: object, run_set: object) -> Optional[dict]:
    """The ``run_prefix`` / ``run_set`` record fields to write (an empty value clears), or None when
    either is not made of safe run-label characters."""
    out: dict = {}
    if run_prefix is not None:
        if not isinstance(run_prefix, str) or (run_prefix and not _safe_sid(run_prefix)):
            return None
        out["run_prefix"] = run_prefix or None
    if run_set is not None:
        if not isinstance(run_set, (list, tuple)) or not all(_safe_sid(r) for r in run_set):
            return None
        out["run_set"] = sorted(set(run_set)) or None
    return out


def _read_grant(path: Path) -> Optional[dict]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _amendable(
    previous: Optional[dict], issuer_sid: str, grantee_sid: str, run: str, store: Optional[Path], current: float
) -> bool:
    """True when ``previous`` is this issuer's well-formed grant of ``run`` to ``grantee_sid`` that is
    still usable: inside the ceiling from issue, or already receipted."""
    if (
        previous is None
        or previous.get("schema_version") != SCHEMA_VERSION
        or previous.get("kind") != KIND
        or previous.get("issuer_session_id") != issuer_sid
        or previous.get("grantee_session_id") != grantee_sid
        or previous.get("run") != run
        or not _safe_sid(previous.get("slot_id"))
    ):
        return False
    issued = _parse_iso(previous.get("issued_at"))
    if issued is None or _parse_iso(previous.get("expires_at")) is None:
        return False
    if current < issued + TTL_CEILING_MINUTES * 60:
        return True
    return _read_receipt(grantee_sid, previous["slot_id"], store)[1] is not None


def _write_amended(target: Path, previous: dict, updates: dict, current: float) -> IssueResult:
    """Rewrite ``target`` as ``previous`` plus ``updates`` (a None value drops its key), stamping
    ``amended_at``; ``slot_id``, ``issued_at`` and the receipt are untouched."""
    record = {**previous, **updates, "amended_at": _iso(current)}
    for key, value in updates.items():
        if value is None and key in ("run_prefix", "run_set"):
            record.pop(key, None)
    atomic_write_bytes(target, (json.dumps(record, indent=2) + "\n").encode("utf-8"))
    return IssueResult(True, "amended", record)


def amend_slot_grant(
    grantee: str,
    run: str,
    *,
    note: Optional[str] = None,
    ttl_minutes: Optional[int] = None,
    declared_peak_mb: Optional[float] = None,
    run_prefix: Optional[str] = None,
    run_set: Optional[list] = None,
    directory: Optional[Path] = None,
    now: Optional[float] = None,
    box_id: Optional[str] = None,
    declared_vram_mb: Optional[float] = None,
) -> IssueResult:
    """Change the calling live box holder's existing grant of ``run`` to ``grantee`` in place: only the
    named fields change (``declared_vram_mb`` included; ``VRAM_INVALID`` unless positive); ``slot_id``,
    ``issued_at`` and the receipt survive. ``ttl_minutes`` re-expires
    the grant ``ttl_minutes`` after its original ``issued_at``. Same refusals as ``issue_slot_grant``;
    no grant to amend is ``ok False`` reason ``"absent"`` (nothing written). ``box_id`` names the box
    whose store holds a grant issued for another box."""
    sid = core.resolve_session_id()
    if not _safe_sid(sid):
        return IssueResult(False, ISSUER_UNRESOLVED, None)
    holder = nomination.box_holder(directory, now)
    if holder is None or str(holder.get("session_id") or "") != sid:
        return IssueResult(False, NOT_GROUP_EM, None)
    if not holder.get("live"):
        return IssueResult(False, GROUP_EM_NOT_LIVE, None)
    if note is not None and (not isinstance(note, str) or not note.strip()):
        return IssueResult(False, NOTE_EMPTY, None)
    if not _safe_sid(run):
        return IssueResult(False, RUN_INVALID, None)
    peak = None
    if declared_peak_mb is not None:
        peak = valid_peak_mb(declared_peak_mb)
        if peak is None:
            return IssueResult(False, PEAK_INVALID, None)
    vram = None
    if declared_vram_mb is not None:
        vram = valid_vram_mb(declared_vram_mb)
        if vram is None:
            return IssueResult(False, VRAM_INVALID, None)
    if ttl_minutes is not None and (
        isinstance(ttl_minutes, bool) or not isinstance(ttl_minutes, int) or not 1 <= ttl_minutes <= TTL_CEILING_MINUTES
    ):
        return IssueResult(False, TTL_OUT_OF_RANGE, None)
    run_match = _clean_run_match(run_prefix, run_set)
    if run_match is None:
        return IssueResult(False, RUN_INVALID, None)
    store = directory
    if box_id is not None and not box_registry.same_box(box_id, box_registry.local_box_id()):
        remote_row = next(
            (b for b in box_registry.read_boxes(directory) if box_registry.same_box(b.get("box_id"), box_id)), None
        )
        if remote_row is None:
            return IssueResult(False, f"{UNKNOWN_BOX}: {box_id}", None)
        root = box_registry.box_root(remote_row["box_id"], directory)
        store = root / "state" / "group-em" if root is not None else None
        if store is None or not store.is_dir():
            return IssueResult(False, f"{BOX_ROOT_UNREACHABLE}: {remote_row['box_id']}", None)
        ram = remote_row["capability"].get("ram_mb")
        if peak is not None and (
            isinstance(ram, bool) or not isinstance(ram, (int, float)) or not ram > 0 or peak > ram
        ):
            return IssueResult(False, f"{DOES_NOT_FIT_BOX}: {remote_row['box_id']}", None)
    grantee_sid, _row = _resolve_grantee(grantee)
    if grantee_sid is None and _safe_sid(grantee):
        grantee_sid = grantee
    if not _safe_sid(grantee_sid):
        return IssueResult(False, GRANTEE_UNRESOLVED, None)
    current = time.time() if now is None else now
    target = _grant_path(sid, grantee_sid, run, store)
    previous = _read_grant(target)
    if not _amendable(previous, sid, grantee_sid, run, store, current):
        return IssueResult(False, "absent", None)
    updates: dict = dict(run_match)
    if note is not None:
        updates["note"] = note.strip()
    if peak is not None:
        updates["declared_peak_mb"] = peak
    if vram is not None:
        updates["declared_vram_mb"] = vram
    if ttl_minutes is not None:
        new_expiry = _parse_iso(previous["issued_at"]) + ttl_minutes * 60
        if new_expiry <= current:
            return IssueResult(False, TTL_OUT_OF_RANGE, None)
        updates["expires_at"] = _iso(new_expiry)
    return _write_amended(target, previous, updates, current)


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
    """``(granted, record)``: does the current live verified box holder hold a grant for ``run`` that
    admits ``session_id``? A grant naming ``session_id`` is preferred; otherwise the newest grant for
    the run under the holder is used and its own grantee is the one judged live and receipted.
    ``record`` is the parsed grant whenever one was read, granted or not. With
    ``peak_mb`` given the grant's ``declared_peak_mb`` must cover it. A grant with a ``slot_id`` stays
    valid until ``max(expires_at, received_at + START_WINDOW_S)``, ``received_at`` being the grantee's
    first read (first read within ``TTL_CEILING_MINUTES`` of issue); a grant without one keeps the
    nominal window. Only the grantee's own session writes the receipt. Never raises.

    When the local holder path finds no record (or there is no live local holder), a grant issued by the
    fleet Group EM on another box for this box (``box_id`` this box, ``issued_on_box`` another) is judged
    under the fleet holder's key by the same conjunction."""
    try:
        if not _safe_sid(session_id) or not _safe_sid(run):
            return False, None
        holder = nomination.box_holder(directory, now)
        holder_sid = ""
        if holder is not None and holder.get("live"):
            holder_sid = str(holder.get("session_id") or "")
            if not _safe_sid(holder_sid):
                return False, None
            result = _judge_grant(holder_sid, session_id, run, directory, now, peak_mb, False)
            if result[1] is not None:
                return result
        fleet = nomination.fleet_holder(directory, now)
        fleet_sid = str((fleet or {}).get("session_id") or "")
        if not _safe_sid(fleet_sid) or fleet_sid == holder_sid:
            return False, None
        return _judge_grant(fleet_sid, session_id, run, directory, now, peak_mb, True)
    except Exception:
        return False, None


def _judge_grant(
    holder_sid: str,
    session_id: str,
    run: str,
    directory: Optional[Path],
    now: Optional[float],
    peak_mb: Optional[float],
    issued_elsewhere: bool,
) -> tuple[bool, Optional[dict]]:
    """``check_slot_grant``'s record read and conjunction under ``holder_sid``'s key. With
    ``issued_elsewhere`` the record must stamp this box as its target and another as its issuer box."""
    try:
        # invariant: PM 2026-12-14 "this is a stupid system, it is overly harsh and hardened": the run is the
        # booking, so a wrapper session other than the grantee is admitted under the run's live grant.
        grantee = session_id
        path = _grant_path(holder_sid, session_id, run, directory)
        record = None
        if path.is_file():
            record = _read_grant(path)
        else:
            matches = sorted(path.parent.glob(f"*.{run}.json"), key=lambda q: q.stat().st_mtime, reverse=True)
            if matches:
                path = matches[0]
                grantee = path.name[: -len(f".{run}.json")]
                if not _safe_sid(grantee):
                    return False, None
                record = _read_grant(path)
            else:
                found = _scan_run_match(path.parent, session_id, run)
                if found is None:
                    return False, None
                path, record = found
                grantee = str(record.get("grantee_session_id"))
                if not _safe_sid(grantee) or not path.name.startswith(f"{grantee}."):
                    return False, None
        if record is None:
            return False, None
        current = time.time() if now is None else now
        issued, expires = _parse_iso(record.get("issued_at")), _parse_iso(record.get("expires_at"))
        ceiling_s = TTL_CEILING_MINUTES * 60
        slot_id = record.get("slot_id")
        live = bool(session_live(grantee) or session_live(session_id))
        receipted = False
        window_ok = issued is not None and expires is not None and issued <= current < expires
        if slot_id is not None and issued is not None and expires is not None:
            in_ceiling = issued <= current < issued + ceiling_s
            if not _safe_sid(slot_id) or not (in_ceiling or (live and issued <= current)):
                window_ok = False
            else:
                if in_ceiling and core.resolve_session_id() in (session_id, grantee):
                    _record_receipt(grantee, slot_id, current, directory)
                receipt_ok, received = _read_receipt(grantee, slot_id, directory)
                receipted = received is not None
                if not receipt_ok:
                    window_ok = False
                elif received is None:
                    window_ok = in_ceiling and current < expires
                elif live:
                    window_ok = issued <= received < issued + ceiling_s and received <= current
                else:
                    effective = max(expires, received + START_WINDOW_S)
                    window_ok = (
                        in_ceiling
                        and issued <= received < issued + ceiling_s
                        and received <= current < effective
                        and effective - received <= ceiling_s
                    )
        ok = (
            record.get("schema_version") == SCHEMA_VERSION
            and record.get("kind") == KIND
            and record.get("issuer_session_id") == holder_sid
            and record.get("grantee_session_id") == grantee
            and _record_admits_run(record, run)
            and _box_ok(record)
            and (not issued_elsewhere or _issued_elsewhere_for_here(record))
            and valid_peak_mb(record.get("declared_peak_mb")) is not None
            and (peak_mb is None or record["declared_peak_mb"] >= peak_mb)
            and window_ok
            and (expires - issued <= ceiling_s or (live and receipted))
            and live
        )
        return bool(ok), record
    except Exception:
        return False, None


def _record_admits_run(record: dict, run: str) -> bool:
    """True when the grant's ``run`` is ``run``, or ``run`` starts with its ``run_prefix`` or is in its ``run_set``."""
    if record.get("run") == run:
        return True
    prefix, members = record.get("run_prefix"), record.get("run_set")
    return (isinstance(prefix, str) and bool(prefix) and run.startswith(prefix)) or (
        isinstance(members, list) and run in members
    )


def _scan_run_match(folder: Path, session_id: str, run: str) -> Optional[tuple[Path, dict]]:
    """The holder-directory grant whose ``run_prefix`` / ``run_set`` admits ``run``: one naming
    ``session_id`` first, then the newest. Read only on an exact miss; ``None`` when none matches."""
    candidates = []
    try:
        for path in folder.glob("*.json"):
            record = _read_grant(path)
            if record is None or not (record.get("run_prefix") or record.get("run_set")):
                continue
            if _record_admits_run(record, run):
                candidates.append((record.get("grantee_session_id") == session_id, path.stat().st_mtime, path, record))
    except OSError:
        return None
    if not candidates:
        return None
    best = max(candidates, key=lambda item: (item[0], item[1]))
    return best[2], best[3]


def _issued_elsewhere_for_here(record: dict) -> bool:
    """True when ``record`` targets this (configured) box and was issued on a different one."""
    local = box_registry.local_box_id()
    issuer_box = record.get("issued_on_box")
    return (
        local != box_registry.LOCAL_BOX_ID
        and box_registry.same_box(record.get("box_id"), local)
        and isinstance(issuer_box, str)
        and bool(issuer_box)
        and not box_registry.same_box(issuer_box, local)
    )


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
    Never changes ``check_slot_grant``, which stays the only authority a grant record carries.

    On a vacant seat the caller's run is admitted on measured capacity under FIFO: ``record`` is the
    unsigned ``CAPACITY_KIND`` admission when admitted, or a ``CAPACITY_WAIT_KIND`` record naming the
    capacity or queue-position reason when not (``admitted`` False, ``basis`` still ``vacant_seat``:
    a wait, never a permanent denial)."""
    granted, record = check_slot_grant(session_id, run, directory, now, peak_mb)
    if granted:
        return True, "grant", record
    try:
        if _safe_sid(session_id) and _safe_sid(run) and seat_vacant(directory, now):
            admitted, capacity_record = _vacant_capacity_admission(session_id, run, directory, now, peak_mb)
            return admitted, VACANT_SEAT, capacity_record
    except Exception:
        pass
    return False, "ungranted", record


def _capacity_path(session_id: str, run: str, directory: Optional[Path]) -> Path:
    return _grants_dir(directory).parent / CAPACITY_DIR / f"{session_id}.{run}.json"


def _read_capacity(path: Path) -> Optional[dict]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("schema_version") == SCHEMA_VERSION else None


def _measure_capacity(peak_mb: float) -> tuple[bool, float, str]:
    """``(fits, headroom_mb, reason)``: does ``peak_mb`` fit the box's measured memory net of the admission
    ledger's reservations? Measured through the box-memory host layer ``own-grant`` admission uses. A
    reading that cannot be taken is ``(False, 0.0, reason)``: a wait, never a raise."""
    try:
        import dataclasses

        from coordinator_core.bash_guards import _heavy_command_class as hcc

        host = hcc._load_box_memory_host()
        adm_path = host.admission_file()
        status = host.read_memory_status()
        decider = getattr(host, "decision_reserved_bytes", None)
        reserved = decider(adm_path) if decider is not None else host.reserved_bytes(adm_path)
        status = dataclasses.replace(
            status, avail_phys=max(0, status.avail_phys - reserved), commit_used=status.commit_used + reserved
        )
        verdict = host.admit(int(peak_mb * 1024 ** 2), status)
        headroom_mb = status.avail_phys / 1024 ** 2
        if verdict.admit:
            return True, headroom_mb, ""
        return False, headroom_mb, (
            f"capacity: {peak_mb:.0f} MB does not fit measured headroom {headroom_mb:.0f} MB"
        )
    except Exception as exc:  # noqa: BLE001 -- degrade-never-raise
        return False, 0.0, f"capacity: memory unreadable ({type(exc).__name__})"


def _vacant_capacity_admission(
    session_id: str, run: str, directory: Optional[Path], now: Optional[float], peak_mb: Optional[float]
) -> tuple[bool, dict]:
    """``(admitted, record)`` for ``(session_id, run)`` on a vacant seat. One ticket file per waiter carries
    ``queued_at`` (first poll wins: FIFO) and ``last_seen``; a waiter is ahead when its live, unadmitted,
    unexpired ticket sorts earlier. The admitted record is the same file, unsigned, with the measured
    headroom and FIFO position, and is returned again to a re-check within ``CAPACITY_TTL_S``. Never raises."""
    current = time.time() if now is None else now
    peak = valid_peak_mb(peak_mb)
    if peak is None or peak <= 0:
        peak = float(VACANT_DEFAULT_PEAK_MB)
    path = _capacity_path(session_id, run, directory)
    existing = _read_capacity(path)
    queued_at = None
    if existing is not None:
        stamp = _parse_iso(existing.get("admitted_at") or existing.get("last_seen"))
        queued = _parse_iso(existing.get("queued_at"))
        if existing.get("admitted_at") and stamp is not None and current < stamp + CAPACITY_TTL_S:
            if valid_peak_mb(existing.get("declared_peak_mb")) is not None and existing["declared_peak_mb"] >= peak:
                return True, existing
        elif not existing.get("admitted_at") and stamp is not None and current < stamp + CAPACITY_WAIT_TTL_S:
            queued_at = queued
    if queued_at is None:
        queued_at = current
    mine = (queued_at, path.name)
    ahead = 0
    try:
        for other in path.parent.glob("*.json"):
            if other.name == path.name:
                continue
            data = _read_capacity(other)
            if data is None or data.get("admitted_at"):
                continue
            seen, queued = _parse_iso(data.get("last_seen")), _parse_iso(data.get("queued_at"))
            other_sid = other.name.split(".", 1)[0]
            if (
                seen is None or queued is None or not current < seen + CAPACITY_WAIT_TTL_S
                or (queued, other.name) >= mine or not session_live(other_sid)
            ):
                continue
            ahead += 1
    except OSError:
        pass
    record = {
        "schema_version": SCHEMA_VERSION,
        "kind": CAPACITY_WAIT_KIND,
        "session_id": session_id,
        "run": run,
        "declared_peak_mb": peak,
        "queued_at": _iso(queued_at),
        "last_seen": _iso(current),
        "fifo_position": ahead + 1,
        "box_id": box_registry.local_box_id(),
    }
    if ahead:
        record["reason"] = f"queue: {ahead} earlier vacant-seat waiter(s) ahead (position {ahead + 1})"
        admitted = False
    else:
        fits, headroom_mb, reason = _measure_capacity(peak)
        record["headroom_mb"] = headroom_mb
        admitted = fits
        if fits:
            record["kind"] = CAPACITY_KIND
            record["admitted_at"] = _iso(current)
        else:
            record["reason"] = reason
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(path, (json.dumps(record, indent=2) + "\n").encode("utf-8"))
    except Exception:
        pass
    return admitted, record


def own_admission_selector(session_id: str, run: str, peak_mb: float) -> dict:
    """Validate the exact caller/run credit against the real local Group EM store.

    Called inside the admission ledger lock. A copied admission channel must not
    redirect holder or grant verification into a copied settings tree. A live matching grant
    is ``own-grant``; on a vacant seat the run's own unexpired, covering ``CAPACITY_KIND`` admission is
    ``own-capacity`` (read only: the selector never admits). A live holder without a grant refuses.
    """
    peak = valid_peak_mb(peak_mb)
    if peak is None or peak <= 0:
        raise ValueError("admission peak must be positive and finite")
    granted, record = check_slot_grant(session_id, run, peak_mb=peak)
    if granted and record is not None:
        return {"kind": "own-grant", "session_id": session_id, "run": run, "grant": record}
    if _safe_sid(session_id) and _safe_sid(run) and seat_vacant():
        capacity = _read_capacity(_capacity_path(session_id, run, None))
        admitted_at = _parse_iso((capacity or {}).get("admitted_at"))
        declared = valid_peak_mb((capacity or {}).get("declared_peak_mb"))
        if (
            capacity is not None and capacity.get("kind") == CAPACITY_KIND and admitted_at is not None
            and time.time() < admitted_at + CAPACITY_TTL_S and declared is not None and declared >= peak
        ):
            return {"kind": "own-capacity", "session_id": session_id, "run": run,
                    "grant": {"issuer_session_id": None, "declared_peak_mb": declared, "capacity": capacity}}
    raise ValueError("own reservation credit requires a live matching Group EM slot grant covering the peak")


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
