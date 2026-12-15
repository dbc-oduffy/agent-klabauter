"""
coordinator_core.testing.tier_t_slots — machine-wide K-slot semaphore for
scoped (Tier-T) test invocations.

Purpose: bound how many file/node-id-scoped test runs execute AT ONCE across
every repo and every concurrent Claude session on the box. This is the
RESOURCE control for Tier T, and it is the counterpart the DR-088 ladder was
missing: `check_test_suite_invocation` gives Tier T an AUTHORITY bound (leg 0
narrows a dispatched caller to file-and-node-id precision) and, until this
module, no resource bound of any kind at any N.

THE INCIDENT, stated precisely, because the obvious reading of it is wrong.
On 2026-09-20 a `/bug-blitz` run over an 876-record backlog took this box to a
15-minute load average of 17.83 and had to be recovered. The reading that
"executors ran the test suite concurrently" is what the suite mutex already
prevents, and it is not what happened: the mutex worked, killing the one
suite-shaped run at its 2700s ceiling with 33 processes still live. The damage
came from the TRIAGE leg, which had not yet reached its executors, issuing
hundreds of scoped runs — every one of them a run the guard is designed to
permit, and correctly so (DoE ruling R9, 2026-07-28: a node id stays permitted
for a subagent regardless of its touched set, which is what keeps
pre-existing-failure verification legal).

So the gap was never an authority gap, and MUST NOT be closed by narrowing the
Tier-T carve-out: that carve-out belongs to another plane's ruling and protects
the one workflow it was added for. A single scoped run is genuinely cheap —
measured here at 0.18s and ~72MB for a collection — which is exactly why
nothing flagged it. The cost that killed the box was the PRODUCT, and no
artifact in the chain could see the product: the ceremony's correctness bar
("`already-fixed` needs the failing case run against HEAD") is right, the
guard's carve-out is right, and composed over 876 records they multiply into an
unbounded spawn count neither one can observe.

CORROBORATION, from a peer session the same afternoon and unprompted: on
finding 49 reds in its own fast tier, ``example-market-data-repo-90`` reported that
its first instinct was to immediately re-run each one scoped for a verdict --
49 concurrent Tier-T runs -- and that it suppressed the instinct only because
it had just been told about this incident. Its own words: "that instinct is the
failure mode, it feels like diligence, and nothing currently stops it." That is
the case for bounding this mechanically rather than by discipline. The peer was
being careful and still nearly did it.

Design: K independent lock dirs, ``<settings-home>/tier-t-slots/slot-<i>.lock``,
each one a single instance of the atomic-mkdir primitive in ``suite_mutex``,
taken via that module's ``path=`` parameter. The liveness rules, TTL split,
metadata grace window and stale-reclaim logic are therefore SHARED rather than
forked — all of it was bought with incidents (see that module's
``LIVE_HOLDER_TTL_SECS`` comment for one that cost a reclaimed live suite) and
a second hand-rolled copy would drift from it silently.

Acquisition walks slots in index order and takes the first that is free, so a
partially-loaded box concentrates in the low slots and ``free_slots()`` reads
as a simple count. Order is not fairness: under contention, which waiter wins
which slot is unspecified, exactly as in ``suite_mutex``.

K is fixed for the box: ``compute_measured_cap`` over TOTAL RAM and half the
logical CPUs, never live load. A semaphore whose size moves between calls
shifts under its holders. Both modules ship in the published
engine (``coordinator_core/diagnostics`` does not). Never replace K with a literal.

K bounds only UNMEASURED work. Once ``job_peaks`` holds a ``"tier-t"`` peak and the box's
capacity sample is fresh, a run is admitted through ``capacity_admit`` on that measured peak
(pid-booked, so the booking lives and lapses with the subject pid) instead of waiting on a free
one of K; the measured sum of live bookings caps the total, so the 2026-09-20 spawn storm bound
still holds, with ``_MEASURED_SLOT_CEILING`` as a hard stop. Each slot's subject tree peak is
recorded back into ``job_peaks`` on release, which is how ``"tier-t"`` gains a peak at all.

TTL: a scoped run is short by construction. `SLOT_STALE_TTL_SECS` is therefore
far tighter than the suite mutex's ceiling — a scoped run still holding a slot
after this long is wedged, not slow, and holding K slots hostage to wedged runs
is the failure mode this module would otherwise introduce. It is the one policy
number this module sets for itself rather than inheriting.

Negative spec — what this is NOT:
    - NOT an authorization check. It answers "may another scoped run start
      *now*", never "is this caller entitled to run tests at all". Tier/grant
      enforcement stays in ``bash_guards``.
    - NOT a replacement for the suite mutex, and NOT to be collapsed into it.
      A suite run and a scoped run are different tiers with different bounds:
      one per worktree vs. K at a time (unmeasured) or as many as measured
      headroom admits. A single mechanism serving both would either serialize
      scoped runs (breaking the R9 workflow) or admit K suites (reopening
      DR-088 layer 6).
    - Does NOT raise from ``free_slots()`` or ``acquire_slot()`` — a resource
      control whose read path can explode would take down the guard that
      consults it, and that guard must be able to deny (or allow) cleanly.
    - Does NOT bound TOTAL test spawns, only CONCURRENT ones. A ceremony that
      issues 876 scoped runs serially is not this module's problem to solve;
      that is a spawn-count budget and belongs to the amplification gate.
"""

from __future__ import annotations

import logging
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, List, NamedTuple, Optional, Tuple

from coordinator_core._settings_home import settings_home
from coordinator_core.testing import suite_mutex

_LOG = logging.getLogger(__name__)

_SLOTS_DIRNAME = "tier-t-slots"

SLOT_STALE_TTL_SECS: float = 15 * 60.0

_OWNER_PREFIX = "tier-t"

TIER_T_JOB_TYPE = "tier-t"
# Hard stop on lock dirs a measured admission may use; measured headroom is the real bound.
_MEASURED_SLOT_CEILING = 64


def slot_cap() -> int:
    """Semaphore size, fixed for the box: total RAM and half the logical CPUs,
    never live load -- a size that moves between calls shifts under its holders."""
    try:
        import os

        from coordinator_core.benchmarks.concurrency_probe import compute_measured_cap
        from coordinator_core.telemetry import host_sampler

        total_mb = host_sampler.read_load().get("mem_total_mb")
        if total_mb is None:
            raise RuntimeError("total memory unreadable")
        return compute_measured_cap(total_mb / 1024.0, 0.5, os.cpu_count() or 1)
    except Exception as exc:  # pragma: no cover — defensive, see docstring
        _LOG.warning("tier_t_slots: worker-cap derivation failed, falling back to 1: %s", exc)
        return 1


def slots_dir() -> Path:
    """Return the directory holding the per-slot lock dirs.

    Resolved fresh on every call so a test or caller that repoints
    ``COORDINATOR_SETTINGS_HOME`` is honoured, matching ``suite_mutex.lock_path``.
    """
    return settings_home() / _SLOTS_DIRNAME


def slot_path(index: int) -> Path:
    return slots_dir() / f"slot-{index}.lock"


def _holder_of(path: Path) -> Optional[dict]:
    """Return the slot's holder, applying this module's tighter TTL.

    Delegates to ``suite_mutex.holder`` for the atomic-mkdir, metadata and
    liveness semantics, then applies ``SLOT_STALE_TTL_SECS`` on top — the one
    policy this module does not inherit. Never raises.
    """
    try:
        meta = suite_mutex.holder(path=path)
    except Exception as exc:
        _LOG.warning("tier_t_slots: holder read failed for %s: %s", path, exc)
        return None
    if meta is None:
        return None

    age = suite_mutex._age_secs(path, meta)
    if age is not None and age > SLOT_STALE_TTL_SECS:
        suite_mutex._reclaim(path, f"tier-t slot age {age:.0f}s exceeds {SLOT_STALE_TTL_SECS:.0f}s", meta)
        return None
    return meta


def occupancy() -> Tuple[int, int, List[dict]]:
    """``(taken, K, holders)``: every held slot, including measured-admission slots past K."""
    cap = slot_cap()
    holders: List[dict] = []
    try:
        for i in range(max(cap, _MEASURED_SLOT_CEILING)):
            meta = _holder_of(slot_path(i))
            if meta is not None:
                holders.append(dict(meta, slot=i))
    except Exception as exc:
        _LOG.warning("tier_t_slots: occupancy() swallowed an unexpected error: %s", exc)
    return len(holders), cap, holders


def free_slots() -> int:
    taken, cap, _ = occupancy()
    return max(0, cap - taken)


def owner_id() -> str:
    return suite_mutex.mutex_owner(_OWNER_PREFIX)


class Slot(NamedTuple):
    """A held slot. ``run`` names the capacity booking (None on the unmeasured path); ``sampler``
    tracks the subject tree's peak resident memory until release."""

    index: int
    token: str
    owner: str
    run: Optional[str] = None
    sampler: Any = None


def suite_mutex_blocker() -> Optional[dict]:
    """Return the foreign suite-mutex holder that blocks slot acquisition, else None.

    A holder that is this process or one of its ancestors is the caller's own
    run and never blocks. ``suite_mutex.holder`` has already reclaimed a dead,
    reused or heartbeat-stale holder, so a dict here is a live foreign run.
    Never raises: an unreadable mutex blocks nothing.
    """
    try:
        meta = suite_mutex.holder()
        if meta is None:
            return None
        if suite_mutex._holder_is_self_or_ancestor(int(meta.get("pid") or 0)):
            return None
        return meta
    except Exception as exc:
        _LOG.warning("tier_t_slots: suite-mutex read failed, not blocking: %s", exc)
        return None


def _suite_mutex_blocks() -> bool:
    return suite_mutex_blocker() is not None


def acquire_slot(owner: str, cmd: str, timeout: float = 0.0, *,
                 pid: Optional[int] = None) -> Optional[Slot]:
    """Take a free slot, waiting up to ``timeout`` seconds.

    Waits (never takes a slot) while a foreign session holds the suite mutex,
    so scoped runs queue behind a suite run instead of stacking on it.
    """
    import os
    import time

    subject = pid if pid is not None else os.getpid()
    deadline = time.monotonic() + max(0.0, timeout)
    interval = 0.1
    while True:
        if not _suite_mutex_blocks():
            slot: Optional[Slot] = None
            measured = _measured_context()
            decided = False
            if measured is not None:
                slot, decided = _acquire_measured(owner, cmd, pid, subject, *measured)
            if slot is None and not decided:
                slot = _acquire_fixed_k(owner, cmd, pid, subject)
            if slot is not None:
                return slot

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        time.sleep(min(interval, remaining))
        interval = min(interval * 1.5, 5.0)


def _measured_context() -> Optional[Tuple[dict, dict]]:
    """``(sample, peak)`` when a ``"tier-t"`` peak and a fresh local capacity sample both exist."""
    try:
        from coordinator_core.group_em import job_peaks
        from coordinator_core.testing import suite_admission

        peak = job_peaks.peak(TIER_T_JOB_TYPE)
        sample = suite_admission._local_sample()
        if peak is not None and suite_admission._is_measured(sample, peak, None):
            return sample, peak
    except Exception as exc:
        _LOG.warning("tier_t_slots: measured context unreadable, using the fixed bound: %s", exc)
    return None


def _free_slot_path(index: int) -> Optional[Path]:
    path = slot_path(index)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    return None if _holder_of(path) is not None else path


def _start_sampler(subject: int) -> Any:
    try:
        from coordinator_core.testing import suite_admission

        sampler = suite_admission._PeakSampler(subject)
        sampler.start()
        return sampler
    except Exception as exc:
        _LOG.warning("tier_t_slots: peak sampler did not start: %s", exc)
        return None


def _acquire_fixed_k(owner: str, cmd: str, pid: Optional[int], subject: int) -> Optional[Slot]:
    """Unmeasured admission: at most K slots held at once, taking the first free one."""
    taken, cap, _ = occupancy()
    if taken >= cap:
        return None
    for i in range(cap):
        path = _free_slot_path(i)
        if path is None:
            continue
        token = f"{owner}#{uuid.uuid4().hex}"
        try:
            if suite_mutex.acquire(token, cmd, 0.0, pid=pid, path=path):
                return Slot(index=i, token=token, owner=owner, sampler=_start_sampler(subject))
        except Exception as exc:
            _LOG.warning("tier_t_slots: acquire attempt failed on slot %d: %s", i, exc)
    return None


def _acquire_measured(
    owner: str, cmd: str, pid: Optional[int], subject: int, sample: dict, peak: dict
) -> Tuple[Optional[Slot], bool]:
    """Measured admission: lock a free slot, then book ``peak`` through ``capacity_admit``.

    Returns ``(slot, decided)``. ``decided`` is True when the capacity ledger answered (a grant, or
    a refusal that holds no lock), and False when it was unusable so the caller falls back to the
    fixed bound. A refusal releases its lock before returning.
    """
    from coordinator_core.group_em import capacity_admit

    for i in range(_MEASURED_SLOT_CEILING):
        path = _free_slot_path(i)
        if path is None:
            continue
        token = f"{owner}#{uuid.uuid4().hex}"
        try:
            if not suite_mutex.acquire(token, cmd, 0.0, pid=pid, path=path):
                continue
        except Exception as exc:
            _LOG.warning("tier_t_slots: acquire attempt failed on slot %d: %s", i, exc)
            continue
        run = f"{_OWNER_PREFIX}:{owner}:{i}"
        try:
            reply = capacity_admit.admit(run, TIER_T_JOB_TYPE, sample, peak, pid=subject, owner_sid=owner)
        except Exception as exc:
            _LOG.warning("tier_t_slots: capacity admit failed: %s", exc)
            reply = {"grant": False, "recorded": False}
        if reply.get("grant") is True and reply.get("recorded") is True:
            return Slot(index=i, token=token, owner=owner, run=run, sampler=_start_sampler(subject)), True
        try:
            suite_mutex.release(token, path=path)
        except Exception as exc:
            _LOG.warning("tier_t_slots: release of refused slot %d failed: %s", i, exc)
        return None, reply.get("recorded") is True
    return None, True


def _drop_booking(run: str) -> None:
    """Remove ``run``'s grant row so a finished scoped run stops charging the box."""
    from coordinator_core.group_em import capacity_admit
    from coordinator_core.group_em.atomic_record import holder_lock

    path = capacity_admit.grants_path()
    with holder_lock(path, timeout=capacity_admit._LOCK_TIMEOUT_S):
        rows = capacity_admit._rows(path)
        kept = [r for r in rows if r.get("run") != run]
        if len(kept) != len(rows):
            capacity_admit._write_rows(path, kept)


def release_slot(slot: Slot) -> None:
    """Free ``slot``, drop its capacity booking and record its subject tree's measured peak."""
    peak_ram_mb = 0.0
    if slot.sampler is not None:
        try:
            peak_ram_mb = float(slot.sampler.stop())
        except Exception as exc:
            _LOG.warning("tier_t_slots: peak sampler stop failed: %s", exc)
    try:
        suite_mutex.release(slot.token, path=slot_path(slot.index))
    except Exception as exc:
        _LOG.warning("tier_t_slots: release of slot %d failed: %s", slot.index, exc)
    if slot.run is not None:
        try:
            _drop_booking(slot.run)
        except Exception as exc:
            _LOG.warning("tier_t_slots: booking drop for %s failed: %s", slot.run, exc)
    if peak_ram_mb > 0:
        try:
            from coordinator_core.group_em import job_peaks

            job_peaks.record(TIER_T_JOB_TYPE, {"ram_mb": peak_ram_mb})
        except Exception as exc:
            _LOG.warning("tier_t_slots: peak record failed: %s", exc)


@contextmanager
def held_slot(owner: str, cmd: str, timeout: float = 0.0, *,
              pid: Optional[int] = None) -> Iterator[Optional[Slot]]:
    slot = acquire_slot(owner, cmd, timeout, pid=pid)
    try:
        yield slot
    finally:
        if slot is not None:
            release_slot(slot)
