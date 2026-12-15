"""Suite admission: measured box headroom plus per-resource exclusion.

A suite run holds one exclusive resource per git worktree (plus any declared native store) and is
admitted on measured headroom, instead of queueing behind one machine-wide lock. ``resource_key``
names the resources a run holds, ``held`` locks them (``suite_mutex`` resource locks, sorted so two
callers never deadlock) and then books the measured peak through ``capacity_admit``, and
``holder_for`` reports who already holds them. A live legacy machine-wide lock blocks every
resource. A refused run never holds a lock while it backs off; ``admitted`` is True only while the
booking and every lock are both held. Unmeasured work (no peak, or no fresh sample) is admitted
only when no other suite booking is live, serialized by one extra lock.
"""

from __future__ import annotations

import os
import re
import sys
import threading
import time
from contextlib import AbstractContextManager, ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Generator, Optional, Sequence

from coordinator_core.group_em import capacity_admit, capacity_record, job_peaks
from coordinator_core.testing import suite_mutex

__all__ = [
    "Admission", "RESOURCE_CLASSES", "class_resources", "held", "holder_for", "holder_text", "job_type",
    "refusal_text", "resource_key", "resource_key_at_root",
]

RESOURCE_CLASSES = ("editor", "gpu")
SUITE_JOB_PREFIX = "suite:"
UNMEASURED_RESOURCE = "suite-admission:unmeasured"
_PEAK_AXES = ("ram_mb", "vram_mib", "cores")
_SAMPLE_INTERVAL_S = 1.0
_BACKOFF_INITIAL_S = 0.1
_BACKOFF_FACTOR = 1.5
_BACKOFF_MAX_S = 5.0
# The unmeasured fallback books a zero-peak row; this sample only lets that row through decide().
_UNMEASURED_RAM_MB = 1e15
_UNMEASURED_DECLARED = {"ram_mb": 0.0}


@dataclass(frozen=True)
class Admission:
    """Outcome of one ``held`` entry.

    ``admitted`` is True only when both the measured booking and every resource lock are held.
    ``wait`` is None when admitted; when the run was refused on measured headroom it is
    ``{short, headroom, peak_basis, box_id}`` where ``short`` holds the ``capacity_admit`` rows
    (``{resource, need, free}`` or a ``{resource: "measurement", reason}`` row). ``holders`` lists
    the live holder records (``suite_mutex.holder`` shape) that blocked the run, else empty.
    """

    admitted: bool
    wait: Optional[dict] = None
    holders: list = field(default_factory=list)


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


def refusal_text(admission: "Admission", wait_secs: float) -> str:
    """The exit-75 refusal line: the blocking holder, else the short measured axes."""
    tail = "waited %ds; suite not run (exit %d)" % (int(wait_secs), suite_mutex.EX_TEMPFAIL)
    if admission.holders:
        holder = admission.holders[0]
        return "[REFUSED] suite mutex held by %s (%s); %s" % (holder.get("owner", "unknown"), holder_text(holder), tail)
    short = (admission.wait or {}).get("short") or []
    names = ", ".join(str(row.get("resource", "?")) for row in short) or "unknown"
    detail = "; ".join(
        "%s: need %s, free %s" % (row.get("resource", "?"), row.get("need", "?"), row.get("free", "?"))
        if "need" in row
        else "%s: %s" % (row.get("resource", "?"), row.get("reason", "unavailable"))
        for row in short
    )
    return "[REFUSED] box headroom short on %s; %s%s" % (names, tail, " [%s]" % detail if detail else "")


def holder_for(resources: Sequence[str]) -> Optional[dict]:
    """Any live holder of one of ``resources``, or of the legacy machine-wide lock; None when free.

    The record is the ``suite_mutex.holder`` shape (``owner``, ``pid``, ``cmd``, ...) plus
    ``resource`` (the held resource, None for the legacy lock) and ``legacy`` (True only for the
    legacy lock). The legacy holder is checked first. Never raises.
    """
    try:
        legacy = suite_mutex.legacy_blocker()
        if legacy is not None:
            return {**legacy, "resource": None, "legacy": True}
        for resource in sorted(set(resources)):
            current = suite_mutex.holder(path=suite_mutex.lock_path(resource))
            if current is not None:
                return {**current, "resource": resource, "legacy": False}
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


def _other_suite_booking(run: str) -> Optional[dict]:
    """A live pid-booked suite grant other than ``run``'s, else None."""
    for row in capacity_admit.read_booked():
        job_type = row.get("job_type")
        if (
            row.get("run") != run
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


def _admit(
    run: str, job_type: str, owner: str, pid: int, declared: Optional[dict], sample: dict, peak: Optional[dict]
) -> tuple[bool, dict]:
    """One admit attempt; ``(granted, wait_row)``. Granted only on a recorded grant row."""
    try:
        if _is_measured(sample, peak, declared):
            reply = capacity_admit.admit(
                run, job_type, sample, peak, declared=declared, pid=pid, owner_sid=owner
            )
        else:
            other = _other_suite_booking(run)
            if other is not None:
                return False, {
                    "short": [{"resource": "unmeasured", "reason": "suite_booking_live", "run": other.get("run")}],
                    "headroom": {},
                    "peak_basis": None,
                    "box_id": sample.get("box_id"),
                }
            synthetic = {"box_id": sample.get("box_id"), "ram_avail_mb": _UNMEASURED_RAM_MB}
            reply = capacity_admit.admit(
                run, job_type, synthetic, None, declared=_UNMEASURED_DECLARED, pid=pid, owner_sid=owner
            )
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
) -> Generator[Admission]:
    names = sorted({r for r in resources})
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

        sample = _local_sample()
        peak = job_peaks.peak(job_type)
        order = sorted({*names, *(() if _is_measured(sample, peak, declared) else (UNMEASURED_RESOURCE,))})
        attempt = ExitStack()
        blocked: Optional[str] = None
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

        # A legacy holder may have appeared while the locks were taken.
        legacy = suite_mutex.legacy_blocker()
        if legacy is not None and legacy.get("owner") != owner:
            attempt.close()
            continue

        granted, wait = _admit(run, job_type, owner, pid, declared, sample, peak)
        if granted:
            stack = attempt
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
        yield Admission(admitted=True)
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
) -> AbstractContextManager[Admission]:
    """Context manager admitting ``owner``'s run of ``cmd`` on measured headroom and locking ``resources``.

    Yields an ``Admission``; ``admitted`` is False on a measured shortage or a contended resource,
    and the caller decides whether that is fatal. ``pid`` is the subject process the booking and
    the locks are judged against; ``timeout`` bounds the wait (0 is one non-blocking attempt). Each
    attempt locks every resource in sorted order, then books the peak of ``job_type`` (the
    ``job_peaks`` measurement, else ``declared``); a refusal releases the locks before backing off.
    With neither a peak nor a fresh sample the run books zero and is admitted only when no other
    suite booking is live. On exit the locks are released in reverse and the subject tree's peak
    resident memory is recorded under ``job_type``; the booking lapses once ``pid`` is gone. Never
    admitted unless both the booking and the locks are held.
    """
    return _held(
        owner, cmd, resources=resources, job_type=job_type, pid=pid, timeout=timeout, declared=declared
    )
