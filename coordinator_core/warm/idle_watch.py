"""coordinator_core.warm.idle_watch -- skip an idle-tick leg when nothing it read has changed.

A leg runs inside ``GATE.run(key, fn, now)`` and records what its answer depends on:
stat signatures of each path it reads, the earliest moment time alone could change
the answer, and processes whose death could change it. The next call stats those
paths and probes those pids; with no difference and no deadline passed, fn is not
called and the recorded busy answer is returned.

A run is never skipped next time when it recorded nothing, raised, called
``note_unknown``, noted a path modified within ``RECENT_MTIME_NS`` of its stat, or
when ``now`` went backwards. The ``note_*`` calls outside ``GATE.run`` do nothing.
The recorder is thread-local: call ``GATE.run`` on the thread that does the reads.
"""

from __future__ import annotations

import os
import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Hashable, Optional, Tuple

RECENT_MTIME_NS = 2_000_000_000

Signature = Optional[Tuple[int, int, int, int]]


def _pid_alive(pid: int) -> bool:
    """The workflow-fire spawn-free liveness probe."""
    from coordinator_core.ops.workflow_fire import fire

    return fire._pid_alive(pid)


def _pid_birth(pid: int) -> Optional[float]:
    """Creation time of pid, or None when unreadable."""
    from coordinator_core.ops.workflow_fire import fire

    return fire._pid_birth(pid)


def _now_ns() -> int:
    import time

    return time.time_ns()


def _signature(path: str) -> Signature:
    """Stat signature; None for a missing path. Any other failure raises OSError."""
    try:
        st = os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return None
    return (st.st_mtime_ns, st.st_ctime_ns, st.st_size, st.st_ino)


@dataclass
class _Recording:
    paths: Dict[str, Signature] = field(default_factory=dict)
    due: Optional[float] = None
    pids: Dict[int, Tuple[bool, Optional[float]]] = field(default_factory=dict)
    busy: bool = False
    unknown: bool = False
    hot: bool = False

    def merge(self, other: "_Recording") -> None:
        for path, sig in other.paths.items():
            self.paths.setdefault(path, sig)
        if other.due is not None:
            self.due = other.due if self.due is None else min(self.due, other.due)
        for pid, state in other.pids.items():
            self.pids.setdefault(pid, state)
        self.busy = self.busy or other.busy
        self.unknown = self.unknown or other.unknown
        self.hot = self.hot or other.hot


@dataclass
class _Stored:
    recording: _Recording
    last_now: float


class WatchGate:
    """Per-key skip gate; stored watches are shared across threads, recorders are thread-local."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._stored: Dict[Hashable, _Stored] = {}
        self._local = threading.local()

    def _stack(self) -> list:
        stack = getattr(self._local, "stack", None)
        if stack is None:
            stack = []
            self._local.stack = stack
        return stack

    def _current(self) -> Optional[_Recording]:
        stack = self._stack()
        return stack[-1] if stack else None

    def note_path(self, path: Any) -> None:
        """Stat path now, before the caller reads it; the first stat of a path in a run wins."""
        rec = self._current()
        if rec is None:
            return
        key = os.fspath(path)
        if key in rec.paths:
            return
        try:
            sig = _signature(key)
        except OSError:
            rec.unknown = True
            return
        rec.paths[key] = sig
        if sig is not None and abs(_now_ns() - sig[0]) < RECENT_MTIME_NS:
            rec.hot = True

    def note_due(self, epoch: float) -> None:
        """Keep the earliest moment at which time alone could change the answer."""
        rec = self._current()
        if rec is None:
            return
        rec.due = epoch if rec.due is None else min(rec.due, epoch)

    def note_pid(self, pid: int, birth: Optional[float] = None) -> None:
        """Watch a process whose death could change the answer; birth guards pid reuse."""
        rec = self._current()
        if rec is None or pid in rec.pids:
            return
        try:
            alive = _pid_alive(pid)
        except Exception:  # noqa: BLE001
            rec.unknown = True
            return
        rec.pids[pid] = (alive, birth)

    def note_busy(self) -> None:
        """Pending work holds the engine; a skipped run repeats this answer."""
        rec = self._current()
        if rec is not None:
            rec.busy = True

    def note_unknown(self) -> None:
        """This run cannot be skipped next time."""
        rec = self._current()
        if rec is not None:
            rec.unknown = True

    def bound_unknown(self, paths: Any, due: float) -> None:
        """Turn this run's `unknown` into a watch of `paths` and a recheck at `due`; for a run whose unwatchable state
        (a clock, a process, a window) may be re-read at `due` instead of every pass. A no-op when the run recorded no
        unknown; a path that cannot be statted keeps it unknown."""
        rec = self._current()
        if rec is None or not rec.unknown:
            return
        rec.unknown = False
        for path in paths:
            self.note_path(path)
        self.note_due(due)

    def _unchanged(self, stored: _Stored, now: float) -> bool:
        rec = stored.recording
        if rec.unknown or rec.hot:
            return False
        if not (rec.paths or rec.due is not None or rec.pids):
            return False
        if now < stored.last_now:
            return False
        if rec.due is not None and now >= rec.due:
            return False
        for path, sig in rec.paths.items():
            try:
                if _signature(path) != sig:
                    return False
            except OSError:
                return False
        for pid, (was_alive, birth) in rec.pids.items():
            try:
                alive = _pid_alive(pid)
                if alive != was_alive:
                    return False
                if alive and birth is not None:
                    current = _pid_birth(pid)
                    if current is None:
                        return False
                    from coordinator_core.warm.owner_liveness import OWNER_BIRTH_TOLERANCE_S

                    if abs(current - birth) > OWNER_BIRTH_TOLERANCE_S:
                        return False
            except Exception:  # noqa: BLE001
                return False
        return True

    def would_skip(self, key: Hashable, now: float) -> bool:
        """True when ``run(key, fn, now)`` would skip fn; stats the watch, changes nothing."""
        with self._lock:
            stored = self._stored.get(key)
        return stored is not None and self._unchanged(stored, now)

    def run(self, key: Hashable, fn: Callable[[], Any], now: float) -> bool:
        """Skip fn when its recorded watch is unchanged (returning the recorded busy answer), else call it."""
        with self._lock:
            stored = self._stored.get(key)
        stack = self._stack()
        if stored is not None and self._unchanged(stored, now):
            with self._lock:
                self._stored[key] = _Stored(stored.recording, now)
            if stack:
                stack[-1].merge(stored.recording)
            return stored.recording.busy
        rec = _Recording()
        stack.append(rec)
        try:
            result = fn()
        except BaseException:
            stack.pop()
            with self._lock:
                self._stored.pop(key, None)
            if stack:
                stack[-1].unknown = True
            raise
        stack.pop()
        with self._lock:
            self._stored[key] = _Stored(rec, now)
        if stack:
            stack[-1].merge(rec)
        return bool(result)

    def retain(self, keep: Callable[[Hashable], bool]) -> None:
        """Drop every stored key for which keep(key) is false (repos no longer served)."""
        with self._lock:
            for key in [k for k in self._stored if not keep(k)]:
                del self._stored[key]

    def reset_for_test(self) -> None:
        with self._lock:
            self._stored.clear()
        self._local = threading.local()


GATE = WatchGate()


def note_path(path: Any) -> None:
    GATE.note_path(path)


def note_due(epoch: float) -> None:
    GATE.note_due(epoch)


def note_pid(pid: int, birth: Optional[float] = None) -> None:
    GATE.note_pid(pid, birth)


def note_busy() -> None:
    GATE.note_busy()


def note_unknown() -> None:
    GATE.note_unknown()


def bound_unknown(paths: Any, due: float) -> None:
    GATE.bound_unknown(paths, due)
