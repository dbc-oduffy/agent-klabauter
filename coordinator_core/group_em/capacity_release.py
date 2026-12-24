"""Release one box and GO id's capacity grant at once, and read the box's remaining reservations back.

``release`` removes exactly the grant rows whose ``run`` is the GO id and whose ``box_id`` names the
target box, under the ledger lock, in the ledgers ``fleet_book`` (this box's home) and
``capacity_admit`` (the target's registered root) write. Every other row is kept byte for byte. A
withdraw is refused once the run has started; an END releases only when every known pid is gone.
Never raises.
"""

from __future__ import annotations

import contextlib
import json
import socket
import time
from pathlib import Path
from typing import Iterable, Optional

from coordinator_core.atomic_replace import atomic_write_bytes
from coordinator_core.group_em import capacity_admit as ca
from coordinator_core.group_em.atomic_record import holder_lock

EVENTS = ("withdraw", "end")
_TAIL_BYTES = 1 << 20
_AXES = ("ram_mb", "vram_mib", "cores")
_ROW_KEYS = ("run", "job_type", "box_id", "gpu_index", "granted_at", "ttl_s", "pid", "owner_sid", *_AXES)


class _Unavailable(Exception):
    """A ledger or admission file could not be read, locked or written."""


def _parse(line: str) -> Optional[dict]:
    try:
        row = json.loads(line)
    except ValueError:
        return None
    return row if isinstance(row, dict) else None


def _read_lines(path: Path) -> list[str]:
    """The ledger's lines; a missing file is no lines, any other failure is ``_Unavailable``."""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return fh.read().splitlines()
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as exc:
        raise _Unavailable(str(path)) from exc


def _admission_lines(paths: Iterable[Path], run: str) -> list[dict]:
    """START and END lines of ``run`` from the bounded tail of each file, oldest first, tagged ``_src``.

    A missing file is no lines; an unreadable one is ``_Unavailable`` (``_ledger_starts`` would read it as empty).
    """
    out: list[dict] = []
    for path in paths:
        try:
            with open(path, "rb") as fh:
                fh.seek(0, 2)
                fh.seek(max(0, fh.tell() - _TAIL_BYTES))
                raw = fh.read()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise _Unavailable(str(path)) from exc
        for text in raw.splitlines():
            line = _parse(text.decode("utf-8", "replace"))
            if line and line.get("run") == run and line.get("phase") in ("START", "END"):
                out.append({**line, "_src": str(path)})
    out.sort(key=lambda ln: ca._num(ln.get("ts")) or 0.0)
    return out


def _open_starts(lines: list[dict]) -> list[dict]:
    open_: dict = {}
    for line in lines:
        key = line.get("session_id")
        if line["phase"] == "END":
            open_.pop(key, None)
        else:
            open_[key] = line
    return list(open_.values())


def _names(rec: dict) -> set:
    from coordinator_core.group_em import fleet_live

    return fleet_live._names_of(rec)


def _on_box(box: object, names: set, is_local: bool) -> bool:
    from coordinator_core.group_em.box_registry import fold_box_id

    if box is None:
        return is_local
    return isinstance(box, str) and fold_box_id(box) in names


def _matches(line: str, run: str, names: set, is_local: bool) -> Optional[dict]:
    row = _parse(line)
    return row if row is not None and row.get("run") == run and _on_box(row.get("box_id"), names, is_local) else None


def _pid_gone(pid: int, start_ts: Optional[float]) -> bool:
    """True when ``pid`` is dead, or was born after the START line (a recycled pid)."""
    from coordinator_core.ask_spool.record import pid_create_time
    from coordinator_core.group_em.job_ledger import START_TOLERANCE_S
    from coordinator_core.group_em.session_registry import pid_alive

    if not pid_alive(pid):
        return True
    if start_ts is None:
        return False
    born = pid_create_time(pid)
    return born is not None and born > start_ts + START_TOLERANCE_S


def _readback(ledgers: list[Path], names: set, is_local: bool, now: float) -> tuple[list[dict], dict]:
    held: list[dict] = []
    for path in ledgers:
        rows = [row for line in _read_lines(path) if (row := _parse(line)) is not None]
        held += ca.retained([r for r in rows if _on_box(r.get("box_id"), names, is_local)], {}, now, path.with_name("admission.jsonl"))
    remaining = [{k: r.get(k) for k in _ROW_KEYS if k in r} for r in held]
    totals = {a: sum(ca._num(r.get(a)) or 0.0 for r in remaining) for a in _AXES}
    return remaining, totals


def _lookup_holder(gdir: Path, now: float) -> dict:
    try:
        from coordinator_core.group_em import nomination

        return nomination.fleet_holder(gdir, now) or nomination.box_holder(gdir, now) or {}
    except Exception:  # noqa: BLE001 -- degrade-never-raise
        return {}


def _verify(event, rows, caller, is_gem, is_local, pids, lines, channel, run) -> Optional[tuple]:
    """``(reason, extra)`` refusing the release, or None when it may proceed. Runs inside the ledger lock."""
    owners = {s for r in rows for s in (r.get("owner_sid"), r.get("requester_sid")) if isinstance(s, str) and s}
    opens = _open_starts(lines)
    if event == "withdraw":
        extra = {} if is_local or opens else {"start_evidence": "not_visible"}
        if not is_gem:
            if not is_local and not opens:
                return "not_authorized", extra
            if not all(caller in (r.get("owner_sid"), r.get("requester_sid")) for r in rows):
                return "not_authorized", extra
        if opens or (is_local and any(ca._booked_alive(r) for r in rows if ca._is_booked(r))):
            return "started", extra
        return None
    if not is_local:
        ends = [ln for ln in lines if ln["phase"] == "END" and ln["_src"] == channel and not ln.get("pids")]
        sessions = owners | {ln.get("session_id") for ln in ends}
        if not ends:
            return "remote_unverified", {}
        return (None if is_gem or caller in sessions else ("owner_mismatch", {}))
    # invariant: any session can post a START line, so a bare START authorizes an END only when no row names an
    # owner; a START bound to this run (slot_id == run) that names pids marks its session the executing owner,
    # who may END whatever the row's owner is. Withdraw never consults this set.
    executors = {s.get("session_id") for s in opens if s.get("slot_id") == run and s.get("pids")}
    if not is_gem and caller not in owners | executors | (set() if owners else {s.get("session_id") for s in opens}):
        return "owner_mismatch", {}
    booked = {r["pid"] for r in rows if ca._is_booked(r)}
    if booked and pids and not booked <= set(pids):
        return "pid_mismatch", {"pids": sorted(pids)}
    known = {r["pid"] for r in rows if ca._is_booked(r)} | set(pids)
    alive = [r["pid"] for r in rows if ca._is_booked(r) and ca._booked_alive(r)]
    start_ts = max((ca._num(s.get("ts")) for s in opens if ca._num(s.get("ts")) is not None), default=None)
    for pid in set(pids) - booked:
        if not _pid_gone(pid, start_ts):
            alive.append(pid)
    for s in opens:
        for pid in s.get("pids") or []:
            if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
                known.add(pid)
                if pid not in booked and not _pid_gone(pid, ca._num(s.get("ts"))):
                    alive.append(pid)
    if alive:
        return "pid_alive", {"pids": sorted(set(alive))}
    return None if known else ("end_unverified", {})


def release(
    run: str,
    box_id: str,
    *,
    event: str = "withdraw",
    pids: Iterable[int] = (),
    caller_sid: Optional[str] = None,
    holder: Optional[dict] = None,
    home: Optional[Path] = None,
    now: Optional[float] = None,
    lock_timeout: float = ca._LOCK_TIMEOUT_S,
) -> dict:
    """Remove ``run``'s grant on ``box_id`` and return ``{ok, released, box_id, run, event, reason, ledgers, remaining, totals}``.

    ``event`` is ``withdraw`` (before START; the caller must be the live Group EM or the row's owner or
    requester) or ``end`` (every known pid gone; the ending session must be the row's owner or
    requester, the Group EM, the session of a START line whose ``slot_id`` is ``run`` and that names pids,
    or, for a row naming no owner, any START line's session). A repeat is ``ok`` True, ``released`` False, ``reason``
    ``already_absent``. A refusal keeps the ledger bytes: ``not_authorized``, ``started``, ``start_unknown``,
    ``pid_alive``, ``pid_mismatch``, ``end_unverified``, ``owner_mismatch``, ``remote_unverified``,
    ``unknown_box``, ``bad_param`` or ``ledger_unavailable``. ``remaining`` re-reads the box's reservations
    whose job has not ended after the write. ``holder`` is the caller's already-read Group EM record (``{}`` none);
    None looks it up, only when a row matched and the caller is not its owner or requester. ``lock_timeout`` bounds the wait per
    ledger. Never raises.
    """
    reply = {"ok": False, "released": False, "box_id": box_id, "run": run, "event": event, "reason": None,
             "ledgers": [], "remaining": [], "totals": {a: 0.0 for a in _AXES}}
    try:
        return _release(reply, run, box_id, event, pids, caller_sid, holder, home, now, lock_timeout)
    except Exception:  # noqa: BLE001 -- contract: never raise
        return {**reply, "reason": "ledger_unavailable"}


def _release(reply, run: str, box_id: str, event, pids, caller_sid, holder, home, now, lock_timeout) -> dict:
    from coordinator_core._settings_home import settings_home
    from coordinator_core.group_em import admission_post, admission_spool, box_registry, fleet_live

    now = time.time() if now is None else now
    pid_list = list(pids) if isinstance(pids, (list, tuple, set)) else None
    if (not isinstance(run, str) or not run or not isinstance(box_id, str) or not box_id or event not in EVENTS
            or pid_list is None or any(isinstance(p, bool) or not isinstance(p, int) or p <= 0 for p in pid_list)):
        return {**reply, "reason": "bad_param"}
    caller = caller_sid.strip() if isinstance(caller_sid, str) else ""
    if event == "withdraw" and not caller:
        return {**reply, "reason": "not_authorized"}
    base = Path(home) if home is not None else settings_home()
    gdir = base / "state" / "group-em"
    wanted = {box_registry.fold_box_id(box_id), fleet_live._label(box_id)} - {None}
    host = fleet_live._label(socket.gethostname())
    local_id = box_registry.local_box_id(base)
    rec = next((r for r in fleet_live.registered_boxes(base)
                if wanted & (_names(r) | ({host} if r.get("box_id") == local_id and host else set()))), None)
    if rec is None:
        return {**reply, "reason": "unknown_box"}
    is_local = rec.get("box_id") == local_id
    names = _names(rec) | ({host} if is_local and host else set())
    ledgers = [ca.grants_path(base)]
    root = Path(str(rec.get("root")))
    if root.is_absolute() and ca.grants_path(root).resolve() != ledgers[0].resolve():
        ledgers.append(ca.grants_path(root))
    reply = {**reply, "box_id": rec["box_id"], "ledgers": [str(p) for p in ledgers]}

    def finish(ok: bool, released: bool, reason: str, **extra) -> dict:
        try:
            remaining, totals = _readback(ledgers, names, is_local, now)
        except _Unavailable:
            return {**reply, **extra, "released": released, "reason": "ledger_unavailable"}
        return {**reply, **extra, "ok": ok, "released": released, "reason": reason,
                "remaining": remaining, "totals": totals}

    try:
        scan = {p: [_matches(ln, run, names, is_local) for ln in _read_lines(p)] for p in ledgers}
    except _Unavailable:
        return {**reply, "reason": "ledger_unavailable"}
    hit = [p for p in ledgers if any(scan[p])]
    if not hit:
        return finish(True, False, "already_absent")

    pre = [r for p in hit for r in scan[p] if r]
    if holder is None:
        needs = any(caller not in (r.get("owner_sid"), r.get("requester_sid")) for r in pre) or (
            event == "withdraw" and not is_local)
        holder = _lookup_holder(gdir, now) if needs else {}
    is_gem = bool(caller) and holder.get("live") is True and holder.get("session_id") == caller

    channel = admission_post.admission_path(gdir)
    try:
        with contextlib.ExitStack() as stack:
            for path in sorted(hit, key=str):
                stack.enter_context(holder_lock(path, timeout=lock_timeout))
            kept: dict = {}
            rows: list[dict] = []
            for path in hit:
                kept[path] = []
                for line in _read_lines(path):
                    row = _matches(line, run, names, is_local)
                    if row is None:
                        kept[path].append(line)
                    else:
                        rows.append(row)
            if not rows:
                refusal = None
            else:
                try:
                    lines = _admission_lines((channel, admission_spool.spool_path(gdir)), run)
                except _Unavailable:
                    return finish(False, False, "start_unknown")
                refusal = _verify(event, rows, caller, is_gem, is_local, pid_list, lines, str(channel), run)
                if refusal is None:
                    for path, body in kept.items():
                        atomic_write_bytes(path, ("".join(ln + "\n" for ln in body)).encode("utf-8"))
    except Exception:  # noqa: BLE001 -- lock, read or write failure
        return {**reply, "reason": "ledger_unavailable"}
    if not rows:
        return finish(True, False, "already_absent")
    if refusal is not None:
        return finish(False, False, refusal[0], **refusal[1])
    return finish(True, True, "withdrawn" if event == "withdraw" else "ended")
