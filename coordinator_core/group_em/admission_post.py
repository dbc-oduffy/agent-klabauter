"""Run-agent START/END admission lines to the box Group EM: one O_APPEND JSONL line, no spawn.

Channel: ``<settings-home>/state/group-em/box/admission.jsonl`` beside nomination's
``box/holder.json``; the Group EM tails it with ``workflow_watch/mailbox_line.py``. ``post``
fails open: with no verified box holder it writes nothing unless ``require_holder=False``.
Only PIDs live at call time are reported as live; the rest are listed as ``dead_pids``.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import Iterable, Optional

from coordinator_core._settings_home import settings_home
from coordinator_core.group_em import nomination, session_registry
from coordinator_core.group_em.box_registry import local_box_id

PHASES = ("START", "END", "REQUEST")
MAX_PIDS = 64
MAX_TEXT = 512
MAX_VERIFY_SPAN = 65536
MAX_PEAK_MB = 1048576.0


def admission_path(directory: Optional[Path] = None) -> Path:
    base = Path(directory) if directory is not None else settings_home() / "state" / "group-em"
    return base / "box" / "admission.jsonl"


def repo_name(start: object = None) -> Optional[str]:
    """Name of the git repo root at or above ``start`` (default the cwd), else None; never raises."""
    try:
        here = Path(start if isinstance(start, (str, Path)) and str(start) else os.getcwd()).resolve()
        for candidate in (here, *here.parents):
            if (candidate / ".git").exists():
                return candidate.name
    except OSError:
        return None
    return None


def valid_peak_mb(value: object) -> Optional[float]:
    """Return ``value`` as a finite non-negative float of MB no larger than ``MAX_PEAK_MB``, else None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    peak = float(value)
    if not (0.0 <= peak <= MAX_PEAK_MB):
        return None
    return peak


def _append_verified(path: Path, data: bytes) -> Optional[str]:
    """Append ``data`` and confirm it is present whole in the span appended at ``path``.

    Delivery means present at ``path`` as resolved here, not receipt by the tailer.
    Returns None on verified delivery, else a reason: ``write_failed:<exc>``, ``short_write``
    or ``not_found_at_path``. Reads at most ``MAX_VERIFY_SPAN`` bytes past the pre-write size.
    """
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(path, flags, 0o644)
        try:
            before = os.fstat(fd).st_size
            written = os.write(fd, data)
        finally:
            os.close(fd)
    except OSError as exc:
        return f"write_failed:{type(exc).__name__}:{exc}"
    if written != len(data):
        return "short_write"
    try:
        with open(path, "rb") as fh:
            fh.seek(before)
            span = fh.read(len(data) + MAX_VERIFY_SPAN)
    except OSError:
        return "not_found_at_path"
    return None if data in span else "not_found_at_path"


def record_undelivered(artifact_dir: Path, posted: dict) -> None:
    """Record an undelivered admission post in ``artifact_dir``; never raises.

    A no-op when ``posted`` was delivered. Writes ``admission-undelivered.json`` (phase,
    reason, ledger path) so a run that proceeded without its bookkeeping line is traceable.
    """
    if posted.get("delivered"):
        return
    record = {k: posted.get(k) for k in ("phase", "reason", "path")}
    record["degraded"] = bool(posted.get("degraded"))
    record["spooled"] = bool(posted.get("spooled"))
    if record["degraded"]:
        state = "spooled" if record["spooled"] else "not spooled"
        print(f"admission_post: {record['phase']} degraded ({state}), run proceeds: {record['reason']}", file=sys.stderr)
    else:
        print(f"admission_post: {record['phase']} undelivered, run proceeds: {record['reason']}", file=sys.stderr)
    try:
        (Path(artifact_dir) / "admission-undelivered.json").write_text(json.dumps(record), encoding="utf-8")
    except OSError as exc:
        print(f"admission_post: undelivered record not written to {artifact_dir}: {exc}", file=sys.stderr)


def _holder_denial(directory: Optional[Path]) -> Optional[str]:
    """``box_holder_denied:<exc>`` when the OS denies reading the box holder record, else None.

    ``nomination.box_holder`` folds a denied read into None; an absent record stays None here.
    """
    try:
        nomination._box_record_path(directory).read_bytes()
    except PermissionError as exc:
        return f"box_holder_denied:{type(exc).__name__}:{exc}"
    except OSError:
        return None
    return None


#: Lock wait per ledger for an END's release; a busy ledger keeps the grant to its TTL instead of delaying the END.
_END_LOCK_TIMEOUT_S = 0.1


def _release_on_end(line: dict, holder: dict, directory: Optional[Path]) -> dict:
    """Release the run's capacity grant for an END line before it is appended; never raises.

    Call before the END is written: ``capacity_release`` reads the run's START itself, and an
    END already on the channel would close it. The reply is ``capacity_release.release``'s.
    """
    try:
        from coordinator_core.group_em import capacity_release

        return capacity_release.release(
            line["run"],
            line["box_id"],
            event="end",
            caller_sid=line["session_id"],
            pids=[*line["pids"], *line["dead_pids"]],
            holder=holder,
            home=Path(directory).parent.parent if directory is not None else None,
            now=line["ts"],
            lock_timeout=_END_LOCK_TIMEOUT_S,
        )
    except Exception as exc:  # noqa: BLE001 -- a release failure never changes posted/delivered
        return {"ok": False, "released": False, "reason": f"release_error:{type(exc).__name__}:{exc}"}


def post(
    phase: str,
    session_id: str,
    pids: Iterable[int] = (),
    run: str = "",
    note: str = "",
    directory: Optional[Path] = None,
    now: Optional[float] = None,
    require_holder: bool = True,
    declared_peak_mb: Optional[float] = None,
    slot_id: Optional[str] = None,
    headless: Optional[bool] = None,
    render_reason: Optional[str] = None,
    repo: Optional[str] = None,
) -> dict:
    """Append one admission line for the box Group EM; return a structured reply.

    ``slot_id`` (the id of the placement grant being started) is echoed on START lines only,
    as ``slot_id``; an absent or non-string value omits the field.

    START lines carry ``repo``: the ``repo`` argument, else the name of the git root at the cwd; the
    slot service matches earlier runs of one repo on it (``prior_teardown``). Absent when neither resolves.

    ``headless`` (bool) and a non-empty ``render_reason`` are written on REQUEST, START and END
    lines. ``headless`` None and a blank ``render_reason`` omit those fields.

    ``posted`` is False with ``reason`` ``bad_phase``, ``bad_peak`` (REQUEST without a valid
    ``declared_peak_mb``), ``no_box_holder`` (record absent) or ``box_holder_denied:*`` (record
    present but the OS denied reading it, e.g. a sandbox) when nothing was
    written. ``delivered`` is True only when this call's line was verified present at
    ``path``; otherwise ``posted`` and ``delivered`` are False, ``reason`` names the failure
    (``write_failed:*``, ``short_write``, ``not_found_at_path``) and a stderr line is printed.
    ``declared_peak_mb`` (MB the run expects its process tree to reach) is written on START
    and REQUEST lines only, as ``declared_peak_mb``; an absent or invalid value omits the field.
    The holder is the fleet's live Group EM (a remote-roster hit counts), else the local box record.
    A non-live holder still receives the line: it is tailed once the holder is back.
    With no holder, START and END are spooled via ``admission_spool`` for the managing Group EM
    to drain; the reply is ``posted``/``delivered`` False, ``degraded`` True, ``spooled`` per the
    append, and ``spool_error`` when it failed. REQUEST keeps the plain ``no_box_holder`` reply.
    With ``require_holder=False`` a holderless box is still written (``holder_session`` null,
    ``holder_live`` False) so a governor reading the file sees the line.
    An END with a non-empty ``run`` also releases that run's capacity grant on this box, on the delivered
    and the spooled path alike, and the reply carries ``capacity_release`` (``capacity_release.release``'s
    reply); START and REQUEST replies gain no key.
    """
    phase = str(phase).upper()
    if phase not in PHASES:
        return {"posted": False, "reason": "bad_phase"}
    peak = valid_peak_mb(declared_peak_mb)
    if phase == "REQUEST" and peak is None:
        return {"posted": False, "reason": "bad_peak"}
    holder = nomination.fleet_holder(directory, now) or nomination.box_holder(directory, now)
    spool = False
    if holder is None:
        if require_holder:
            denial = _holder_denial(directory)
            if denial:
                return {"posted": False, "reason": denial}
            if phase not in ("START", "END"):
                return {"posted": False, "reason": "no_box_holder"}
            spool = True
        holder = {}
    live: list[int] = []
    dead: list[int] = []
    for raw in list(pids)[:MAX_PIDS]:
        try:
            pid = int(raw)
        except (TypeError, ValueError):
            continue
        (live if session_registry.pid_alive(pid) else dead).append(pid)
    line = {
        "ts": time.time() if now is None else now,
        "phase": phase,
        "session_id": session_id,
        "run": run[:MAX_TEXT],
        "pids": live,
        "dead_pids": dead,
        "note": note[:MAX_TEXT],
        "holder_session": holder.get("session_id"),
        "box_id": local_box_id(Path(directory).parent.parent if directory is not None else None),
    }
    if phase in ("START", "REQUEST") and peak is not None:
        line["declared_peak_mb"] = peak
    if phase == "START" and isinstance(slot_id, str) and slot_id:
        line["slot_id"] = slot_id[:MAX_TEXT]
    if phase == "START":
        stamped = repo.strip()[:MAX_TEXT] if isinstance(repo, str) and repo.strip() else repo_name()
        if stamped:
            line["repo"] = stamped
    if type(headless) is bool:
        line["headless"] = headless
    if isinstance(render_reason, str) and render_reason.strip():
        line["render_reason"] = render_reason.strip()[:MAX_TEXT]
    release = _release_on_end(line, holder, directory) if phase == "END" and line["run"] else None
    extra = {"capacity_release": release} if release is not None else {}
    if spool:
        from coordinator_core.group_em import admission_spool

        spool_error = admission_spool.spool_line(line, directory)
        spooled = spool_error is None
        path = admission_spool.spool_path(directory)
        return {
            "posted": False,
            "delivered": False,
            "spooled": spooled,
            "degraded": True,
            "reason": "no_box_holder",
            **({"spool_error": spool_error} if spool_error else {}),
            "path": str(path),
            "phase": phase,
            "pids": live,
            "dead_pids": dead,
            "holder_live": False,
            **extra,
        }
    path = admission_path(directory)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        reason = f"write_failed:{type(exc).__name__}:{exc}"
    else:
        data = (json.dumps(line, separators=(",", ":")) + "\n").encode("utf-8")
        reason = _append_verified(path, data)
    if reason:
        print(f"admission_post: {phase} NOT delivered to {path}: {reason}", file=sys.stderr)
    return {
        "posted": reason is None,
        "delivered": reason is None,
        **({"reason": reason} if reason else {}),
        "path": str(path),
        "phase": phase,
        "pids": live,
        "dead_pids": dead,
        "holder_live": bool(holder.get("live")),
        **extra,
    }
