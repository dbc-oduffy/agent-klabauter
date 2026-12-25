"""Suite admission: measured box headroom plus per-resource exclusion.

A suite run holds one exclusive resource per git worktree (plus any declared native store) and is
admitted on measured headroom, instead of queueing behind one machine-wide lock. ``resource_key``
names the resources a run holds, ``held`` locks them (``suite_mutex`` resource locks, sorted so two
callers never deadlock) and then books the measured peak through ``capacity_admit``, and
``holder_for`` reports who already holds them. A live legacy machine-wide lock blocks every
resource. A refused run never holds a lock while it backs off; ``admitted`` is True only while the
booking and every lock are both held. An unmeasured broad run (no peak, or no fresh sample) also
holds one of ``unmeasured_slot_count()`` box-wide slot locks and reserves RAM against what is free
now; the slot-0 holder alone may run below that reservation when no other broad suite is booked.
"""

from __future__ import annotations

import os
import re
import sys
import threading
import time
from contextlib import AbstractContextManager, ExitStack, contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Generator, Optional, Sequence

from coordinator_core.group_em import capacity_admit, capacity_record, job_peaks
from coordinator_core.testing import suite_mutex

__all__ = [
    "Admission", "BACKFILL_AGING_SECS", "RESOURCE_CLASSES", "admission_queue_path", "class_resources", "held",
    "holder_for", "holder_text", "job_type", "queue_tail", "refusal_text", "resource_key", "resource_key_at_root",
    "scoped_slot_count", "unmeasured_slot_count",
]

RESOURCE_CLASSES = ("editor", "gpu")
SUITE_JOB_PREFIX = "suite:"
UNMEASURED_RESOURCE = "suite-admission:unmeasured"
_PEAK_AXES = ("ram_mb", "vram_mib", "cores")
_SAMPLE_INTERVAL_S = 1.0
_BACKOFF_INITIAL_S = 0.1
_BACKOFF_FACTOR = 1.5
_BACKOFF_MAX_S = 5.0
# A sample that lets a booking through decide() whatever RAM is free.
_NEUTRAL_RAM_AVAIL_MB = 1e15
SCOPED_RUN_RAM_MB = 150
# The least booked for a broad run nobody measured or declared; its real peak is recorded when it ends.
UNKNOWN_RUN_RAM_MB = 6 * 1024
_SCOPED_INFIX = "#scoped"
_ADMISSION_INFIX = "#admission"
# A scoped arrival may overtake older scoped waiters only while the oldest of them has waited less than this.
BACKFILL_AGING_SECS = 120.0


def _physical_cores() -> int:
    """Physical core count (logical, then 1, when unreadable)."""
    try:
        import psutil

        return int(psutil.cpu_count(logical=False) or os.cpu_count() or 1)
    except Exception:  # contract: an unreadable box reads as one core
        return 1


def scoped_slot_count() -> int:
    """How many named-file runs fit now: ``max(1, min(physical_cores // 2, available_MB // 150))``.

    Read live from ``psutil`` on every call; any failure reads as 1 (today's exclusive behaviour).
    """
    try:
        import psutil

        cores = _physical_cores()
        by_ram = int(psutil.virtual_memory().available / 2**20 // SCOPED_RUN_RAM_MB)
        return max(1, min(cores // 2, by_ram))
    except Exception:  # contract: fail closed to one slot, never crash
        return 1


def unmeasured_slot_count() -> int:
    """How many broad runs of unknown size this box may hold at once (1 when ``psutil`` cannot be read)."""
    try:
        import psutil

        psutil.virtual_memory()
    except Exception:  # contract: fail closed to one slot, never crash
        return 1
    return suite_mutex.slot_count()


def _live_free_ram_mb() -> Optional[float]:
    try:
        import psutil

        return psutil.virtual_memory().available / 2**20
    except Exception:  # contract: unreadable RAM is None, never a crash
        return None


def _unmeasured_resource(index: int) -> str:
    # invariant: slot 0 keeps the bare name, so it excludes processes on older engine builds.
    return UNMEASURED_RESOURCE if index == 0 else "%s#%d" % (UNMEASURED_RESOURCE, index)


def _slot_resource(worktree: str, index: int) -> str:
    return "%s%s%d" % (worktree, _SCOPED_INFIX, index)


def _checkout_held_by_another(worktree: str, pid: object) -> bool:
    """True when the worktree lock or a scoped slot of ``worktree`` is held for a subject other than ``pid``."""
    slots = (_slot_resource(worktree, i) for i in range(max(1, _physical_cores() // 2)))
    for resource in (worktree, *slots):
        current = suite_mutex.holder(path=suite_mutex.lock_path(resource))
        if current is not None and current.get("pid") != pid:
            return True
    return False


def _unmeasured_slot_free() -> bool:
    return any(
        suite_mutex.holder(path=suite_mutex.lock_path(_unmeasured_resource(i))) is None
        for i in range(unmeasured_slot_count())
    )


def _live_foreign_holder(resource: str) -> Optional[dict]:
    """The live holder of ``resource`` unless it is this process or one of its ancestors."""
    current = suite_mutex.holder(path=suite_mutex.lock_path(resource))
    if current is None or suite_mutex._holder_is_self_or_ancestor(int(current.get("pid") or 0)):
        return None
    return {**current, "resource": resource, "legacy": False}


def _foreign_scoped_holder(worktree: str) -> Optional[dict]:
    """A live scoped-slot holder of ``worktree`` (any index a count N can reach) that is not this run's own."""
    for index in range(max(1, _physical_cores() // 2)):
        found = _live_foreign_holder(_slot_resource(worktree, index))
        if found is not None:
            return found
    return None


@dataclass(frozen=True)
class Admission:
    """Outcome of one ``held`` entry.

    ``admitted`` is True only when both the measured booking and every resource lock are held.
    ``wait`` is None when admitted; when the run was refused on measured headroom it is
    ``{short, headroom, peak_basis, box_id}`` where ``short`` holds the ``capacity_admit`` rows
    (``{resource, need, free}`` or a ``{resource: "measurement", reason}`` row). ``holders`` lists
    the live holder records (``suite_mutex.holder`` shape) that blocked the run, else empty. An
    admitted scoped run carries ``slot`` (its index) and ``slots`` (the count N it was admitted
    under); both stay None for a broad run. A refused run that waited on a queue ticket carries
    ``queue_position`` (1-based rank among the live tickets of its worktree admission queue),
    ``queue_size`` (how many live tickets that queue held) and ``admitted_ahead`` (the
    ``{owner, pid, kind, admitted_at}`` records admitted since its ticket was taken).
    """

    admitted: bool
    wait: Optional[dict] = None
    holders: list = field(default_factory=list)
    slot: Optional[int] = None
    slots: Optional[int] = None
    queue_position: Optional[int] = None
    queue_size: Optional[int] = None
    admitted_ahead: list = field(default_factory=list)


def admission_queue_path(worktree: str) -> Path:
    """The lock path whose ticket queue orders every suite admission of ``worktree``."""
    return suite_mutex.lock_path(worktree + _ADMISSION_INFIX)


def _normalise(path: "str | os.PathLike[str]") -> str:
    """Realpath with forward slashes, case-folded on Windows so one tree has one key."""
    real = os.path.realpath(os.fspath(path))
    text = Path(real).as_posix()
    return text.lower() if sys.platform == "win32" else text


def _worktree_root(start: Path) -> Path:
    """Nearest ancestor of ``start`` holding a ``.git`` entry (dir or worktree file), else ``start``."""
    real = Path(os.path.realpath(os.fspath(start)))
    for candidate in (real, *real.parents):
        if (candidate / ".git").exists():
            return candidate
    return real


def resource_key(repo_root: Path, extra: Sequence[str] = ()) -> tuple[str, ...]:
    """The exclusive resources a suite run in ``repo_root`` holds, in lock order.

    The first element is the normalised realpath of the git worktree root containing
    ``repo_root`` (case-folded on Windows, forward slashes); ``extra`` appends declared native
    stores, normalised the same way, sorted and de-duplicated. Two runs in one worktree share the
    first element and so exclude each other; runs in different worktrees share none.
    """
    root = _normalise(_worktree_root(Path(repo_root)))
    stores = sorted({_normalise(e) for e in extra} - {root})
    return (root, *stores)


def resource_key_at_root(worktree_root: "str | os.PathLike[str]") -> tuple[str, ...]:
    """``resource_key`` for a caller that already resolved the worktree root: one realpath, no ancestor walk.

    Returns the same first element ``resource_key`` gives for any path inside that worktree, with
    no declared stores.
    """
    return (_normalise(worktree_root),)


def class_resources(argv: Sequence[str], declared: Sequence[str] = ()) -> tuple[str, ...]:
    """Sorted ``class:<name>`` resources a command holds beyond its worktree, for ``resource_key``'s caller to append.

    ``editor`` is inferred from any ``argv`` token whose basename, case-folded with a trailing
    ``.exe``/``.sh`` stripped, starts with ``unrealeditor``; ``declared`` adds classes by name and
    each must be in ``RESOURCE_CLASSES`` (else ValueError naming the value).
    """
    found = set()
    for name in declared:
        if name not in RESOURCE_CLASSES:
            raise ValueError("unknown resource class %r (expected one of %s)" % (name, ", ".join(RESOURCE_CLASSES)))
        found.add(name)
    for token in argv:
        base = re.split(r"[\\/]", str(token))[-1].casefold()
        for suffix in (".exe", ".sh"):
            if base.endswith(suffix):
                base = base[: -len(suffix)]
                break
        if base.startswith("unrealeditor"):
            found.add("editor")
    return tuple("class:%s" % name for name in sorted(found))


def job_type(resources: Sequence[str], collection: str) -> str:
    """The ``job_peaks`` key of a suite run: ``suite:<worktree-slug>:<collection>``.

    ``resources[0]`` is the worktree root from ``resource_key``, so every caller (and a run
    started in a subdirectory) records and looks up one key; the slug is ``[a-z0-9._-]`` only.
    """
    base = os.path.basename(str(resources[0]).rstrip("/")) if resources else ""
    slug = re.sub(r"[^a-z0-9._-]+", "-", base.lower()).strip("-._") or "repo"
    return f"{SUITE_JOB_PREFIX}{slug}:{collection}"


def holder_text(current: dict) -> str:
    """One line naming a ``holder_for`` record: owner, pid, resource (or the legacy lock), command."""
    where = "the legacy machine-wide lock" if current.get("legacy") else f"resource {current.get('resource', '?')}"
    return "pid %s | owner %s | %s | started %s | %s" % (
        current.get("pid", "?"), current.get("owner", "?"), where,
        current.get("started_at", "?"), current.get("cmd", "?"),
    )


def queue_tail(position: int, size: Optional[int], ahead: Sequence[dict]) -> str:
    """``queue position N of M; admitted ahead since queued: owner pid P kind, ...`` (``none`` when empty)."""
    named = ", ".join(
        "%s pid %s %s" % (rec.get("owner", "?"), rec.get("pid", "?"), rec.get("kind", "?")) for rec in ahead
    ) or "none"
    return "queue position %d of %d; admitted ahead since queued: %s" % (position, size or position, named)


def refusal_text(admission: "Admission", wait_secs: float) -> str:
    """The exit-75 refusal line: the blocking holder, else the older queued waiter, else the short measured axes.

    A run that held a queue ticket appends ``; queue position N of M; admitted ahead since queued: ...``.
    """
    tail = "waited %ds; suite not run (exit %d)" % (int(wait_secs), suite_mutex.EX_TEMPFAIL)
    if admission.queue_position is not None:
        tail += "; " + queue_tail(admission.queue_position, admission.queue_size, admission.admitted_ahead)
    if admission.holders:
        holder = admission.holders[0]
        return "[REFUSED] suite mutex held by %s (%s); %s" % (holder.get("owner", "unknown"), holder_text(holder), tail)
    short = (admission.wait or {}).get("short") or []
    older = next((row for row in short if row.get("resource") == "queue"), None)
    if older is not None:
        boundary = (
            "; a signed G-EM slot overtakes only unmeasured-peak waiters, never measured, scoped or signed ones"
            if older.get("signed") else ""
        )
        return "[REFUSED] queued behind an older %s waiter %s (pid %s); %s%s" % (
            older.get("kind", "?"), older.get("owner", "?"), older.get("pid", "?"), tail, boundary
        )
    names = ", ".join(str(row.get("resource", "?")) for row in short) or "unknown"
    detail = "; ".join(
        "%s: need %s, free %s" % (row.get("resource", "?"), row.get("need", "?"), row.get("free", "?"))
        if "need" in row
        else "%s: %s" % (row.get("resource", "?"), row.get("reason", "unavailable"))
        for row in short
    )
    return "[REFUSED] box headroom short on %s; %s%s" % (names, tail, " [%s]" % detail if detail else "")


def holder_for(resources: Sequence[str], *, scoped: bool = False) -> Optional[dict]:
    """Any live holder that would block a run of ``resources``, or of the legacy machine-wide lock; None when free.

    The record is the ``suite_mutex.holder`` shape (``owner``, ``pid``, ``cmd``, ...) plus
    ``resource`` (the held resource, None for the legacy lock) and ``legacy`` (True only for the
    legacy lock). The legacy holder is checked first. A broad run (``scoped`` False) is blocked by
    any holder of ``resources`` or of a scoped slot of the worktree (``resources[0]``); a scoped
    run is blocked by the worktree lock, any other resource, or every slot being held. Never raises.
    """
    try:
        legacy = suite_mutex.legacy_blocker()
        if legacy is not None:
            return {**legacy, "resource": None, "legacy": True}
        worktree = resources[0] if resources else None
        for resource in sorted(set(resources)):
            current = suite_mutex.holder(path=suite_mutex.lock_path(resource))
            if current is not None:
                return {**current, "resource": resource, "legacy": False}
        if worktree is None:
            return None
        if scoped:
            busy = None
            for index in range(scoped_slot_count()):
                slot = _slot_resource(worktree, index)
                current = suite_mutex.holder(path=suite_mutex.lock_path(slot))
                if current is None:
                    return None
                busy = {**current, "resource": slot, "legacy": False}
            return busy
        for index in range(max(1, _physical_cores() // 2)):
            slot = _slot_resource(worktree, index)
            current = suite_mutex.holder(path=suite_mutex.lock_path(slot))
            if current is not None:
                return {**current, "resource": slot, "legacy": False}
    except Exception:  # contract: never raise
        return None
    return None


def _has_axes(peak: Optional[dict]) -> bool:
    if not isinstance(peak, dict):
        return False
    return any(
        isinstance(v := peak.get(a), (int, float)) and not isinstance(v, bool) and v >= 0
        for a in _PEAK_AXES
    )


def _local_sample() -> dict:
    """This box's stamped ``capacity_record`` (``stale`` True when absent or past its TTL)."""
    from coordinator_core._settings_home import settings_home
    from coordinator_core.group_em.box_registry import local_box_id

    return capacity_record.read({"box_id": local_box_id(), "root": str(settings_home())})


def _other_suite_booking(run: str, *, broad_only: bool = False) -> Optional[dict]:
    """A live pid-booked suite grant other than ``run``'s, else None; ``broad_only`` ignores scoped grants."""
    for row in capacity_admit.read_booked():
        job_type = row.get("job_type")
        if (
            row.get("run") != run
            and not (broad_only and _SCOPED_INFIX in str(row.get("run")))
            and isinstance(job_type, str)
            and job_type.startswith(SUITE_JOB_PREFIX)
            and capacity_admit._booked_alive(row)
        ):
            return row
    return None


class _PeakSampler:
    """Polls the subject pid's process tree and keeps the largest resident-set sum seen (MB)."""

    def __init__(self, pid: int) -> None:
        self.peak_ram_mb = 0.0
        self._pid = pid
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="suite-admission-peak", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def _run(self) -> None:
        while True:
            seen = capacity_admit._observed_usage(self._pid, time.time())
            if seen is not None:
                self.peak_ram_mb = max(self.peak_ram_mb, seen["ram_mb"])
            if self._stop.wait(_SAMPLE_INTERVAL_S):
                return

    def stop(self) -> float:
        self._stop.set()
        self._thread.join(timeout=5)
        return self.peak_ram_mb


def _wait_row(reply: dict) -> dict:
    return {
        "short": list(reply.get("short") or []),
        "headroom": reply.get("headroom") or {},
        "peak_basis": reply.get("peak_basis"),
        "box_id": reply.get("box_id"),
    }


def _short_row(reason: str) -> dict:
    return {"short": [{"resource": "measurement", "reason": reason}], "headroom": {}, "peak_basis": None, "box_id": None}


def _is_measured(sample: dict, peak: Optional[dict], declared: Optional[dict]) -> bool:
    """True when a peak (measured or declared) and a fresh sample both exist."""
    return (_has_axes(peak) or _has_axes(declared)) and sample.get("stale") is not True


def _reserved_ram_mb(job_type: str, peak: Optional[dict], declared: Optional[dict]) -> float:
    """The recorded ``ram_mb`` peak, else the declared one, else the largest any broad run of the same
    worktree reached, at least ``UNKNOWN_RUN_RAM_MB``."""
    for source in (peak, declared):
        value = source.get("ram_mb") if isinstance(source, dict) else None
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
            return float(value)
    prefix = job_type.rpartition(":")[0] + ":"
    return max(float(UNKNOWN_RUN_RAM_MB), job_peaks.largest_ram_mb(prefix) if prefix != ":" else 0.0)


def _admit_unmeasured(
    run: str, job_type: str, owner: str, pid: int, declared: Optional[dict], sample: dict, peak: Optional[dict],
    slot: Optional[int],
) -> dict:
    """``capacity_admit`` reply for a broad run holding unmeasured slot ``slot``, judged on live free RAM.

    When the reservation does not fit, slot 0 alone proceeds if no other broad suite is booked,
    booking what it needs, at most half the free RAM. With free RAM unreadable, slot 0 proceeds only with no suite booked.
    """
    box_id = sample.get("box_id")

    def book(ram_avail_mb: float, ram_mb: float) -> dict:
        return capacity_admit.admit(
            run, job_type, {"box_id": box_id, "ram_avail_mb": ram_avail_mb}, None,
            declared={"ram_mb": ram_mb}, pid=pid, owner_sid=owner,
        )

    need = _reserved_ram_mb(job_type, peak, declared)
    free = _live_free_ram_mb()
    if free is not None:
        reply = book(free, need)
        short = reply.get("short") or []
        if reply.get("grant") is True or any(row.get("resource") != "ram" for row in short):
            return reply
        if slot != 0 or _other_suite_booking(run, broad_only=True) is not None:
            return reply
        return book(_NEUTRAL_RAM_AVAIL_MB, min(need, free / 2))
    other = _other_suite_booking(run)
    if slot != 0 or other is not None:
        reason = "suite_booking_live" if other is not None else "free_ram_unreadable"
        row = {"resource": "unmeasured", "reason": reason, "run": (other or {}).get("run")}
        return {"grant": False, "short": [row], "box_id": box_id}
    return book(_NEUTRAL_RAM_AVAIL_MB, need)


def _admit(
    run: str, job_type: str, owner: str, pid: int, declared: Optional[dict], sample: dict, peak: Optional[dict],
    scoped: bool = False, slot: Optional[int] = None,
) -> tuple[bool, dict]:
    """One admit attempt; ``(granted, wait_row)``. Granted only on a recorded grant row.

    A scoped run never refuses on another suite booking; with no fresh sample it books its declared
    peak against a neutral sample. ``slot`` is the unmeasured slot a broad unmeasured run holds.
    """
    try:
        if _is_measured(sample, peak, declared):
            reply = capacity_admit.admit(
                run, job_type, sample, peak, declared=declared, pid=pid, owner_sid=owner
            )
        elif scoped:
            synthetic = {"box_id": sample.get("box_id"), "ram_avail_mb": _NEUTRAL_RAM_AVAIL_MB}
            reply = capacity_admit.admit(
                run, job_type, synthetic, None, declared=declared, pid=pid, owner_sid=owner
            )
        else:
            reply = _admit_unmeasured(run, job_type, owner, pid, declared, sample, peak, slot)
    except Exception:  # contract: a failed admission is a shortage, never a grant
        return False, _short_row("ledger_unavailable")
    short = reply.get("short") or []
    if reply.get("grant") is not True and short and all(row.get("resource") == "cores" for row in short):
        # CPU is advisory: log the reading, then book against a sample whose cores reading is neutral.
        _log_cores(run, reply)
        try:
            neutral = {**sample, "load_pct": 0.0}
            reply = capacity_admit.admit(
                run, job_type, neutral, peak, declared=declared, pid=pid, owner_sid=owner
            )
        except Exception:  # contract: a failed admission is a shortage, never a grant
            return False, _short_row("ledger_unavailable")
    if reply.get("grant") is True and reply.get("recorded") is True:
        return True, {}
    if reply.get("grant") is True:
        return False, _short_row("ledger_unavailable")
    return False, _wait_row(reply)


def _log_cores(run: str, reply: dict) -> None:
    """Telemetry only: one stderr line naming the advisory cores reading."""
    try:
        row = next((r for r in reply.get("short") or [] if r.get("resource") == "cores"), {})
        sys.stderr.write(
            "[suite-admission] cores advisory (not refused) run=%s need=%s free=%s\n"
            % (run, row.get("need"), row.get("free"))
        )
    except Exception:  # contract: telemetry never raises
        pass


class _Queues:
    """This run's places in the worktree admission queue and, for an unmeasured broad run, the unmeasured queue.

    One ticket per queue is held for the whole wait and dropped on admit, timeout or error. Every
    attempt consults both queues through ``blocker`` before any lock is taken. An unreadable queue
    dir reads as empty, so admission degrades to an unordered retry, never a crash.
    """

    def __init__(self, owner: str, pid: int, worktree: str, kind: str, scoped: bool, ticketed: bool) -> None:
        self.owner, self.pid, self.kind, self.scoped = owner, pid, kind, scoped
        self.wt_path: Optional[Path] = admission_queue_path(worktree) if worktree else None
        self.um_path = admission_queue_path(UNMEASURED_RESOURCE)
        self.wt_ticket: Optional[str] = None
        self.um_ticket: Optional[str] = None
        if self.wt_path is not None:
            qdir = suite_mutex._queue_dir(self.wt_path)
            self.wt_ticket = suite_mutex._adopt_ticket(qdir, suite_mutex._live_tickets(qdir), owner)
            if self.wt_ticket is None and ticketed:
                self.wt_ticket = suite_mutex.take_ticket(owner, pid=pid, path=self.wt_path, extra={"kind": kind})
        if ticketed and kind == "unmeasured":
            # invariant: one place for both queues. Two runs in opposite order would wait for each other.
            self.um_ticket = suite_mutex.take_ticket(
                owner, pid=pid, path=self.um_path, extra={"kind": kind, "worktree": worktree}, place=self.wt_ticket
            )
        self.taken_at = time.time()
        if self.wt_ticket is not None:
            self.taken_at = suite_mutex._ticket_time_secs(self.wt_ticket)

    def _older(self, path: Path, ticket: Optional[str]) -> list:
        live = suite_mutex._live_tickets(suite_mutex._queue_dir(path))
        # trap: a run with no ticket in the unmeasured queue still has its place in line from its worktree
        # ticket. Read as "every ticket is older", it waits on a younger unmeasured run that is itself queued
        # behind it in the worktree queue, and neither ever starts.
        mine = ticket or self.wt_ticket
        return [(n, m) for n, m in live if mine is None or n < mine]

    def _could_start(self, older: list) -> list:
        """The older unmeasured waiters that could start now; a ticket naming no worktree always counts."""
        if not older:
            return older
        if self.kind != "unmeasured" and not _unmeasured_slot_free():
            return [(n, m) for n, m in older if not (m or {}).get("worktree")]
        return [
            (n, m) for n, m in older
            if not (m or {}).get("worktree") or not _checkout_held_by_another(m["worktree"], m.get("pid"))
        ]

    def _backfill_ok(self, older: list, worktree: str) -> bool:
        """A scoped run may overtake only scoped waiters, with surplus free slots, inside the aging bound."""
        if not self.scoped or any((m or {}).get("kind") != "scoped" for _, m in older):
            return False
        if time.time() - suite_mutex._ticket_time_secs(older[0][0]) >= BACKFILL_AGING_SECS:
            return False
        return self._free_slots_for(worktree) > len(older)

    def _free_slots_for(self, worktree: str) -> int:
        return sum(
            1 for i in range(scoped_slot_count())
            if suite_mutex.holder(path=suite_mutex.lock_path(_slot_resource(worktree, i))) is None
        )

    def blocker(self, worktree: str) -> Optional[dict]:
        """The older live ticket this attempt may not overtake, as a wait row, else None (``_may_go``)."""
        checks = []
        if self.wt_path is not None:
            checks.append((self.wt_path, self.wt_ticket, True))
        if self.kind != "signed":
            checks.append((self.um_path, self.um_ticket, False))
        for path, ticket, backfill in checks:
            older = self._older(path, ticket)
            if path == self.um_path:
                older = self._could_start(older)
            if self.kind == "signed":
                older = [(n, m) for n, m in older if (m or {}).get("kind") != "unmeasured"]
            if not older or (backfill and self._backfill_ok(older, worktree)):
                continue
            name, meta = older[0]
            meta = meta or {}
            return {
                "short": [{
                    "resource": "queue", "reason": "older_waiter", "owner": meta.get("owner", "?"),
                    "pid": meta.get("pid", "?"), "kind": meta.get("kind", "broad"),
                    "signed": self.kind == "signed",
                }],
                "headroom": {}, "peak_basis": None, "box_id": None,
            }
        return None

    def drop(self) -> None:
        if self.wt_ticket is not None and self.wt_path is not None:
            suite_mutex.drop_ticket(self.wt_ticket, path=self.wt_path)
        if self.um_ticket is not None:
            suite_mutex.drop_ticket(self.um_ticket, path=self.um_path)
        self.wt_ticket = self.um_ticket = None

    def admitted(self) -> None:
        """Append the admitted records, drop the tickets, and prune records past the wait window."""
        held_um = self.um_ticket is not None
        ticket = self.wt_ticket
        self.drop()
        if self.wt_path is not None:
            suite_mutex.record_admission(self.wt_path, owner=self.owner, pid=self.pid, kind=self.kind, ticket=ticket)
            suite_mutex.admitted_since(self.wt_path, time.time())
        if held_um:
            suite_mutex.record_admission(self.um_path, owner=self.owner, pid=self.pid, kind=self.kind, ticket=ticket)
            suite_mutex.admitted_since(self.um_path, time.time())

    def diagnose(self, outcome: Admission) -> Admission:
        """``outcome`` with this run's queue position and the runs admitted ahead of its ticket."""
        if self.wt_ticket is None or self.wt_path is None:
            return outcome
        live = suite_mutex._live_tickets(suite_mutex._queue_dir(self.wt_path))
        names = [n for n, _ in live]
        position = names.index(self.wt_ticket) + 1 if self.wt_ticket in names else len(names) + 1
        ahead = [
            {k: rec.get(k) for k in ("owner", "pid", "kind", "admitted_at")}
            for rec in suite_mutex.admitted_since(self.wt_path, self.taken_at)
        ]
        return replace(outcome, queue_position=position, queue_size=max(len(names), position), admitted_ahead=ahead)


@contextmanager
def _held(
    owner: str,
    cmd: str,
    *,
    resources: Sequence[str],
    job_type: str,
    pid: int,
    timeout: float,
    declared: Optional[dict],
    scoped: bool = False,
) -> Generator[Admission]:
    scoped = scoped and bool(resources)
    worktree = resources[0] if resources else ""
    ticketed = timeout > 0
    kind = "scoped" if scoped else "broad"
    queues: Optional[_Queues] = None
    try:
        if not scoped and _has_axes(declared):
            kind = "signed"
        elif not scoped and ticketed:
            try:
                if not _is_measured(_local_sample(), job_peaks.peak(job_type), declared):
                    kind = "unmeasured"
            except Exception:  # contract: an unreadable sample reads as a measured (broad) run
                pass
        queues = _Queues(owner, pid, worktree, kind, scoped, ticketed)
        with _attempts(
            owner, cmd, resources=resources, job_type=job_type, pid=pid, timeout=timeout, declared=declared,
            scoped=scoped, queues=queues,
        ) as outcome:
            result = outcome if outcome.admitted else queues.diagnose(outcome)
            queues.drop()
            yield result
    finally:
        if queues is not None:
            queues.drop()


@contextmanager
def _attempts(
    owner: str,
    cmd: str,
    *,
    resources: Sequence[str],
    job_type: str,
    pid: int,
    timeout: float,
    declared: Optional[dict],
    scoped: bool,
    queues: _Queues,
) -> Generator[Admission]:
    names = sorted({r for r in resources})
    scoped = scoped and bool(resources)
    worktree = resources[0] if resources else ""
    if scoped and not _has_axes(declared):
        declared = {"ram_mb": SCOPED_RUN_RAM_MB}
    run = "%s:%s" % (owner, names[0] if names else "")
    deadline = time.monotonic() + max(0.0, timeout)
    interval = _BACKOFF_INITIAL_S
    stack: Optional[ExitStack] = None
    outcome = Admission(admitted=False)

    def _backoff(remaining: float) -> None:
        nonlocal interval
        time.sleep(min(interval, remaining))
        interval = min(interval * _BACKOFF_FACTOR, _BACKOFF_MAX_S)

    while True:
        remaining = max(0.0, deadline - time.monotonic())
        legacy = suite_mutex.legacy_blocker()
        if legacy is not None and legacy.get("owner") != owner:
            outcome = Admission(admitted=False, holders=[{**legacy, "resource": None, "legacy": True}])
            if remaining <= 0:
                break
            _backoff(remaining)
            continue

        queued = queues.blocker(worktree)
        if queued is not None:
            outcome = Admission(admitted=False, wait=queued)
            if remaining <= 0:
                break
            _backoff(remaining)
            continue

        sample = _local_sample()
        peak = job_peaks.peak(job_type)
        attempt = ExitStack()
        blocked: Optional[str] = None
        slot_index: Optional[int] = None
        slots: Optional[int] = None
        if scoped:
            slots = scoped_slot_count()
            busy: Optional[dict] = None
            for index in range(slots):
                slot = _slot_resource(worktree, index)
                got = attempt.enter_context(
                    suite_mutex.held(
                        owner, cmd, 0.0, pid=pid, path=suite_mutex.lock_path(slot), track_pid=pid
                    )
                )
                if got:
                    slot_index = index
                    run = "%s:%s" % (owner, slot)
                    break
                busy = suite_mutex.holder(path=suite_mutex.lock_path(slot)) or busy
                busy = {**busy, "resource": slot, "legacy": False} if busy else None
            if slot_index is None:
                attempt.close()
                outcome = Admission(admitted=False, holders=[busy] if busy else [])
                remaining = max(0.0, deadline - time.monotonic())
                if remaining <= 0:
                    break
                _backoff(remaining)
                continue
            order = sorted(set(names) - {worktree})
        else:
            order = names
        for resource in order:
            got = attempt.enter_context(
                suite_mutex.held(
                    owner,
                    cmd,
                    max(0.0, deadline - time.monotonic()),
                    pid=pid,
                    path=suite_mutex.lock_path(resource),
                    track_pid=pid,
                )
            )
            if not got:
                blocked = resource
                break
        if blocked is not None:
            attempt.close()
            current = suite_mutex.holder(path=suite_mutex.lock_path(blocked))
            outcome = Admission(
                admitted=False,
                holders=[{**current, "resource": blocked, "legacy": False}] if current else [],
            )
            break

        unmeasured_slot: Optional[int] = None
        if not scoped and not _is_measured(sample, peak, declared):
            busy = None
            for index in range(unmeasured_slot_count()):
                resource = _unmeasured_resource(index)
                if attempt.enter_context(
                    suite_mutex.held(owner, cmd, 0.0, pid=pid, path=suite_mutex.lock_path(resource), track_pid=pid)
                ):
                    unmeasured_slot = index
                    break
                current = suite_mutex.holder(path=suite_mutex.lock_path(resource))
                busy = {**current, "resource": resource, "legacy": False} if current else busy
            if unmeasured_slot is None:
                attempt.close()
                outcome = Admission(admitted=False, holders=[busy] if busy else [])
                remaining = max(0.0, deadline - time.monotonic())
                if remaining <= 0:
                    break
                _backoff(remaining)
                continue

        # Lock-then-check: a scoped slot and the worktree lock are never both held by different runs.
        if worktree:
            foreign = _live_foreign_holder(worktree) if scoped else _foreign_scoped_holder(worktree)
            if foreign is not None:
                attempt.close()
                outcome = Admission(admitted=False, holders=[foreign])
                remaining = max(0.0, deadline - time.monotonic())
                if remaining <= 0:
                    break
                _backoff(remaining)
                continue

        # A legacy holder may have appeared while the locks were taken.
        legacy = suite_mutex.legacy_blocker()
        if legacy is not None and legacy.get("owner") != owner:
            attempt.close()
            continue

        granted, wait = _admit(run, job_type, owner, pid, declared, sample, peak, scoped, unmeasured_slot)
        if granted:
            stack = attempt
            queues.admitted()
            break
        attempt.close()
        outcome = Admission(admitted=False, wait=wait)
        remaining = max(0.0, deadline - time.monotonic())
        if remaining <= 0:
            break
        _backoff(remaining)

    if stack is None:
        yield outcome
        return

    sampler = _PeakSampler(pid)
    sampler.start()
    try:
        yield Admission(admitted=True, slot=slot_index, slots=slots)
    finally:
        peak_ram_mb = sampler.stop()
        stack.close()
        if peak_ram_mb > 0:
            job_peaks.record(job_type, {"ram_mb": peak_ram_mb})


def held(
    owner: str,
    cmd: str,
    *,
    resources: Sequence[str],
    job_type: str,
    pid: int,
    timeout: float = 0.0,
    declared: Optional[dict] = None,
    scoped: bool = False,
) -> AbstractContextManager[Admission]:
    """Context manager admitting ``owner``'s run of ``cmd`` on measured headroom and locking ``resources``.

    Yields an ``Admission``; ``admitted`` is False on a measured shortage or a contended resource,
    and the caller decides whether that is fatal. ``pid`` is the subject process the booking and
    the locks are judged against; ``timeout`` bounds the wait (0 is one non-blocking attempt). Each
    attempt locks every resource in sorted order, then books the peak of ``job_type`` (the
    ``job_peaks`` measurement, else ``declared``); a refusal releases the locks before backing off.
    A broad run with no peak or no fresh sample is unmeasured: after its resource locks it takes the
    first free of ``unmeasured_slot_count()`` slot locks, probed without waiting, and reserves its
    recorded else declared ``ram_mb``, else the worktree's largest recorded one (at least
    ``UNKNOWN_RUN_RAM_MB``), against live free RAM.
    When that does not fit, the slot-0 holder alone proceeds if no other broad suite is booked,
    booking what it needs, at most half the free RAM. On exit the locks are released in reverse and the subject tree's peak
    resident memory is recorded under ``job_type``; the booking lapses once ``pid`` is gone. Never
    admitted unless both the booking and the locks are held.

    ``scoped=True`` (a run naming only existing test files) swaps the worktree lock
    (``resources[0]``) for the first free of ``scoped_slot_count()`` counted slot locks of that
    worktree, probed without waiting and re-probed with backoff while all are busy; it never takes
    an unmeasured slot, never refuses on another suite booking, and books ``declared`` or 150 MB
    when no peak exists. A scoped run is admitted only while no other run holds the worktree lock,
    and a broad run (the default) only while no other run holds a scoped slot.

    A ``timeout`` above 0 takes one ticket in the worktree admission queue (and, for an unmeasured
    broad run, the unmeasured queue) for the whole wait; an attempt goes only when no older live
    ticket is ahead of it, except that a scoped run backfills ahead of older scoped waiters while
    free slots exceed them and the oldest has waited under ``BACKFILL_AGING_SECS``. In the unmeasured
    queue an older waiter whose checkout another run holds is passed over, as is every older waiter
    with a recorded worktree when a measured or scoped run finds no unmeasured slot free. A refused run
    reports ``queue_position`` and ``admitted_ahead``.

    A broad run whose ``declared`` carries a peak (a G-EM-signed slot grant) queues as ``signed``:
    it overtakes older ``unmeasured`` waiters in both queues, and stays behind every older
    measured, scoped or signed waiter. The peak must still fit ``capacity_admit``.
    """
    return _held(
        owner, cmd, resources=resources, job_type=job_type, pid=pid, timeout=timeout, declared=declared,
        scoped=scoped,
    )
