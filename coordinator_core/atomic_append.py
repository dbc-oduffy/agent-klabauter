"""
coordinator_core.atomic_append — the one atomic-multi-process-append
primitive, shared by every caller that needs it.

Purpose: three independent modules (coordinator_core.telemetry.op_latency,
coordinator_core.benchmarks.ambient_sampler,
coordinator_core.install.resolution_journal) each need to append one
pre-encoded JSONL line to a shared sink from possibly-concurrent processes,
without ever losing or interleaving a line. coordinator_core.telemetry's own
concurrency test reproduced LIVE that plain ``os.open(path, os.O_APPEND |
os.O_CREAT | os.O_WRONLY)`` does NOT give this guarantee on Windows (see
``_open_append_fd_windows``'s negative-spec below) — that fix belongs in
exactly one place, not three independent copies of it, per this repo's
never-invent-a-second-mechanism doctrine.

Home: this module sits at ``coordinator_core`` top level, sibling to both
``coordinator_core.install`` and ``coordinator_core.telemetry``/
``coordinator_core.benchmarks``, rather than inside either. At the time this
module was authored there was no existing import edge between
``coordinator_core.install`` and ``coordinator_core.telemetry`` in either
direction — but ``install`` is a leaf-consumer package (writers declare a
``WRITE_SURFACE`` and get consumed by the orchestrator) and must never
depend on ``telemetry``/``benchmarks``, which are standalone measurement
instruments with their own negative-specs. Parenting the primitive under
either sibling would make the OTHER sibling's import of it look like (and
risk becoming) a layering inversion; a shared top-level module has no such
direction to get wrong.

Negative-spec (hard-won, Windows):
    The Win32 CRT emulates ``os.open(..., os.O_APPEND)`` by seeking to EOF
    and then writing — it does NOT map to the kernel's atomic
    FILE_APPEND_DATA semantics the way POSIX O_APPEND does. Two processes
    can seek to the same EOF offset and one write silently clobbers the
    other's bytes, with NO exception raised on either side. Reproduced
    live: 4 spawn-context processes each appending 25 lines landed 94-99
    lines, never 100, with every surviving line intact (never garbled) —
    the fingerprint of a lost write, not a torn one. POSIX O_APPEND remains
    genuinely atomic for a single small write and is used unmodified there.
"""

from __future__ import annotations

import atexit
import os
import queue
import sys
import threading
import time
from pathlib import Path
from typing import Callable

IS_WINDOWS = os.name == "nt"

#: One telemetry line takes ms; a write still pending here is wedged, not slow.
APPEND_DEADLINE_SECS = 0.2
#: Default caller wait of a non-droppable append; the write itself is never bounded. Pass ``wait_secs=None`` to wait indefinitely.
RECORD_WAIT_SECS = 0.25
_DEFAULT_WAIT: "object" = object()
_DEFAULT_MODE = 0o644
_WRITER_IDLE_SECS = 5.0
_registry_lock = threading.Lock()
#: Steady-state live writer threads never exceed this, however many distinct sinks are appended to.
#: A worker inside one write for longer than APPEND_DEADLINE_SECS is wedged and stops counting against it,
#: so wedged sinks never starve the others; ``_OVERFLOW_MAX`` caps how many wedged workers are discounted.
_POOL_MAX = 8
_OVERFLOW_MAX = 32
#: Sink -> ``time.monotonic()`` when its worker entered the current write.
_busy_since: "dict[str, float]" = {}
#: ``time.monotonic()`` the earliest pending rescue timer fires; ``inf`` when none.
_rescue_due = float("inf")
_WRITER_NAME_PREFIX = "atomic-append-writer:"
#: Sink -> its pending jobs; present exactly while one worker owns or is queued to own the sink, which is what serialises a sink.
_writers: "dict[str, queue.SimpleQueue]" = {}
_ready: "queue.SimpleQueue[str]" = queue.SimpleQueue()
_pending_ready = 0
_idle_workers = 0
_worker_count = 0
_in_flight: "dict[str, int]" = {}
_stalled: "dict[str, float]" = {}
#: Max retained lines held in memory across all stalled sinks; past it a line is dropped and counted.
_RETAIN_MAX = 256
_held: "dict[str, list[bytes]]" = {}
_held_dropped: "dict[str, int]" = {}


_forwarder: "Callable[[str, bytes, bool], None] | None" = None
_forwarded_drops = 0
_drops_lock = threading.Lock()


def set_forwarder(put: "Callable[[str, bytes, bool], None] | None") -> None:
    """Route droppable lines to ``put(sink, encoded, retain)`` instead of opening the sink; ``None`` restores in-process writes.

    ``put`` must not block (pass a ``put_nowait``). Non-droppable ``append_line`` ignores it.
    """
    global _forwarder
    _forwarder = put


def forwarded_drops() -> int:
    """Lines dropped because the forwarder's ``put`` raised (``queue.Full`` or otherwise)."""
    return _forwarded_drops


def _forward(sink_str: str, encoded: bytes, retain: bool) -> bool:
    """True when a forwarder owns the line (delivered or dropped and counted); never raises."""
    global _forwarded_drops
    put = _forwarder
    if put is None:
        return False
    try:
        put(sink_str, encoded, retain)
    except Exception:
        with _drops_lock:
            _forwarded_drops += 1
    return True


def _open_append_fd_windows(path: str, share_delete: bool = True) -> int:
    """Open ``path`` for atomic multi-process append on Windows, returning a Python fd.

    The correct fix (and the one Win32 itself documents as atomic for
    concurrent appenders) is to open the handle directly via CreateFileW
    with ``dwDesiredAccess = FILE_APPEND_DATA`` (not GENERIC_WRITE) rather
    than going through the CRT's O_APPEND emulation. The handle is opened
    through the builtin ``_winapi`` (never ``ctypes``: its import costs a cold
    hook ~9ms on every telemetry append) and adapted to a normal Python fd via
    ``msvcrt.open_osfhandle`` so the rest of this module (``os.write``,
    ``os.close``) stays platform-uniform. See this module's docstring for
    the negative-spec this fixes.

    ``share_delete=False`` makes a rename or delete of ``path`` fail while this handle is open.
    """
    import _winapi
    import msvcrt

    GENERIC_READ = 0x80000000
    FILE_APPEND_DATA = 0x0004
    FILE_SHARE_READ = 0x00000001
    FILE_SHARE_WRITE = 0x00000002
    FILE_SHARE_DELETE = 0x00000004
    OPEN_ALWAYS = 4
    FILE_ATTRIBUTE_NORMAL = 0x80

    handle = _winapi.CreateFile(
        path,
        FILE_APPEND_DATA | GENERIC_READ,
        FILE_SHARE_READ | FILE_SHARE_WRITE | (FILE_SHARE_DELETE if share_delete else 0),
        0,
        OPEN_ALWAYS,
        FILE_ATTRIBUTE_NORMAL,
        0,
    )
    return msvcrt.open_osfhandle(int(handle), os.O_APPEND)


#: Scheduler yields a fresh sink gets when the stall window is spent, so a healthy sink is not dropped before its writer thread runs.
_FRESH_SINK_YIELDS = 5


def _hold_locked(sink_str: str, encoded: bytes) -> None:
    """Park ``encoded`` until ``sink_str``'s writer returns; caller holds ``_registry_lock``."""
    if sum(len(v) for v in _held.values()) >= _RETAIN_MAX:
        _held_dropped[sink_str] = _held_dropped.get(sink_str, 0) + 1
    else:
        _held.setdefault(sink_str, []).append(encoded)


def _release_held(sink_str: str, held: "list[bytes]", dropped: int) -> None:
    """Re-enqueue lines held for a recovered sink; a full drain queue drops and counts them."""
    q = _queue
    for encoded in held:
        try:
            if q is None:
                raise queue.Full
            q.put_nowait((sink_str, encoded, True))
        except queue.Full:
            dropped += 1
    if dropped:
        try:
            sys.stderr.write(f"atomic_append: {dropped} retained lines dropped for stalled sink: {sink_str}\n")
        except Exception:
            pass


def append_line(
    sink: "Path | str", encoded: bytes, droppable: bool = False, *, hold: bool = False,
    wait_secs: "float | None | object" = _DEFAULT_WAIT, mode: int = _DEFAULT_MODE, share_delete: bool = True,
) -> "bool | None":
    """Atomically append ``encoded`` (already newline-terminated) to ``sink``.

    A single write of one pre-encoded line, using the platform's genuinely
    atomic append primitive — plain ``O_APPEND`` on POSIX (real kernel
    atomicity), ``FILE_APPEND_DATA`` via ``CreateFileW`` on Windows (see
    ``_open_append_fd_windows`` for why plain ``os.open(..., O_APPEND)`` is
    NOT safe there) — so concurrent appenders across processes never
    interleave-corrupt OR silently clobber a line. No read-modify-write, no
    lock file.

    Callers are responsible for creating ``sink``'s parent directory first
    and for swallowing any exception this raises if their own failure
    posture requires it — this function itself does not swallow, so a
    concurrency test can observe a real failure if the atomicity guarantee
    is ever violated.

    The write runs on a bounded pool of daemon writer threads, one at a time per sink. A record line (a run note, a
    ledger row) is never dropped: the caller waits ``RECORD_WAIT_SECS`` by default,
    then gets ``False`` and the job stays queued to land, in order, once the sink's
    writer returns. A failure raised after that wait is not seen by the caller.

    ``droppable=True`` is for telemetry only: the caller waits
    ``APPEND_DEADLINE_SECS``; on expiry the sink is marked stalled, one stderr
    line names it, and the line is dropped without raising; later droppable
    calls to that sink drop at once until its writer returns. An error raised
    inside the deadline is re-raised here.

    ``hold=True`` (with ``droppable``) is for the drain worker: a line arriving while
    the sink is already stalled is parked in memory, bounded by ``_RETAIN_MAX``, and
    re-enqueued when the sink's writer returns.

    ``wait_secs`` (non-droppable only) bounds the caller's wait without bounding the
    write: past it the call returns ``False`` and the job stays queued, so the line
    still lands, in order, once the sink's writer returns. ``True`` means it landed.
    Omitted it is ``RECORD_WAIT_SECS``; ``None`` waits indefinitely.

    ``mode`` is the POSIX permission a missing sink is created with, under the umask; Windows ignores it.

    ``share_delete=False`` is for a sink its consumer renames and then reads: on Windows the rename fails while
    the append is open, so the line cannot land in a file already read. POSIX ignores it.

    A forwarded or held line carries neither option, so ``droppable`` with either one raises ``ValueError``.
    """
    global _pending_ready
    sink_str = str(sink)
    opts: "dict[str, object]" = {}
    if mode != _DEFAULT_MODE:
        opts["mode"] = mode
    if not share_delete:
        opts["share_delete"] = False
    if droppable and opts:
        raise ValueError(f"a droppable append takes no {'/'.join(opts)}")
    if droppable and _forward(sink_str, encoded, hold):
        return
    job = _Job(encoded)
    job.opts = opts
    with _registry_lock:
        if droppable and sink_str in _stalled:
            if hold:
                _hold_locked(sink_str, encoded)
            return
        w = _writers.get(sink_str)
        if w is None:
            w = _writers[sink_str] = queue.SimpleQueue()
            w.put(job)
            _pending_ready += 1
            _ready.put(sink_str)
            _ensure_worker_locked()
        else:
            w.put(job)
        budget = APPEND_DEADLINE_SECS
        if _stalled:
            budget = max(0.0, APPEND_DEADLINE_SECS - (time.monotonic() - min(_stalled.values())))
    if not droppable:
        if not job.done.wait(RECORD_WAIT_SECS if wait_secs is _DEFAULT_WAIT else wait_secs):
            return False
        if job.error is not None:
            raise job.error
        return True
    if budget <= 0.0:
        for _ in range(_FRESH_SINK_YIELDS):
            if job.done.is_set():
                break
            time.sleep(0)
    if job.done.wait(budget):
        if job.error is not None:
            raise job.error
        return
    with _registry_lock:
        if not job.done.is_set():
            _stalled[sink_str] = time.monotonic()
            first = True
        else:
            first = False
    if first:
        try:
            sys.stderr.write(f"atomic_append: sink stalled past {APPEND_DEADLINE_SECS}s, line dropped: {sink_str}\n")
        except Exception:
            pass
    elif job.error is not None:
        raise job.error


class _Job:
    __slots__ = ("encoded", "done", "error", "opts")

    def __init__(self, encoded: bytes) -> None:
        self.encoded = encoded
        self.opts: "dict[str, object]" = {}
        self.done = threading.Event()
        self.error: "BaseException | None" = None


def _write_once(sink_str: str, encoded: bytes, mode: int = _DEFAULT_MODE, share_delete: bool = True) -> None:
    if IS_WINDOWS:
        fd = _open_append_fd_windows(sink_str) if share_delete else _open_append_fd_windows(sink_str, False)
    else:
        fd = os.open(sink_str, os.O_APPEND | os.O_CREAT | os.O_WRONLY, mode)
    try:
        view = memoryview(encoded)
        while view:
            n = os.write(fd, view)
            view = view[n:]
    finally:
        os.close(fd)


def _pool_capacity_locked() -> int:
    """Workers that may still start: the pool bound, plus one per worker wedged past the deadline."""
    now = time.monotonic()
    wedged = sum(1 for t in _busy_since.values() if now - t > APPEND_DEADLINE_SECS)
    return _POOL_MAX + min(wedged, _OVERFLOW_MAX) - _worker_count


def _start_worker_locked() -> None:
    global _worker_count
    _worker_count += 1
    threading.Thread(
        target=_pool_worker, daemon=True, name=f"{_WRITER_NAME_PREFIX}pool-{_worker_count}",
    ).start()


def _ensure_worker_locked() -> None:
    """Start a pool worker when a ready sink has no idle worker and capacity allows; caller holds ``_registry_lock``.

    A saturated pool whose writers are not yet past the deadline arms a one-shot rescue, so a sink queued
    behind wedged writers is picked up once they cross it.
    """
    global _rescue_due
    if _pending_ready <= _idle_workers:
        return
    if _pool_capacity_locked() > 0:
        _start_worker_locked()
    else:
        # Only writers not yet past the deadline can still free capacity; already-wedged ones would re-arm at 10ms.
        now = time.monotonic()
        remaining = [APPEND_DEADLINE_SECS - (now - t) for t in _busy_since.values() if now - t <= APPEND_DEADLINE_SECS]
        if not remaining:
            return
        delay = min(remaining) + 0.01
        if now + delay >= _rescue_due:
            return
        _rescue_due = now + delay
        timer = threading.Timer(delay, _rescue)
        timer.daemon = True
        timer.name = "atomic-append-rescue"
        timer.start()


def _rescue() -> None:
    global _rescue_due
    with _registry_lock:
        _rescue_due = float("inf")
        spawn = min(_pending_ready - _idle_workers, _pool_capacity_locked())
        for _ in range(max(0, spawn)):
            _start_worker_locked()
        if _pending_ready > _idle_workers:
            _ensure_worker_locked()


def _pool_worker() -> None:
    """Take ready sinks and drain each to empty; exits after ``_WRITER_IDLE_SECS`` with nothing ready.

    The thread is named for the sink it is writing, so a wedged write is attributable.
    """
    global _worker_count, _idle_workers, _pending_ready
    thread = threading.current_thread()
    pool_name = thread.name
    try:
        while True:
            with _registry_lock:
                if _pool_capacity_locked() < 0:
                    _worker_count -= 1
                    return
                _idle_workers += 1
            try:
                sink_str = _ready.get(timeout=_WRITER_IDLE_SECS)
            except queue.Empty:
                with _registry_lock:
                    _idle_workers -= 1
                    if _pending_ready == 0:
                        _worker_count -= 1
                        return
                continue
            with _registry_lock:
                _idle_workers -= 1
                _pending_ready -= 1
                q = _writers.get(sink_str)
            if q is not None:
                thread.name = f"{_WRITER_NAME_PREFIX}{sink_str}"
                try:
                    _writer_loop(sink_str, q)
                finally:
                    thread.name = pool_name
    except BaseException:
        with _registry_lock:
            _worker_count -= 1
        raise


def _writer_loop(sink_str: str, q: "queue.SimpleQueue") -> None:
    """Write ``q``'s jobs in order until empty; this worker owns the sink meanwhile. However it ends,
    the registry entry is removed and any job still queued is failed, so ``append_line`` never
    leaves a job without a consumer."""
    try:
        while True:
            with _registry_lock:
                job = q.get_nowait()
                _in_flight[sink_str] = _in_flight.get(sink_str, 0) + 1
                _busy_since[sink_str] = time.monotonic()
            held: "list[bytes]" = []
            dropped = 0
            try:
                _write_once(sink_str, job.encoded, **job.opts)
            except Exception as exc:
                job.error = exc
            finally:
                try:
                    with _registry_lock:
                        _busy_since.pop(sink_str, None)
                        if _in_flight[sink_str] <= 1:
                            del _in_flight[sink_str]
                        else:
                            _in_flight[sink_str] -= 1
                        emptied = q.empty()
                        if emptied:
                            _stalled.pop(sink_str, None)
                            held = _held.pop(sink_str, [])
                            dropped = _held_dropped.pop(sink_str, 0)
                            if _writers.get(sink_str) is q:
                                del _writers[sink_str]
                finally:
                    job.done.set()
            if held or dropped:
                _release_held(sink_str, held, dropped)
            if emptied:
                return
    except BaseException as exc:
        try:
            sys.stderr.write(f"atomic_append: writer for {sink_str} died: {exc!r}\n")
        except Exception:
            pass
        with _registry_lock:
            if _writers.get(sink_str) is q:
                del _writers[sink_str]
        while True:
            try:
                orphan = q.get_nowait()
            except queue.Empty:
                break
            orphan.error = RuntimeError(f"atomic_append writer for {sink_str} died before this line was written")
            orphan.done.set()


def in_flight_sinks() -> "tuple[str, ...]":
    """Sink paths whose writer thread is inside an open or write right now."""
    with _registry_lock:
        return tuple(_in_flight)


def stalled_sinks() -> "dict[str, float]":
    """Sink path -> ``time.monotonic()`` of the deadline expiry; cleared when the writer returns."""
    with _registry_lock:
        return dict(_stalled)


_QUEUE_MAX = 512
_ATEXIT_DRAIN_SECS = 0.3
_queue: "queue.Queue | None" = None
_queue_lock = threading.Lock()
#: Tests that exercise the queued path set this; otherwise pytest runs synchronously
#: so a test can read the sink right after the call.
_force_async = False


def _drain_worker(q: "queue.Queue") -> None:
    while True:
        sink, encoded, retain = q.get()
        try:
            # Never waits past APPEND_DEADLINE_SECS: a retained line (an op's completion row)
            # arriving at a stalled sink is held in memory, bounded; the rest drop.
            append_line(sink, encoded, droppable=True, hold=retain)
        except Exception:
            pass
        finally:
            q.task_done()


def _get_queue() -> "queue.Queue":
    global _queue
    with _queue_lock:
        if _queue is None:
            _queue = queue.Queue(maxsize=_QUEUE_MAX)
            threading.Thread(
                target=_drain_worker, args=(_queue,), daemon=True, name="atomic-append-drain"
            ).start()
            atexit.register(flush, _ATEXIT_DRAIN_SECS)
        return _queue


def flush(timeout: float) -> None:
    """Wait up to ``timeout`` seconds for queued appends to land; never raises."""
    q = _queue
    if q is None:
        return
    done = threading.Event()
    threading.Thread(target=lambda: (q.join(), done.set()), daemon=True).start()
    done.wait(timeout)


def append_line_bounded(sink: "Path | str", encoded: bytes, retain: bool = False) -> None:
    """Hand ``encoded`` to a per-process writer thread; never blocks the caller.

    For telemetry on an op's critical path: a stalled ``CreateFileW`` (AV
    minifilter, contended sink) must delay only the writer thread. A full queue
    drops the line. A ``retain`` line arriving at a stalled sink waits in memory
    (bounded by ``_RETAIN_MAX``, dropped and counted past it) until the sink's
    writer returns; any other is ``append_line``'s ``droppable``. Never raises.
    """
    try:
        if _forward(str(sink), encoded, retain):
            return
        if "pytest" in sys.modules and not _force_async:
            append_line(sink, encoded, droppable=not retain)
            return
        _get_queue().put_nowait((str(sink), encoded, retain))
    except Exception:
        pass
