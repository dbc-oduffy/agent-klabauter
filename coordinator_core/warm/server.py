"""coordinator_core.warm.server — the warm engine's own process entrypoint.

ADDED 2026-08-18 AT EXECUTION, not present in the authored spine of
docs/plans/2026-08-16-one-engine-for-the-whole-box.md — chunk C30. C14 elects
a pipe, C15 connects to one, C16 evicts a stale one, C17 shuts one down, C18
spawns one and writes its breadcrumb, and no chunk built the process those
five describe. This module is that process: the exact script
`coordinator_core.warm.client.SERVER_ENTRY_SCRIPT` names as its spawn target.

WHAT THIS MODULE OWNS, and only this:
  - the process entrypoint C18's spawn targets (`main()`, run via
    `if __name__ == "__main__"`, since `detached_spawn.spawn_detached`
    respawns by resolved interpreter path against this file, never `-m`);
  - the accept loop over the pipe handle `warm.election.elect()` returns,
    including creating and connecting FURTHER (non-first) pipe instances --
    election itself only ever contests the FIRST instance;
  - per-connection framed-NDJSON read, dispatch into the existing engine
    core (`coordinator_core.ipc.dispatch_message`), and framed response
    write;
  - the accept-and-queue boundary between the two: acceptance (bounded by
    `PENDING_LISTENER_POOL_SIZE`) is decoupled from dispatch (bounded by
    `WORKER_POOL_SIZE`) via one `queue.Queue` every accept chain enqueues
    onto and a fixed pool of worker threads drains -- see
    `_ServerContext._enqueue_connection` / `_worker_loop` and DRAIN
    SEMANTICS below for the guarantee this buys (R6/R7);
  - boot identity: `warm.skew.ServerVersionState` constructed ONCE at boot,
    held for the pipe's own generation token and for skew responses.

WHAT THIS MODULE MUST NOT REIMPLEMENT -- every one of these already exists
and a second copy is the failure mode this row is most likely to produce:
  - election -> `warm.election.elect()` / `pipe_name()`. This module only
    creates FOLLOW-ON pipe instances after the first (never re-elects), and
    reuses `election._build_security_attributes` for their ACL rather than
    hand-rolling a second SDDL descriptor -- the one reach into a private
    peer symbol in this module, done because the alternative (duplicating
    the restricted-DACL construction the 2026-08-14 transport spike proved
    out) is the worse of the two costs. Worth promoting to `election.py`'s
    public surface in a future chunk; not done here since `election.py` is
    outside this row's `writes:`.
  - staleness -> `warm.skew`, including the listener-close-before-drain
    order (`evict_on_skew`).
  - shutdown -> `warm.lifecycle`'s single ordered, single-shot sequence;
    this module calls `drain_and_exit` (bound as `evict_on_skew`'s `drain`
    argument -- `evict_on_skew` already closes the listener itself, so
    binding `begin_shutdown` there would double-close it) and never re-rolls
    the close-listener/wait-drain/ctx-shutdown/exit sequence by hand.
  - warm on/off -> `warm.settings` (consulted by the CLIENT before it ever
    spawns this process; this module does not re-check it at boot).
  - breadcrumb -> `warm.breadcrumb`. `main()` writes it once election has
    been WON (never before -- a process that loses the election returns 0
    without touching the winner's breadcrumb), and `_ctx_shutdown` unlinks
    it as step 3 of the lifecycle sequence.
  - idle demotion -> `warm.idle`. This module's own watchdog thread
    (`_ServerContext._idle_watchdog_loop`) is the trigger this row wires
    in: it must fire even when the accept loop never receives a single
    connection, so it cannot be reached only from the request path. The
    same watchdog carries the superseded-generation retirement: this
    module supplies the local predicate (`_token_is_stale`, comparing the
    boot token embedded in its own pipe name against a live
    `skew.compute_client_token`) and `warm.idle` owns the decision. That
    split is why retiring a superseded generation needed no traffic, no
    bind-time handshake, and no change to `evict_on_skew` -- whose
    respond -> close_listener -> drain ordering is untouched.
  - lifecycle telemetry -> `warm.telemetry`. `_ServerContext.telemetry` is
    constructed once at boot, `record_invocation`/`record_exit` are called
    from the request and shutdown-trigger paths below, and `flush()` runs
    from `_ctx_shutdown`.

PLATFORMS -- Windows named pipe, POSIX unix socket, ADDED 2026-08-21.
`main()` refused to start off Windows until that date, so a POSIX door had
no server to talk to and no Mac could run any of this. The two transports
now differ in exactly one boot step (`_elect_windows_pipe` /
`_elect_unix_socket_endpoint`) and one accept layer (`serve_forever` /
`serve_forever_unix`). EVERYTHING ELSE -- the queue, the bounded worker
pool, `InFlightCounter`, the idle watchdog, the skew/eviction path, the
breadcrumb, telemetry, the dispatch process pool -- is one implementation
serving both, which is the property that keeps the POSIX arm from becoming
a second, slowly-diverging server. Read `warm.election`'s own docstring
before touching the POSIX election: POSIX has no
`FILE_FLAG_FIRST_PIPE_INSTANCE`, and the stale-socket reclaim that stands
in for it is the one place the two platforms are not merely different but
unequal in what the kernel guarantees.

TRANSPORT MODEL -- synchronous, one OS thread per connection, not asyncio
end to end. `warm.lifecycle`'s shutdown sequence is itself synchronous
(`time.sleep`-based polling in `_wait_for_drain`), and the client's own
transport (`warm.client._open_pipe`) is plain blocking `open(pipe, "r+b")`
-- both match the classic non-overlapped Win32 named-pipe server shape the
2026-08-14 transport spike measured, not the asyncio `PipeServer` /
`start_serving_pipe` machinery that spike also exercised (that route
requires monkeypatching a private `asyncio.windows_events` attribute to get
the restricted ACL onto EVERY instance, which is a heavier, more fragile
surface than driving `_winapi.CreateNamedPipe` / `ConnectNamedPipe`
directly). Each pipe instance is wrapped via `msvcrt.open_osfhandle` +
`os.fdopen(fd, "r+b")` into the SAME blocking file-object API the client
already uses -- verified end-to-end on this box before landing (throwaway
probe, discarded). One thread per connection is what gives "a wedged op
does not stall the next" for free: a hung dispatch wedges only its own
thread's `readline`/dispatch/`write`, never the accept loop or any other
connection's thread -- true today for the bounded `WORKER_POOL_SIZE` pool
of connection-handling threads exactly as it was for the unbounded set of
accept-chain threads that used to double as handlers: a wedge on one
worker stalls only that worker, and the other `WORKER_POOL_SIZE - 1`
workers keep draining the queue.

PER-REQUEST STATE IS NOT OPTIONAL. `_run_dispatch` opens
`coordinator_core.warm.entry_seam.per_request_state()` around every call
into `coordinator_core.ipc.dispatch_message` -- explicit, Token/reset-scoped
per dispatch, per the seam's own contract. `dispatch_message` ->
`_dispatch_message_impl` already carries its own independent declared-writes
Token/reset scope internally (entry_seam's own docstring, "path 1 ...
Converged"), so this wrap nests with it rather than duplicating a dialect;
nesting is safe by `session.declared_writes.collecting()`'s own contract.
Binding explicitly here, rather than relying solely on path 1's internal
convergence, is deliberate: it is what makes this module's own per-request
scoping visible and testable at the boundary this row owns, independent of
`ipc.py`'s internals ever changing. As of C-warm-identity, `per_request_
state` ALSO binds the calling session's identity for the same scope (`_serve_
line` pops the top-level `_caller` object off the request, resolves it via
`caller_context.resolve_caller_context`, and threads its `session_id` through
-- docs/plans/2026-08-30-every-op-runs-in-the-callers-environment.md § C1b) --
this server process's OWN environment (whoever spawned it) must never leak into
`session.core.resolve_session_id()` for a request some OTHER session sent;
see `session.core.session_identity_override`'s docstring for the full
defect this closes.

DISPATCH CONCURRENCY MODEL -- ADDED 2026-08-19, chunk C6 of docs/plans/
2026-08-19-the-fired-path-reaches-the-engine.md, gated on C1's verdict
(docs/research/warm-engine-premise/c1-binding-constraint.md). C1's Arm A
isolated dispatch from transport entirely (`dispatch_message` called
in-process, no pipe, no accept chain, no second process) and reproduced the
serialization curve anyway -- p50 1.25ms -> 29.17ms across 1->32 concurrent
Python THREADS, throughput plateaued ~1000-1100/s from 4 threads up. That is
GIL contention inside dispatch, not a transport artifact, and no amount of
restructuring the per-connection thread/event-loop shape removes it: the GIL
serializes CPU-bound bytecode execution across THREADS in one process
regardless of how the calling code is organized. `_worker_loop` therefore
does not call `_run_dispatch` (in-process) for a REAL accept loop; it calls
`_ServerContext._pool_dispatch`, which submits the request to a
`DISPATCH_PROCESS_POOL_SIZE`-worker `concurrent.futures.ProcessPoolExecutor`
(`_pool_dispatch_worker`, `_worker_process_init`) and blocks the connection's
own thread for the result. The listener/accept/queue layers above this are
UNCHANGED -- this row does not touch transport (anti-scope, C6's own body) --
only what backs the dispatch call a queued connection's worker thread makes.
`_run_dispatch` itself is UNCHANGED and stays the default `dispatch=` this
module's own test suite (and any other in-process caller) exercises directly.

DRAIN SEMANTICS (P5, AC8) -- `in_flight` increments at ENQUEUE, not at
worker pickup: `_ServerContext._enqueue_connection` calls `in_flight.enter()`
before the connection's `io` object is ever put on the queue, so a request
that has been accepted off the wire and is sitting behind a busy worker
already counts as in-flight. `warm.lifecycle.drain_and_exit`'s wait-for-zero
therefore never returns while accepted-but-not-yet-dispatched work remains
queued -- a drain waits for the QUEUE TO EMPTY, never merely for the workers
that happen to be busy right now to finish. This is one step later than
`_handle_connection`'s own increment (`in_flight.enter()` called again,
guarded by `already_entered=True` on the queue path so the slot is not
double-counted, before `io.readline()`) -- enqueue precedes worker pickup,
which precedes the first byte being read. AC7 (bounded dispatch) and AC8
(no queued-but-unstarted work dropped at shutdown) are the same mechanism
observed from two ends: a fixed `WORKER_POOL_SIZE` pool is what makes
acceptance and dispatch independently bounded, and enqueue-time counting is
what makes that boundedness safe to drain.

NEVER FAIL A CALLER. Every fault below the frame-parse boundary --
malformed JSON, a non-object frame, a raised handler exception -- returns a
well-formed JSON-RPC error envelope over the SAME connection rather than
closing it uncleanly or leaving the accept loop's other threads affected;
`_serve_line` never lets an exception escape to its caller. A client always
sees either a well-formed response, a closed pipe, or a dead pipe -- never a
hang, never a malformed frame -- so it can always fall back to cold (C15
Backstop 2, mirrored here on the server's own side of the same contract).

Spec backlink: docs/plans/2026-08-16-one-engine-for-the-whole-box.md § C30;
gap found and named during C15 execution, 2026-08-18.
"""

from __future__ import annotations

if __name__ == "__main__":
    # The door can start no other file, so this one hands over to the native server when the release has one.
    import os
    import sys

    _root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    sys.path.insert(0, _root)
    from coordinator_core.install.native_engine import run_instead

    run_instead(_root, "serve", "--root", _root, "--python", sys.executable)
    sys.path.remove(_root)

import concurrent.futures
import contextlib
import errno
import faulthandler
import inspect
from concurrent.futures.process import BrokenProcessPool
import itertools
import json
import multiprocessing
import os
import queue
import re
import shutil
import signal
import sys
import collections
import threading
import time
import weakref
from pathlib import Path
from typing import Any, Callable, Mapping, NamedTuple, Optional

from coordinator_core import _engine_landing
from coordinator_core import ipc as _ipc
from coordinator_core import request_cwd
from coordinator_core._hook_envelope import payload_of
from coordinator_core.ask_spool import drain as _ask_spool_drain
from coordinator_core import tenant_priority
from coordinator_core.op_scopes import WORKTREE_SCOPED_OPS
from coordinator_core.ipc import (
    INTERNAL_ERROR,
    INVALID_REQUEST,
    PARSE_ERROR,
    POOL_NOT_STARTED_ERROR,
    _timeout_error_envelope,
    _timeout_for,
)
from coordinator_core.telemetry import op_latency
from coordinator_core.telemetry import spawn_counter as _spawn_counter
from coordinator_core.warm import (
    boot_death,
    breadcrumb,
    caller_context,
    dispatch_fence,
    election,
    forkserver_health,
    hang_restart,
    hook_http,
    idle,
    lifecycle,
    pool_retire,
    pool_sizing,
    settings_home_claim,
    skew,
    stall_writer,
    telemetry,
)
from dataclasses import replace

from coordinator_core.warm.caller_context import CallerContext
from coordinator_core.warm.engine_root import current_engine_clone
from coordinator_core.warm.entry_seam import per_request_state
# Reached into directly, not duplicated, despite this module's own
# negative-spec preferring a local copy for a one-line peer computation
# (see `_engine_clone_root`'s docstring): `_op_may_mutate`'s fail-closed
# classification and `WARM_DISPATCH_INDETERMINATE`'s error code are
# safety-critical to keep byte-identical between client and server -- a
# drifted copy here could let the two sides disagree about which ops are
# safe to re-run, which is exactly the double-execution hazard this
# import exists to prevent. `client.py` does not import this module (see
# its own module docstring), so this edge is acyclic.
from coordinator_core.warm.client import (
    MUTATION_READ_DEADLINE_SECS,
    WARM_DISPATCH_INDETERMINATE,
    _machine_local_read_deadline,
    _machine_local_timeout_response,
    _op_may_mutate,
    _replay_op_name,
    scrub_spawner_identity,
    scrub_test_env,
)
from coordinator_core.warm import dispatch_ack

# invariant: the op-class table is resident from boot. `_op_may_mutate` imports it lazily on a failure
# branch and answers MUTATING when that import fails, so a first import on a loaded or mid-edit tree
# labels a read-only op's timeout as a mutation.
from coordinator_core.authz import classification as _op_classification  # noqa: F401


def _push_cadence() -> Any:
    """`warm.push_cadence`, imported on first use.

    Its import closure (git, ceremony, push ops: ~60 modules) is idle-tick and exit-sweep work,
    so it stays off the boot path; a cold-bytecode successor compiles every module it imports
    before its first answer.
    """
    from coordinator_core.warm import push_cadence

    return push_cadence


def __getattr__(name: str) -> Any:
    # `server.push_cadence` stays reachable (tests patch through it) without importing at load.
    if name == "push_cadence":
        return _push_cadence()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


class _BootVersionState(skew.ServerVersionState):
    """`ServerVersionState` with no boot content hash.

    The base constructor reads and hashes every engine source file (~3200) before the server can
    answer. Here axis 2 is the stat stamp alone: any added, removed or rewritten source file
    reads as stale (sticky, fail-loud), so a content-identical rewrite costs one respawn that
    the base state would have proven benign. `_boot_hash` stays None.
    """

    def __init__(self, repo_root: Optional[Path] = None, *, clock: Callable[[], float] = time.monotonic):
        from coordinator_core import engine_version

        self._root = Path(repo_root) if repo_root is not None else skew._default_engine_clone()
        self._clock = clock
        self.server_sha = engine_version.resolve_engine_source_head().engine_head
        self._last_stamp = skew._source_stamp(skew._source_pkg_dir())
        self._boot_stamp = self._last_stamp
        self._boot_hash: Optional[str] = None
        self._last_refresh = self._clock()
        self._source_stale = False
        self._last_skew_axes: tuple = ()

    def refresh(self, *, force: bool = False) -> None:
        now = self._clock()
        if not force and (now - self._last_refresh) < skew._REFRESH_INTERVAL_SECS:
            return
        self._last_refresh = now
        if skew._source_stamp(skew._source_pkg_dir()) != self._boot_stamp:
            self._source_stale = True


__all__ = [
    "InFlightCounter",
    "PENDING_LISTENER_POOL_SIZE",
    "WORKER_POOL_SIZE",
    "DISPATCH_PROCESS_POOL_SIZE",
    "ACCEPTOR_POOL_SIZE",
    "UNTRUSTED_CALLER_ERROR",
    "SETTINGS_HOME_MISMATCH_ERROR",
    "DISPATCH_KEY_TOMBSTONED_ERROR",
    "main",
]

# UNTRUSTED CALLER ERROR -- a request carrying no `_engine_token` at all.
# Distinct from `skew.ENGINE_SKEW` (-32002, a PRESENT token that disagrees
# with this server's live one) and from `ipc.STRUCTURAL_PIN_ERROR` (-32001):
# neither fires here, because there is no token to compare. Next free slot
# in the app-defined range JSON-RPC 2.0 §5.1 reserves (`ipc.py`'s own
# comment); `WARM_DISPATCH_INDETERMINATE` already claimed -32004.
UNTRUSTED_CALLER_ERROR = -32003

# SETTINGS HOME MISMATCH -- a request whose caller explicitly named a
# `COORDINATOR_SETTINGS_HOME` this server does not serve. Next free slot after
# -32007 (`ipc.ENTRYPOINT_NOT_WARM_LOADABLE_ERROR`); mirrored in
# `warm/door/door_core.h` as `JSONRPC_SETTINGS_HOME_MISMATCH`, which is what lets
# the native door classify it as provably undispatched and run the call cold.
# Distinct from every code above it in kind: those are statements about the
# REQUEST (unparseable, untrusted, skewed, not warm-loadable); this one is a
# statement about THIS SERVER -- the request is well-formed and authorized, and
# this process simply is not the one that can answer it.
SETTINGS_HOME_MISMATCH_ERROR = -32008

# The publish's graceful stop ask (`pair_stop._ask_server_to_stop`); its token is deliberately skewed.
_STOP_PROBE_METHOD = "engine.stop_probe"

# `ipc.ENTRYPOINT_NOT_WARM_LOADABLE_ERROR`: provably undispatched, so the door runs the CLI cold.
_ENTRYPOINT_NOT_WARM_LOADABLE_ERROR = -32007

# Entrypoints that stop this engine and wait for its exit. Served in a pool worker they wait on
# a drain that waits on them, until the 30s budget ends -32004; refused before dispatch so the
# caller runs them cold.
_SELF_STOPPING_ENTRYPOINTS = frozenset({"warm-engine-stop"})

# DISPATCH KEY TOMBSTONED -- `dispatch_ack.AckStore.admit` refused this key:
# it is already in the store (admitted, stamped, or tombstoned), or it is at
# or below the store's `low_water_ns`/before its `boot_ns`. Distinct from
# `WARM_DISPATCH_INDETERMINATE`: that code means "outcome unknown, do not
# re-run"; this one means "this exact key has already been asked about (or
# admitted) once", which is a caller replaying a frame it should not replay.
# Deliberately absent from `door_core.c :: is_provably_undispatched` (C2 of
# the spec plan) -- the door mints a fresh key every call, so a
# door-originated frame never meets this code, and adding it there would
# license a cold re-run the door has no basis for. Next free slot after
# -32008.
DISPATCH_KEY_TOMBSTONED_ERROR = -32009

_REQUEST_STATUS_METHOD = "warm.request_status"

_NOT_DISPATCHED_MARKER = "_ack_not_dispatched"

# One `AckStore` per resident engine process (contract § 2) -- constructed at
# module import time, which is this accept process's own boot. Never
# disk-backed, never shared across processes: `_pool_dispatch_worker` runs
# in a SEPARATE process and cannot see this object at all (contract § 1,
# § 2) -- only the accept process that owns this module instance admits,
# stamps, or answers a poll.
def _executing_bound_secs(method: Optional[str]) -> float:
    """Seconds an admitted `method` may read `executing`: the pool deadline, or
    the op's own budget when that is longer (the in-process `_run_dispatch` leg
    is bounded by `_timeout_for`, e.g. `push.outstanding`). Read at call time."""
    if method is None:
        return _POOL_RESULT_DEADLINE_SECS
    return max(_POOL_RESULT_DEADLINE_SECS, _timeout_for(method))


_ack_store = dispatch_ack.AckStore(executing_bound=_executing_bound_secs)

_OVERDUE_REAP_GRACE_SECS = 30.0
_RETIRE_GRACE_SECS = 2.0


def _pool_neighbour_futures(pool: Any, overdue: Optional["concurrent.futures.Future"]) -> list:
    """Unresolved futures on `pool` other than `overdue`. Reads the executor's pending-work table;
    an executor without one has no knowable neighbours."""
    try:
        items = list((getattr(pool, "_pending_work_items", None) or {}).values())
    except Exception:  # noqa: BLE001 -- a racing executor reads as no neighbours
        return []
    return [
        fut
        for fut in (getattr(item, "future", None) for item in items)
        if fut is not None and fut is not overdue and not fut.done()
    ]


def _reap_after_neighbours(
    pool: Any,
    proc: Any,
    neighbours: list,
    retired: Optional[list] = None,
    on_kill: Optional[Callable[[list], None]] = None,
) -> None:
    """Retire the swapped-out `pool` (its overdue worker `proc` included) once every future in
    `neighbours` has resolved, or after `_OVERDUE_REAP_GRACE_SECS`; at once when there are none.
    `pool` is already swapped out, so no new work reaches it. `retired` receives the worker handles.
    `on_kill` receives the neighbours still unresolved at retirement, before their workers die, so
    their callers are told what killed them. Never raises into the reaper.
    `proc` is unused: retirement takes every worker from `pool`, and existing callers pass it positionally."""
    reaped = threading.Event()
    lock = threading.Lock()
    remaining = [len(neighbours)]

    def _reap() -> None:
        if reaped.is_set():
            return
        reaped.set()
        if on_kill is not None:
            try:
                on_kill([fut for fut in neighbours if not fut.done()])
            except Exception:  # noqa: BLE001 -- naming the victims never blocks the retirement
                pass
        pool_retire.retire_pool(pool, grace_secs=_RETIRE_GRACE_SECS, ledger=retired)

    def _one_done(_fut: Any) -> None:
        with lock:
            remaining[0] -= 1
            drained = remaining[0] <= 0
        if not drained:
            return
        # trap: a broken pool's manager thread resolves futures while holding the lock `shutdown` takes.
        # trap: by type, since `shutdown` clears the pool's `_executor_manager_thread` attribute.
        manager_type = getattr(concurrent.futures.process, "_ExecutorManagerThread", ())
        if isinstance(threading.current_thread(), manager_type):
            threading.Thread(target=_reap, name="warm-overdue-reap", daemon=True).start()
        else:
            _reap()

    if not neighbours:
        _reap()
        return
    timer = threading.Timer(_OVERDUE_REAP_GRACE_SECS, _reap)
    timer.daemon = True
    timer.start()
    for fut in neighbours:
        fut.add_done_callback(_one_done)
        fut.add_done_callback(lambda _f: timer.cancel() if reaped.is_set() else None)



def _resolve_land_record(record: dict) -> Optional[dict]:
    """The poll's reader of a dead land worker's record. Imported on first use: the accept
    process does not import land_run at boot."""
    from coordinator_core.ops.dispatch_emit import land_intent

    return land_intent.resolve(record)


_ack_store.set_land_resolver(_resolve_land_record)


def _writers_ended_probe(pid: Optional[int]) -> Callable[[], bool]:
    """Probe for `AckStore.stamp_killing(writers_ended=...)`: True only once every descendant of
    worker `pid` seen now (a git or hook child can outlive the worker and still write) has ended.
    Fails closed: no psutil or an unreadable subtree reads False, never ended. A child spawned after
    this snapshot is not covered."""
    if pid is None:
        return lambda: False
    try:
        import psutil

        seen = [(c.pid, c.create_time()) for c in psutil.Process(pid).children(recursive=True)]
    except Exception:  # noqa: BLE001 -- an unknowable subtree keeps the retry gate closed
        return lambda: False

    def _ended() -> bool:
        import psutil

        for child_pid, born in seen:
            try:
                proc = psutil.Process(child_pid)
                if (
                    proc.is_running()
                    and proc.status() != psutil.STATUS_ZOMBIE
                    and abs(proc.create_time() - born) < 1.0
                ):
                    return False
            except psutil.NoSuchProcess:
                continue
            except Exception:  # noqa: BLE001 -- an unreadable child may still write
                return False
        return True

    return _ended


def _land_resume_outcome(response: Any) -> str:
    """Classify a resumed `dispatch.land_run` reply: `landed`, `requeued` (land_run re-enqueued it),
    `retry` (transient: transport error, no pool slot, byte-gate queue, no reply) or `final`."""
    if not isinstance(response, dict):
        return "retry"
    result = response.get("result")
    if not isinstance(result, dict):
        return "retry"
    if result.get("committed") is True:
        return "landed"
    if result.get("queued_for_resume"):
        return "requeued"
    if result.get("refused") == "queued":
        return "retry"
    return "final"


#: Wait before re-landing a resume the pool never dispatched; the wait repeats until the pool takes it.
LAND_RESUME_RETRY_DELAY_SECS = 15.0


def _land_resume_leg(response: Any) -> str:
    return "land-resume.no-reply" if not isinstance(response, dict) or "error" in response else "land-resume.refused-queued"

# How often the idle watchdog re-checks `idle.should_demote` -- independent
# of request arrival (module docstring's "idle demotion" ownership note).
# Small relative to both `idle.ZERO_SERVED_DEADLINE_SECS` (90s) and
# `idle.DEFAULT_IDLE_MINUTES` (15min) so a stranded, zero-invocation server
# demotes close to its deadline rather than one extra poll interval late.
# trap: every idle tick walks run records across served repos; 5s pinned a core on a 10k-run box.
_IDLE_WATCHDOG_POLL_SECS = 15.0
#: trap: the idle tick shares the ops' GIL; back-to-back long ticks starved every op that does I/O (each release
#: waits a switch interval to reacquire), so 0.5s of reads became 30s timeouts (2026-12-16). Rest scales with the tick.
_IDLE_TICK_REST_FACTOR = 4.0


def _idle_watchdog_wait(tick_secs: float) -> float:
    """Seconds to rest after an idle tick of ``tick_secs``: the poll, or long enough that ticks hold at most a fifth of the time."""
    return max(_IDLE_WATCHDOG_POLL_SECS, _IDLE_TICK_REST_FACTOR * max(0.0, tick_secs))

# Mirrors `_winapi.ERROR_PIPE_CONNECTED` (535) -- a client already connected
# before this instance's own `ConnectNamedPipe` call was posted, which is a
# WIN for a synchronous server, not a failure (the same "already connected"
# race non-overlapped named-pipe servers always have to tolerate).
_ERROR_PIPE_CONNECTED = 535

_PIPE_BUFFER_BYTES = 65536

# PENDING LISTENER POOL SIZE -- problem 3 of docs/problems/2026-08-19-the-
# warm-engine-serves-one-caller-at-a-t.md: `_accept_and_replenish` posts
# exactly one replacement per accepted connection, so a server that starts
# with a single pending instance stays at exactly one pending instance for
# its whole life, regardless of demand. `PIPE_UNLIMITED_INSTANCES` is
# already passed at both creation sites (this module and `election.py`) --
# the transport permits a pool, the accept chain just never asked for one.
#
# Formula, inputs named (per `docs/wiki/cost-budgets-and-the-kill-
# disposition.md`'s "derive the bound, don't fit a constant to what the
# code got away with"): `docs/wiki/machine-load-norm.md` already carries a
# standing design assumption for exactly this question -- "estimate lock
# hold time as though 30 callers are queued" -- sized against the same
# 50-70-average/24-floor load norm this server runs under. A pending
# listener is a structurally identical bet: how many simultaneous
# contenders should one shared, short-lived resource be built to absorb
# without degrading into false-absence errors. Reusing that number rather
# than deriving a second one keeps the fleet's concurrency assumptions in
# one place instead of two that can drift apart.
#
# Cost per pending instance, so the tradeoff stays legible: one blocked OS
# thread (parked in a synchronous `ConnectNamedPipe` syscall -- see module
# docstring's "TRANSPORT MODEL") plus one named-pipe kernel object with a
# `_PIPE_BUFFER_BYTES` (64 KiB) read+write buffer. 30 of each is a few MB
# of thread-stack reservation and ~2 MB of pipe buffer, paid only while a
# server is resident and reclaimed in full by `os._exit(0)` on shutdown --
# cheap against the alternative this row exists to close: contention being
# misread as "no server" and converted into spawns (problem 2).
PENDING_LISTENER_POOL_SIZE = 30

# WORKER POOL SIZE -- the accept-and-queue chunk's own bound (docs/plans/
# 2026-08-19-the-fired-path-reaches-the-engine.md § C5, R6/R7): the
# committed baseline (`931d50905`) bounds ACCEPTANCE to
# `PENDING_LISTENER_POOL_SIZE` pending listeners, but each accept chain
# still handles its own connection's dispatch inline on the SAME thread
# that just accepted it, while a fresh replacement thread is spawned
# immediately for the next accept -- so the set of threads doing dispatch
# work grows by one per connection under load, unbounded, exactly the
# shape AC7 forbids ("bounded to a named worker count rather than growing
# one handler thread per accepted connection"). This constant is that
# named bound: `_ServerContext._enqueue_connection` puts every accepted
# connection's `io` object on one `queue.Queue`, and exactly
# `WORKER_POOL_SIZE` long-lived worker threads (`_worker_loop`) drain it,
# so dispatch concurrency is capped independently of how fast connections
# are accepted.
#
# Sized against the same `docs/wiki/machine-load-norm.md` standing
# assumption `PENDING_LISTENER_POOL_SIZE` reuses ("estimate lock hold time
# as though 30 callers are queued") -- this is the sibling question for
# the OTHER shared, short-lived resource (a dispatch worker rather than a
# pending listener): how many simultaneous dispatches should this server
# be built to absorb before excess arrivals wait in the queue rather than
# being dropped or spawning an unbounded thread. Reusing the number rather
# than deriving a second one keeps the fleet's concurrency assumptions in
# one place. Per this row's own body (P4): the queue's product is
# guaranteed acceptance and bounded fan-out damage, NOT lower latency --
# p50 still rises at every worker count P4's prototype swept (1/2/4/8), so
# this value is a damage bound, not a throughput tune.
WORKER_POOL_SIZE = 30

# DISPATCH PROCESS POOL SIZE -- C6's own row (docs/plans/2026-08-19-the-fired-
# path-reaches-the-engine.md), gated on C1's verdict
# (docs/research/warm-engine-premise/c1-binding-constraint.md): Arm A proved
# the p50 rise (1.25ms -> 29.17ms across 1->32 threads) reproduces with ZERO
# transport in the loop -- it is GIL contention inside `dispatch_message`
# itself running on N concurrent Python THREADS, not the accept/pipe chain.
# Restructuring the per-request `asyncio.run()` call cannot remove this: the
# GIL serializes CPU-bound bytecode execution regardless of how many event
# loops or threads submit work to it, so bytecode-level dispatch concurrency
# needs OS-level process isolation, not a different threading shape. Reusing
# `WORKER_POOL_SIZE` keeps one bound instead of a second independently-tuned
# constant -- the process pool replaces the SAME dispatch-concurrency budget
# `WORKER_POOL_SIZE` already names (C5's accept-and-queue chunk), it does not
# add a second one on top of it.
#
# CORE-COUNT CAP. `WORKER_POOL_SIZE` bounds an I/O-bound resource -- pending
# listeners / accept slots -- where 30 costs a kernel handle apiece. This pool
# bounds OS PROCESSES, each of which preloads the op registry
# (`_worker_process_init`) and was measured at ~78 MB RSS.
# `ProcessPoolExecutor` spawns lazily per `submit()` up to `max_workers`, so on
# a small box a burst of concurrent dispatches materialises all 30: a
# 4-core/16 GB container was observed holding 1 parent + 30 children, ~2.4 GB
# of RSS, for a pool that C1's own measurement says plateaus at roughly
# core-count concurrency ("~1000-1100/s from 4 threads up", module docstring).
# Oversubscribing 4 cores 7.5x buys no throughput and is not the damage bound
# the constant above is reasoning about. Capping at the core count leaves every
# box with >=30 cores exactly where it was, and leaves WORKER_POOL_SIZE /
# PENDING_LISTENER_POOL_SIZE / ACCEPTOR_POOL_SIZE -- the cheap I/O-bound bounds
# that genuinely answer "how many queued callers" -- untouched.
#
# IO-SAFE CAP. Every worker reads the same drive, so concurrency past a few
# saturates the disk the whole box shares: 2026-11-04 11:24Z, 20 workers (one
# at 916 MB of IO) drove the E: queue to 242, and a respawned engine had 18
# workers within 5 s. C1's plateau (~4 threads) says throughput gains stop at
# 4 anyway, so `_DISPATCH_POOL_IO_CAP` is the BOOT FLOOR only: once serving, the live size is
# `_dispatch_pool_size()` (measured RAM/CPU/disk-queue headroom, `pool_sizing`), bounded above by
# `_dispatch_pool_ceiling()`. `_LIGHT_RESERVE_WORKERS` rides on top and stays small.
_DISPATCH_POOL_IO_CAP = 4


class _BootPoolFloor(int):
    """The boot-time heavy-pool size. A plain `int` assigned over `DISPATCH_PROCESS_POOL_SIZE` is an
    explicit pin (tests, an operator) that `_dispatch_pool_size` returns unchanged."""


#: Heavy-pool size before the first headroom sample lands, and the pin-detection sentinel. It is a
#: floor, never the live size: `_dispatch_pool_size()` is.
DISPATCH_PROCESS_POOL_SIZE = _BootPoolFloor(min(_DISPATCH_POOL_IO_CAP, WORKER_POOL_SIZE, max(1, os.cpu_count() or 1)))

_pool_size_state: dict = {"value": None, "stamp": 0.0, "refreshing": False, "enabled": False}
_pool_size_lock = threading.Lock()


def _dispatch_pool_ceiling() -> int:
    """Largest heavy pool the box can hold: the executor's `max_workers` (fixed at construction; its
    processes start on demand), so growth with headroom needs no rebuild.

    TRAP: a pool built before `_enable_headroom_pool_sizing()` keeps the boot-floor ceiling."""
    if type(DISPATCH_PROCESS_POOL_SIZE) is not _BootPoolFloor:
        return int(DISPATCH_PROCESS_POOL_SIZE)
    if not _pool_size_state["enabled"]:
        return int(DISPATCH_PROCESS_POOL_SIZE)
    return max(int(DISPATCH_PROCESS_POOL_SIZE), min(WORKER_POOL_SIZE, max(1, os.cpu_count() or 1)))


def _enable_headroom_pool_sizing() -> None:
    """Switch the serving engine from the boot floor to headroom sizing. Only `main` calls it: a
    context built elsewhere (a unit test, a harness) keeps the floor until its caller opts in."""
    _pool_size_state["enabled"] = True


_live_heavy_gates: "weakref.WeakSet" = weakref.WeakSet()


def _own_heavy_held() -> int:
    """Heavy ops this engine holds now, across its live admission gates (0 when none)."""
    return sum(gate._heavy_held for gate in list(_live_heavy_gates))


def _refresh_dispatch_pool_size() -> int:
    """Sample box headroom now and store the heavy-pool size it allows, clamped to the ceiling."""
    try:
        value = max(1, min(_dispatch_pool_ceiling(), int(pool_sizing.dispatch_pool_size(own_heavy_held=_own_heavy_held()))))
    except Exception:  # noqa: BLE001 -- an unreadable box keeps the last size
        value = _pool_size_state["value"] or int(DISPATCH_PROCESS_POOL_SIZE)
    with _pool_size_lock:
        _pool_size_state.update(value=value, stamp=time.monotonic(), refreshing=False)
    return value


def _dispatch_pool_size() -> int:
    """Heavy dispatch slots the box holds now, from measured headroom (free RAM, CPU, disk queue).

    TRAP: the sample reads the volume and counters, so it runs on a daemon thread; this admission-path
    call returns the last stored size (the boot floor before the first sample) and never blocks."""
    if type(DISPATCH_PROCESS_POOL_SIZE) is not _BootPoolFloor or not _pool_size_state["enabled"]:
        return int(DISPATCH_PROCESS_POOL_SIZE)
    now = time.monotonic()
    with _pool_size_lock:
        value = _pool_size_state["value"]
        stale = value is None or now - _pool_size_state["stamp"] >= pool_sizing.SAMPLE_TTL_SECS
        start = stale and not _pool_size_state["refreshing"]
        if start:
            _pool_size_state["refreshing"] = True
    if start:
        try:
            threading.Thread(target=_refresh_dispatch_pool_size, name="warm-pool-size", daemon=True).start()
        except Exception:  # noqa: BLE001
            with _pool_size_lock:
                _pool_size_state["refreshing"] = False
    return int(value) if value is not None else int(DISPATCH_PROCESS_POOL_SIZE)

# ACCEPTOR POOL SIZE -- the POSIX accept layer's own bound
# (`_ServerContext._start_acceptor_pool`). Reuses
# `PENDING_LISTENER_POOL_SIZE` rather than deriving a second number,
# because it answers the same question that constant answers on Windows:
# how many simultaneous arrivals should this server be able to take off
# the kernel at once. It is NOT the same THING, and reading it as one
# would misprice both. A Windows pending listener is a kernel pipe
# instance plus a blocked thread, and its count caps how many clients can
# connect at all before they see a busy error. A POSIX acceptor is only a
# blocked thread: the kernel's own `listen()` backlog
# (`election.UNIX_LISTEN_BACKLOG`, 128) is what caps simultaneous
# arrivals, and this constant caps only how fast they are drained off it
# into the shared queue. Sized alike because the load norm behind both is
# the same one (docs/wiki/machine-load-norm.md's "as though 30 callers are
# queued"); named separately because the cost per unit and the failure
# mode at the bound are not.
ACCEPTOR_POOL_SIZE = PENDING_LISTENER_POOL_SIZE


#: Per-worker-thread `(enqueue_ts, start_ts, busy_workers_at_enqueue)` set by
#: `_ServerContext._worker_loop` and read by `_pool_dispatch` to stamp the request row.
_REQUEST_STAMP = threading.local()

#: Per-serve-thread dict `_serve_queued` opens and `_pool_dispatch` fills (op, session, outcome);
#: `_serve_queued` records the one telemetry row from it at exit, whichever lane served the request.
_REQUEST_ROW = threading.local()

#: Per-serve-thread connection of the request being served; `_caller_gone` probes it.
_REQUEST_IO = threading.local()


#: Reader threads of the reserved guard lane (`_ServerContext._guard_lane_loop`); they never run a heavy op.
_GUARD_LANE_THREADS = 4

#: Daemon threads a fresh server may run beside its accept, worker and lane threads, by name.
_BOOT_HOUSEKEEPING_THREADS = (
    "idle-watchdog",
    "warm-plugin-root-prime",
    "warm-pool-boot-prewarm",
    "warm-test-index",
    "warm-intent-reconcile",
    "warm-pool-size",
    "stall-dump",
    "pool-admission-stall",
    "ack-stamp-writer",
    "fs-offload",
    "drive-probe",
    "holder-drive-probe",
    "ask-spool-drain",
    "warm-stack-dump",
)

#: Each `ProcessPoolExecutor` runs a manager thread and a queue feeder thread; three can coexist
#: (dispatch, guard, guard standby).
_POOL_EXECUTOR_THREADS = 2 * 3

#: Telemetry drain threads at once: the dispatch pool's and the guard pool's, which the standby shares.
_TELEMETRY_DRAIN_THREADS = 2

#: Share of one core a single warm thread may burn over a steady-state idle window.
WARM_THREAD_CPU_BUDGET_RATIO = 0.25


def fresh_server_thread_ceiling() -> int:
    """Most threads a booted, idle warm server may hold, summed from its own sizing constants."""
    return (
        1
        + WORKER_POOL_SIZE
        + max(PENDING_LISTENER_POOL_SIZE, ACCEPTOR_POOL_SIZE)
        + _GUARD_LANE_THREADS
        + len(_BOOT_HOUSEKEEPING_THREADS)
        + _POOL_EXECUTOR_THREADS
        + _TELEMETRY_DRAIN_THREADS
    )

#: Seconds a hook-class op may hold a lane thread and a guard slot before its caller gets the
#: not-started / indeterminate error the door fails open on. A wedge cut, not the latency bar: it sits
#: above a loaded box's slow hook tail and inside the door's 8000 ms read deadline.
#: TRAP: at 0.5 s (the bar itself) every hook a busy box answered in 0.5-2 s failed open, and its
#: still-running worker counted overdue, so queued hooks missed the cut too: klabauter fcd6d6a9cb
#: failed every guard open box-wide (2026-11-19 05:08Z) and was rolled back.
_HOOK_LANE_BUDGET_SECS = 4.0

#: `hooks.submit_engine_ask` is the one hook-lane op whose own answer deadline sits past the wedge
#: cut: it bounds itself to 0.85 of the door's 8 s submit read deadline (`submit_engine_ask._ANSWER_SHARE`
#: x `_DOOR_HOOK_READ_DEADLINE_S` = 6.8 s) and answers with the run it minted. TRAP: held to the 4 s cut,
#: every submit slower than 4 s got the not-answered error, the door spooled it, and the run it had
#: already minted was withdrawn and never fired (3.8.7, 2026-11-22). Must stay under the door's 8 s.
_SUBMIT_ASK_LANE_BUDGET_SECS = 7.5
_SUBMIT_ASK_OP = "hooks.submit_engine_ask"


def _hook_lane_budget_secs(method: Any) -> float:
    """The hook-lane wall-clock cut for `method`: `_SUBMIT_ASK_LANE_BUDGET_SECS` for the submit op, else
    `_HOOK_LANE_BUDGET_SECS`."""
    return _SUBMIT_ASK_LANE_BUDGET_SECS if method == _SUBMIT_ASK_OP else _HOOK_LANE_BUDGET_SECS


def _hook_originated_budget_secs(msg: Any, eff: Any) -> Optional[float]:
    """The caller's hook deadline for an `invoke.from_argv` frame the door sent for a hook (the
    `hook-run` entrypoint, or a payload carrying `hook_event_name`), else None. Applies whatever
    lane the op classifies into: an op the lane tables miss would otherwise wait the 30s mutation
    deadline on a wedged worker while the door's hook read deadline is long spent."""
    if not isinstance(msg, Mapping) or msg.get("method") != "invoke.from_argv":
        return None
    params = msg.get("params")
    if not isinstance(params, Mapping):
        return None
    if params.get("entrypoint") == _HOOK_RUN_ENTRYPOINT or "hook_event_name" in params:
        return _hook_lane_budget_secs(eff)
    return None


#: Reserved reply key: this reply carries no guard verdict, and why (a state of `_unjudged_work_loss`, a broken
#: one followed by ": " and its cause). `_pool_dispatch` pops it before the reply leaves.
_NO_VERDICT_KEY = "_no_verdict"


def _shell_question(msg: Mapping) -> Mapping:
    """The hook payload of a frame, also where it sits under `params.payload`."""
    payload = _hook_payload(msg)
    inner = payload.get("payload")
    return inner if isinstance(inner, Mapping) else payload


def _deny_reply(msg: Mapping, reason: str) -> dict:
    """A PreToolUse deny in the shape `msg`'s caller reads."""
    from coordinator_core.hooks._envelope import deny

    result: dict = deny("PreToolUse", reason)
    if msg.get("method") == "invoke.from_argv":
        result = {"stdout": json.dumps(result) + "\n", "stderr": "", "exit_code": 0}
    return {"jsonrpc": "2.0", "id": msg.get("id"), "result": result}


def _answered_state(reply: Mapping) -> Optional[str]:
    """What an unmarked hook reply says of its question, as under `_NO_VERDICT_KEY`; None when the caller now
    asks its guards elsewhere."""
    from coordinator_core.hooks import _unjudged_work_loss as loss
    from coordinator_core.hooks.preuse_bash_dispatch import NO_VERDICT_NOTICE, NOT_RUN_NOTICE

    error = reply.get("error")
    if isinstance(error, Mapping):
        code = error.get("code")
        if code in (_ENTRYPOINT_NOT_WARM_LOADABLE_ERROR, SETTINGS_HOME_MISMATCH_ERROR):
            return None
        return loss.LATE if code == WARM_DISPATCH_INDETERMINATE else f"{loss.BROKEN}: {error.get('message')}"
    answer = reply.get("result")
    if isinstance(answer, Mapping) and "stdout" in answer:
        try:
            answer = json.loads(answer["stdout"] or "{}")
        except (TypeError, ValueError):
            return f"{loss.BROKEN}: unreadable answer"
    specific = answer.get("hookSpecificOutput") if isinstance(answer, Mapping) else None
    if isinstance(specific, Mapping) and specific.get("permissionDecision") == "deny":
        # The chain refuses work loss itself when it ran late: still no verdict, and counted as one.
        return loss.LATE if loss.LATE_START in str(specific.get("permissionDecisionReason")) else loss.JUDGED
    text = str(answer)
    if NOT_RUN_NOTICE in text:
        return f"{loss.BROKEN}: {text}"
    return loss.LATE if NO_VERDICT_NOTICE in text else loss.JUDGED


def _settle_unjudged(
    msg: dict, reply: Any, caller: Optional[CallerContext], dispatch_key: Optional[str] = None
) -> Any:
    """`reply`, or the refusal of `_unjudged_work_loss` when a shell question got no verdict from this reached
    engine, whichever way it was lost: a chain out of time, a full pool, an overdue or dead worker. Its key and
    journal then read that refusal too. Refusals, their retries, answers that broke and overrides leave a line in
    the fail-open log."""
    if not isinstance(reply, dict):
        return reply
    marked = reply.pop(_NO_VERDICT_KEY, None)
    if not _is_hook_prefixed(_effective_method(msg)):
        return reply
    try:
        from coordinator_core.hooks import _unjudged_work_loss

        payload = _shell_question(msg)
        if payload.get("hook_event_name") != "PreToolUse":
            return reply
        found = _answered_state(reply)
        if marked and (found is not None or marked == "late"):
            found = marked
        if found is None:
            return reply
        state, _, cause = found.partition(": ")
        refusal, event, form = _unjudged_work_loss.settle(payload, caller.env if caller is not None else None, state)
        if event:
            _offload_fs(
                hook_http.record_failure, "PreToolUse", f"unjudged-{event}", f"{form}: {cause}" if cause else form,
                payload.get("session_id"), _effective_method(msg), "no-verdict",
            )
        if not refusal:
            return reply
        denied = _deny_reply(msg, refusal)
        if dispatch_key is not None:
            journal = _ack_store.amend(dispatch_key, denied["result"])
            if journal is not None:
                _queue_stamp(journal)
        return denied
    except Exception:  # noqa: BLE001 -- the reply without a verdict must still go out
        return reply


def _unanswered_delete_refusal(msg: dict) -> Optional[dict]:
    """The deny result for a hook call no guard answered whose recursive delete names a protected directory
    (`protected_rm_target.native_refusal`), in the shape `msg`'s caller reads; else None."""
    try:
        from coordinator_core.protected_rm_target import native_refusal
    except Exception:  # noqa: BLE001 -- the caller's not-evaluated note must still go out
        return None

    params = msg.get("params")
    params = params if isinstance(params, dict) else {}
    from_argv = msg.get("method") == "invoke.from_argv"
    payload = params.get("payload")
    if from_argv:
        try:
            payload = json.loads(params.get("stdin") or "null")
        except (TypeError, ValueError):
            return None
    if not isinstance(payload, dict) or payload.get("hook_event_name") != "PreToolUse" or "tool_name" not in payload:
        return None
    refusal = native_refusal(payload)
    return _deny_reply(msg, refusal) if refusal else None


def _hook_timeout_response(msg: dict, secs: float) -> dict:
    """The `invoke.from_argv` result for a read-only hook op whose worker outran the caller's hook
    deadline: exit 0 with the not-evaluated notice on stderr, so the door relays an allow that says
    so instead of the -32004 it fails open on silently."""
    refused = _unanswered_delete_refusal(msg)
    if refused:
        return refused
    return {
        "jsonrpc": "2.0",
        "id": msg.get("id"),
        "result": {
            "stdout": "",
            "stderr": (
                f"hook-timeout: warm engine hook op gave no answer within {secs:g}s -- "
                f"allowed, not evaluated; its worker was replaced\n"
            ),
            "exit_code": 0,
        },
        _NO_VERDICT_KEY: "late",
    }

def _guard_held_per_op_cap() -> int:
    """Most overdue guard workers one hook op name may hold. WHY: one slow guard op whose calls all
    hang would otherwise fill every guard worker; capping it one short of the pool leaves a slot
    for every other hook op to run a real verdict."""
    return max(1, _guard_pool_workers() - 1)


def _foreign_hook_cap() -> int:
    """Most guard workers hosted plugin hooks may hold at once, held or not: the rest stay free for
    the engine's own guards. Past it the call is answered `held` and the door starts the script."""
    return max(1, _guard_pool_workers() - 2)


def _guard_held_verdict(
    msg: dict, holders: list, *, over_cap: bool, waited_secs: float = 0.0, session: Optional[str] = None,
    caller_left: bool = False,
) -> dict:
    """The DR-402 verdict for a hook op the guard lane cannot run: an allow that says so, naming the
    held holders. No `permissionDecision` (a no-objection, never a literal allow); the notice rides
    `systemMessage`/`additionalContext`, or stderr with exit 0 for an `invoke.from_argv` frame.
    Each such allow leaves a line in the door's fail-open log. `hooks.foreign_hook` is answered
    `state: held` instead: an allow would drop the plugin's guard, and the door starts the script itself."""
    refused = _unanswered_delete_refusal(msg)
    if refused:
        return refused
    if msg.get("method") == "hooks.foreign_hook":
        held = {"state": "held", "exit_code": 0, "stdout": "", "stderr": ""}
        return {"jsonrpc": "2.0", "id": msg.get("id"), "result": held}
    from coordinator_core.warm import hook_http

    named = ", ".join(f"{op} ({age:.0f}s)" for op, age in holders[:8]) or "none recorded"
    why = "its op already holds the per-op worker cap" if over_cap else "every guard worker is held"
    text = (
        f"guard did not run: {why} ({named}); waited {waited_secs * 1000:.0f} ms, "
        f"{_guard_pool_workers()} workers; allowed, not evaluated"
    )
    if caller_left:
        text = f"guard did not run: its caller left after {waited_secs * 1000:.0f} ms of waiting for a worker; not evaluated"
    op = _effective_method(msg)
    params = msg.get("params")
    params = params if isinstance(params, dict) else {}
    result: dict
    if msg.get("method") == "invoke.from_argv":
        result = {"stdout": "", "stderr": f"hook-held: {text}\n", "exit_code": 0}
        try:
            relayed = json.loads(params.get("stdin") or "null")
        except (TypeError, ValueError):
            relayed = None
        relayed = relayed if isinstance(relayed, dict) else {}
        _offload_fs(
            hook_http.record_failure, relayed.get("hook_event_name"), hook_http.CAUSE_SATURATED, text,
            relayed.get("session_id") or session, op, "guard-wait",
        )
    else:
        payload = params.get("payload")
        payload = payload if isinstance(payload, dict) else {}
        session_id = payload.get("session_id") or session
        result = hook_http.failure_response(
            payload.get("hook_event_name"),
            hook_http.CAUSE_SATURATED,
            text,
            session_id=session_id if isinstance(session_id, str) else None,
            op=op,
        )
    return {"jsonrpc": "2.0", "id": msg.get("id"), "result": result, _NO_VERDICT_KEY: "late"}


#: Extra seconds a hook-lane op on a slow-probing drive (io-wait) is held past `_HOOK_LANE_BUDGET_SECS`
#: for its verdict; 4.0 + 3.0 stays inside the door's 8 s read deadline. Never applies to a healthy drive.
_HOOK_LANE_IO_HOLD_SECS = 3.0

#: A guard-lane reader waits this long for a request line before handing the connection to the shared queue,
#: so a silent client cannot hold a lane thread.
_GUARD_LANE_READ_WAIT_SECS = 0.25

#: A hook that waited less than this for its worker is submitted without asking whether its caller is still there.
_CALLER_PROBE_MIN_WAIT_SECS = 0.05


#: Gap between non-blocking `PeekNamedPipe` polls in `_pipe_readable_within`.
_PIPE_POLL_SECS = 0.005


#: `ERROR_BROKEN_PIPE`, `ERROR_NO_DATA`, `ERROR_PIPE_NOT_CONNECTED`.
_PIPE_PEER_GONE_ERRORS = frozenset({109, 232, 233})


def _pipe_readable_within(handle: int, secs: float) -> bool:
    """Windows named pipe: True once bytes are pending or the peer is gone (a read then returns at once)."""
    import _winapi

    deadline = time.monotonic() + secs
    while True:
        try:
            available = _winapi.PeekNamedPipe(handle, 0)[0]  # size 0 returns (bytes available, bytes left)
            if isinstance(available, int) and available > 0:  # typeshed types the size-0 result as int | bytes
                return True
        except OSError:
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(_PIPE_POLL_SECS, remaining))


def _line_ready_within(io: Any, secs: float) -> bool:
    """False only when `io` is a socket or named-pipe file object with nothing readable within `secs`;
    other io kinds (test fakes) read as ready. Pipe readiness sees OS bytes only, so it is valid for the first line of a connection."""
    try:
        handle = getattr(io, "_pipe_handle", None)
        if handle is not None:
            return _pipe_readable_within(handle, secs)
        import select

        fd = getattr(io, "_select_fd", None)
        return fd is None or bool(select.select([fd], [], [], secs)[0])
    except Exception:  # noqa: BLE001 -- unprobeable io: read blockingly as before
        return True


def _caller_gone(io: Any) -> bool:
    """True only when the peer of `io` provably closed the connection; an unprobeable io reads as present."""
    try:
        handle = getattr(io, "_pipe_handle", None)
        if handle is not None:
            import _winapi

            try:
                _winapi.PeekNamedPipe(handle, 0)
                return False
            except OSError as exc:
                return getattr(exc, "winerror", None) in _PIPE_PEER_GONE_ERRORS
        fd = getattr(io, "_select_fd", None)
        if fd is None:
            return False
        import select

        # A peer that only finished sending reads as end-of-file, not as a hang-up: it still waits for its answer.
        probe = select.poll()
        probe.register(fd, 0)
        return any(events & (select.POLLHUP | select.POLLERR) for _fd, events in probe.poll(0))
    except Exception:  # noqa: BLE001 -- a probe that fails never costs a caller its verdict
        return False


class _ReplayIO:
    """Connection wrapper whose first `readline` returns a line a guard-lane reader already consumed."""

    def __init__(self, io: Any, line: bytes) -> None:
        self._io = io
        self._line: Optional[bytes] = line

    def readline(self) -> bytes:
        if self._line is not None:
            line, self._line = self._line, None
            return line
        return self._io.readline()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._io, name)


class InFlightCounter:

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._count = 0

    def enter(self) -> None:
        with self._lock:
            self._count += 1

    def exit(self) -> None:
        with self._lock:
            self._count -= 1

    def __call__(self) -> int:
        with self._lock:
            return self._count


class _FrameError(Exception):
    """Internal signal carrying a pre-built JSON-RPC error envelope for a
    frame that failed to parse -- never raised past `_serve_line`."""

    def __init__(self, response: dict):
        self.response = response
        super().__init__(response.get("error", {}).get("message", "frame error"))


def _engine_clone_root() -> Path:
    return current_engine_clone()


_boot_stage = "import"
_boot_served = False
_boot_death_recorded = False


def _boot_death_record_path(engine_root: Optional[Path] = None) -> Optional[Path]:
    """The client-named record path, else the svc dir under `engine_root` (or the engine clone);
    None when neither resolves."""
    named = os.environ.get(boot_death.BOOT_DEATH_PATH_ENV)
    if named:
        return Path(named)
    try:
        root = engine_root if engine_root is not None else _engine_clone_root()
        return boot_death.boot_death_path(breadcrumb.svc_dir(root))
    except Exception:  # noqa: BLE001 -- engine-root resolution is the failure being recorded
        return None


def _note_boot_death(stage: str, reason: str, exit_code: Optional[int]) -> None:
    """Record at most one boot death, and none once the server has served. Never raises."""
    global _boot_death_recorded
    if _boot_served or _boot_death_recorded:
        return
    _boot_death_recorded = True
    path = _boot_death_record_path()
    if path is not None:
        boot_death.record_boot_death(
            path, stage=stage, reason=reason, exit_code=exit_code, pid=os.getpid()
        )


def _note_boot_served(engine_root: Optional[Path]) -> None:
    global _boot_served
    if _boot_served:
        return
    _boot_served = True
    path = _boot_death_record_path(engine_root)
    if path is not None:
        boot_death.record_served(path)


def engine_root_divergence_message(stamped_root: Path) -> Optional[str]:
    """One-line refusal when `COORDINATOR_ENGINE_ROOT` names a tree other than
    `stamped_root`, else None. Pure path comparison: no git, no spawn. Shared
    by `warm.supervisor.main`."""
    raw = os.environ.get("COORDINATOR_ENGINE_ROOT", "").strip()
    if not raw:
        return None
    try:
        env_root = Path(raw).resolve()
        stamped = Path(stamped_root).resolve()
    except (OSError, RuntimeError):
        return None
    if os.path.normcase(str(env_root)) == os.path.normcase(str(stamped)):
        return None
    return (
        f"refusing to boot: COORDINATOR_ENGINE_ROOT={env_root} diverges "
        f"from the stamped engine root {stamped}"
    )


def _encode(response: dict) -> bytes:
    return json.dumps(response, ensure_ascii=False).encode("utf-8") + b"\n"


def _parse_frame(raw_line: bytes) -> dict:
    """Decode one NDJSON frame into a JSON-RPC request dict, or raise
    `_FrameError` carrying a well-formed PARSE_ERROR / INVALID_REQUEST
    envelope -- the malformed-frame half of "never fail a caller"."""
    try:
        text = raw_line.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _FrameError(
            {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": PARSE_ERROR, "message": f"Parse error: frame is not valid UTF-8 ({exc})"},
            }
        ) from exc

    try:
        msg = json.loads(text)
    except json.JSONDecodeError as exc:
        raise _FrameError(
            {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": PARSE_ERROR, "message": f"Parse error: {exc}"},
            }
        ) from exc

    if not isinstance(msg, dict):
        raise _FrameError(
            {
                "jsonrpc": "2.0",
                "id": None,
                "error": {
                    "code": INVALID_REQUEST,
                    "message": f"Invalid Request: frame must be a JSON object, got {type(msg).__name__}",
                },
            }
        )
    return msg


def _spawn_count_or_none() -> Optional[int]:
    try:
        return _spawn_counter.spawn_count()
    except Exception:
        return None


def _spawn_delta(start: Optional[int], end: Optional[int]) -> Optional[int]:
    if start is None or end is None:
        return None
    return end - start


_EMBEDDED_ENVELOPE_PARSE_BYTES = 64 * 1024


def _handler_still_running(late: Any) -> bool:
    """True when `late`'s op already got its timeout envelope and its handler thread
    has not finished: the record stays `executing` and the sink stamps the real
    outcome, instead of an `abandoned` stamp the poll would read as indeterminate.
    Reads the capture's own lock so it cannot race `complete`."""
    try:
        with late._lock:
            return bool(late._timed_out and not late._done)
    except AttributeError:
        return False


def _is_embedded_indeterminate(response: Any) -> bool:
    """True for an `invoke.from_argv` reply whose stdout is a -32004 envelope: the
    wrapper returned, but the op it re-dispatched timed out and may still run, so
    the reply is not that op's outcome."""
    result = response.get("result") if isinstance(response, dict) else None
    if not _is_from_argv_result(result) or result["exit_code"] == 0:
        return False
    stdout = result["stdout"]
    if len(stdout) > _EMBEDDED_ENVELOPE_PARSE_BYTES or not stdout.lstrip().startswith("{"):
        return False
    try:
        parsed = json.loads(stdout)
    except (ValueError, RecursionError):
        return False
    error = parsed.get("error") if isinstance(parsed, dict) else None
    return isinstance(error, dict) and error.get("code") == WARM_DISPATCH_INDETERMINATE


def _stamp_dispatch_outcome(dispatch_key: str, response: Any) -> None:
    if _is_embedded_indeterminate(response):
        return
    error = response.get("error") if isinstance(response, dict) else None
    if isinstance(error, dict):
        if error.get("code") == WARM_DISPATCH_INDETERMINATE:
            _ack_store.stamp(dispatch_key, dispatch_ack.OUTCOME_ABANDONED)
        else:
            _ack_store.stamp(
                dispatch_key,
                dispatch_ack.OUTCOME_ERROR,
                error_code=error.get("code"),
                error_message=error.get("message"),
            )
    else:
        _ack_store.stamp(
            dispatch_key,
            dispatch_ack.OUTCOME_RESULT,
            result=response.get("result") if isinstance(response, dict) else None,
        )


def _run_dispatch(
    msg: dict,
    *,
    caller: Optional[CallerContext] = None,
    isolated: bool = False,
    dispatch_key: Optional[str] = None,
    capture_prints: bool = True,
) -> dict:
    """Invoke the existing engine core for one already-parsed JSON-RPC
    request -- the SOLE process-level dispatch chokepoint
    (`coordinator_core.ipc.dispatch_message`'s own docstring), never a
    hand-rolled call into `get_op_handler`.

    Opens `entry_seam.per_request_state()` around the call (module
    docstring's "PER-REQUEST STATE IS NOT OPTIONAL"), and runs the async
    dispatch via a fresh `asyncio.run()` scoped to this one call -- each
    connection already lives on its own OS thread (module docstring's
    "TRANSPORT MODEL"), so a per-call event loop needs no cross-thread
    scheduling and leaves no shared loop state for the next request on this
    thread, or any other connection's thread, to inherit.

    `caller`, when given (the caller's own resolved identity SET, carried
    over the wire as the request's top-level `_caller` object and popped
    and resolved into a `warm.caller_context.CallerContext` by `_serve_line`
    before this call -- docs/plans/2026-08-30-every-op-runs-in-the-callers-
    environment.md § C1b), has its declared env axis (`caller.env`, C4) AND
    its `pid` bound for the duration of the dispatch via `per_request_state`'s
    own `env` / `caller_pid` parameters -- see that seam's `caller_pid`
    docstring for the full identity-attribution defect this closes and why
    pid is its own parameter rather than a key inside `env`. `None` (no
    identity carried) is a no-op bind on both axes, reproducing today's
    server-resolves-its-own-env behaviour exactly.

    `isolated` (C3, defaults `False`) is threaded straight through to
    `entry_seam.per_request_state`'s own required `isolated` argument. This
    function runs on the accept process's own connection thread -- never in
    a process no other in-flight request shares -- so `False` is correct for
    every caller EXCEPT none in production today: the real accept loop
    dispatches through `_ServerContext._pool_dispatch` (which submits to the
    process pool instead), and that method's own `BrokenProcessPool`
    fallback -- the one production caller of this function -- passes
    `isolated=False` explicitly, matching this default, because that fallback
    still executes in THIS shared process.

    THE SETTINGS-HOME GATE (C2). Before any of the above, when `isolated` is
    `False` and `caller.settings_home` names a home this server did not
    resolve at spawn, this function returns `_settings_home_refusal(...)`
    without ever opening `per_request_state` or calling `dispatch_message`
    -- see the gate's own inline comment for the full placement rationale
    and `_settings_home_refusal`'s docstring for why pre-dispatch matters.
    An `isolated=True` caller (`_pool_dispatch_worker`) never reaches this
    gate: it already gets the claimed home mirrored into its OWN process's
    `os.environ` via `per_request_state`'s `settings_home` axis below, which
    is what lets it serve that home instead of merely refusing it.

    STDOUT CAPTURE (W9). A handler `print()` here is not the transport --
    unlike `invoke.__main__`'s cold path, this process's stdout is never the
    JSON-RPC channel (the pipe is). But left unredirected it either lands on
    whatever this process's own stdout happens to be bound to (a resident
    server normally has none, spawned detached) or, once
    `_suppress_pool_worker_consoles`/`_bind_null_std_streams` are in play,
    `os.devnull` -- silently discarded either way, the exact divergence from
    cold (`invoke.__main__` relays captured stdout to stderr) this row
    exists to close. `contextlib.redirect_stdout` captures it the same way
    the cold path does and folds it into the SAME `_stderr` sibling field
    `diagnostics` already rides -- `warm.client` pops and relays that field
    unconditionally, so no second wire-shape change is needed.
    """
    import asyncio
    import contextlib
    import io as _io
    import time as _time

    from coordinator_core.ipc import (
        LATE_COMPLETION,
        MEASUREMENT_SCOPE_PROCESS_WIDE,
        LateCompletion,
        dispatch_message,
        record_op_process_time,
        resolve_caller_cwd,
        resolve_request_repo,
    )
    from coordinator_core.telemetry.op_latency import new_correlation_id

    # THE SETTINGS-HOME GATE (C2, docs/plans/2026-08-31-the-settings-home-
    # crosses-the-warm-boundary.md). Gated on `isolated=False` -- an isolated
    # call already gets the caller's home mirrored into its own process's
    # `os.environ` for the block's duration (`per_request_state`'s own sixth
    # axis, below), so it needs no refusal; it is the SHARED, unisolated
    # process (this accept-thread call, or `_pool_dispatch`'s own
    # `BrokenProcessPool` fallback) that cannot honour two callers' homes at
    # once and must say so instead of silently answering against its own.
    # Checked BEFORE any op work -- before `per_request_state` is even
    # opened -- so a refused request provably never reached `dispatch_
    # message`; see `_settings_home_refusal`'s own docstring for why that
    # placement is what lets `door_core.c :: is_provably_undispatched`
    # re-run the call cold. Moved here from `_serve_line` (C2's own body):
    # a check that ran only in `_serve_line` never covered the default
    # `dispatch=` leg `_handle_connection` carries when no explicit
    # `dispatch=self._pool_dispatch` is bound, nor the fallback above, both
    # of which call THIS function directly.
    if not isolated and caller is not None and caller.settings_home is not None:
        from coordinator_core._settings_home import settings_home as _resolve_settings_home

        served_home = str(_resolve_settings_home())
        if not settings_home_claim.claims_agree(caller.settings_home, served_home):
            if dispatch_key is not None:
                _ack_store.stamp(dispatch_key, dispatch_ack.OUTCOME_NOT_DISPATCHED)
            return _settings_home_refusal(msg.get("id") if isinstance(msg, dict) else None, caller.settings_home, served_home)

    diagnostics: list = []
    _handler_stdout = _io.StringIO()
    _handler_stderr = _io.StringIO()
    # C9: process-time measured on THIS thread only, but `WORKER_POOL_SIZE`
    # threads in this accept process share one interpreter and one
    # `time.process_time()` clock -- a delta taken here can include CPU spent
    # dispatching a DIFFERENT op on a sibling thread during the same
    # wall-clock span. That makes this figure process-wide, never this op's
    # own uncontaminated CPU (contrast `_pool_dispatch_worker` below, which
    # runs alone in its own process) -- recorded under
    # MEASUREMENT_SCOPE_PROCESS_WIDE so no consumer can mistake it for a
    # per-op figure. See `coordinator_core.ipc.record_op_process_time`'s own
    # docstring for the full rationale. The spawn-count delta below is
    # equally process-wide for the same reason -- `spawn_counter` is one
    # process-global counter, so a sibling thread's spawns during this same
    # window land inside this thread's delta too; a reader must apply this
    # row's own `measurement_scope` to `spawns` exactly as it does to
    # `process_ms`.
    _t_start = _time.time()
    _process_start = _time.process_time()
    _thread_start = _time.thread_time()
    _spawn_start = _spawn_count_or_none()
    _caller_route = "coordinator_core.warm.server._run_dispatch"
    _corr_id = new_correlation_id()
    session_id = caller.session_id if caller is not None else None
    caller_pid = caller.pid if caller is not None else None
    env_for_bind = caller.env if caller is not None else None
    try:
        with per_request_state(
            env=env_for_bind,
            session_id=session_id,
            settings_home=caller.settings_home if caller is not None else None,
            caller_pid=caller_pid,
            verified_native_actor=caller.verified_native_actor if caller is not None else None,
            diagnostics=diagnostics,
            warm_served=True,
            isolated=isolated,
        ):
            with contextlib.ExitStack() as prints:
                if capture_prints:  # process-wide: only for a call nothing here overlaps
                    prints.enter_context(contextlib.redirect_stdout(_handler_stdout))
                    prints.enter_context(contextlib.redirect_stderr(_handler_stderr))
                _late = LateCompletion(
                    sink=(lambda env: _stamp_dispatch_outcome(dispatch_key, env))
                    if dispatch_key is not None
                    else None
                )
                _late_token = LATE_COMPLETION.set(_late)
                try:
                    response = asyncio.run(
                        dispatch_message(msg, caller=_caller_route, corr_id=_corr_id)
                    )
                finally:
                    LATE_COMPLETION.reset(_late_token)
                _late_envelope = _late.late_envelope()
    finally:
        _process_ms = (_time.process_time() - _process_start) * 1000.0
        _cpu_ms = (_time.thread_time() - _thread_start) * 1000.0
        _pending_row = getattr(_REQUEST_ROW, "value", None)
        if isinstance(_pending_row, dict):
            _pending_row["cpu_ms"] = _cpu_ms
        _repo_root = resolve_request_repo(msg) or resolve_caller_cwd(msg)
        method = msg.get("method") if isinstance(msg, dict) else None
        record_op_process_time(
            op=method if isinstance(method, str) else "<unknown>",
            process_ms=_process_ms,
            measurement_scope=MEASUREMENT_SCOPE_PROCESS_WIDE,
            source_path="accept_thread",
            t_start=_t_start,
            repo_root=_repo_root,
            sid=session_id or None,
            corr_id=_corr_id,
            spawns=_spawn_delta(_spawn_start, _spawn_count_or_none()),
            caller=_caller_route,
            cpu_ms=_cpu_ms,
        )

    # The op's diagnostic lines ride the TRANSPORT frame, never `result` — the
    # wire envelope is frozen (contract §2.1) and a setup error is defined to
    # carry no reason field inside it. `_stderr` is a sibling of `result`,
    # popped by `warm.client` before the response reaches any consumer, so
    # nothing downstream of the client can observe a shape a cold spawn lacks.
    # Without this the reason dies on the SERVER's stderr and a warm-served
    # refusal is mute — see `entry_seam`'s DIAGNOSTIC-axis note for the report
    # that found it. Captured stdout is appended after the existing
    # diagnostics lines, same field, same relay -- see this function's own
    # "STDOUT CAPTURE" note above.
    #
    # STDERR CAPTURE (C6, root cause 1). `emit_diagnostic`'s 3 call sites are
    # not the only place a well-formed-but-refusing op writes its diagnostic
    # sentence to `sys.stderr` -- 1512 other sites across the tree do the same
    # thing directly, and none of them will ever be migrated (see this
    # chunk's own body: bridging real stderr covers all 1512 without touching
    # any of them). Without this capture those sentences land on THIS
    # process's own stderr, which a resident, normally-detached warm server
    # has no reader for, and `cc_invoke.route_mutation`'s `RouteMutationError.
    # op_stderr` -- built from the child's captured stderr on the cold path --
    # is silently empty on the warm path instead. Folded into the SAME
    # `_stderr` sibling field as stdout and `diagnostics`, so `warm.client`'s
    # existing unconditional pop-and-relay (line ~777) needs no second wire
    # change to carry it through.
    _captured = _handler_stdout.getvalue()
    _captured_stderr = _handler_stderr.getvalue()
    _stderr_lines = list(diagnostics)
    if _captured:
        _stderr_lines.append(_captured)
    if _captured_stderr:
        _stderr_lines.append(_captured_stderr)
    if _stderr_lines and isinstance(response, dict):
        response = {**response, "_stderr": "\n".join(_stderr_lines)}
    if dispatch_key is not None and not _handler_still_running(_late):
        _stamp_dispatch_outcome(dispatch_key, _late_envelope or response)
    return response


def _run_joining_handler(coro: Any) -> Any:
    """`asyncio.run` on a pooled loop (`loop_pool`), the default executor joined WITHOUT a bound.

    TRAP: an op past its budget (`ipc._timeout_for`) is abandoned, not
    stopped -- its `asyncio.to_thread` handler thread runs on. `asyncio.run`
    (3.12+) joins that executor for only `THREAD_JOIN_TIMEOUT` (300s), then
    returns with the thread still alive; `per_request_state`'s `finally`
    restores `os.environ` and this worker takes its next task. The orphaned
    handler then reads -- and hands to every child it spawns (`git commit`'s
    trailer hook included) -- whichever session THAT task mirrored in, or the
    server spawner's pristine identity between tasks. Measured 2026-09-22: a
    example-retrieval-repo workday-complete apply committed under three foreign
    Session-Ids in one run (`state/bug-backlog/2026-09-22-a-session-holds-
    write-claims-on-a-peer-r-c14423a992c3.yaml`).

    INVARIANT: a pool worker never leaves a request's identity scope while
    that request's handler is still executing. Holding the worker is the
    honest cost -- the op IS still running in it; the connection thread
    already returned its indeterminate envelope on its own deadline.
    """
    from coordinator_core import loop_pool

    return loop_pool.run(coro)


#: A task running longer than this leaves every thread's stack in its worker's
#: stderr log (`_arm_stall_dump`, a GIL-holding timer thread; works on every OS).
#: Well under `_POOL_RESULT_DEADLINE_SECS` so a hung op is on disk before the
#: caller's -32004 is minted.
STALL_DUMP_SECS = 10.0

#: invariant: the margin exceeds `git.run._CAPPED_REAP_SECS`, so wall plus reap stays under `STALL_DUMP_SECS`.
_POOL_HOLD_MARGIN_FRACTION = 0.25
_POOL_HOLD_MARGIN_SECS = STALL_DUMP_SECS * _POOL_HOLD_MARGIN_FRACTION

#: Consecutive saturated-by-stalled-holders checks before the pool is recycled.
_STALL_RECYCLE_CHECKS = 2

_SATURATION_MIN_HOLDERS = 2
_SATURATION_QUEUE_SECS = 20.0

#: 90th percentile of a `warm_guard.evaluate` request, start to end: 314 ms over 4,022 rows of Machine-a's request telemetry,
#: 2026-12-22 22:54Z to 12-23 11:40Z (p50 94, p95 565; `hooks.dispatch_event`: p90 261 over 13,379 rows).
_GUARD_USUAL_RUN_SECS = 0.32

#: Seconds after its arrival at which a hook op still waiting for a guard worker gets the DR-402 held verdict: what the
#: door's 500 ms first read (`DOOR_HOOK_PROBE_MS`) leaves beside the guard's own run. A waiter holds a reader thread, so
#: the fixed number of those bounds the queue.
_GUARD_HOOK_SLOT_WAIT_SECS = 0.5 - _GUARD_USUAL_RUN_SECS

#: After a recycle, heavy admission is paced for this long ...
_POST_RECYCLE_BACKOFF_SECS = 30.0

#: ... releasing at most one heavy grant per this interval, so peers' retries do not re-saturate.
_POST_RECYCLE_ADMIT_SPACING_SECS = 2.0

#: A repo-drive probe slower than this marks the drive slow: a stalled holder on it is waiting on I/O.
_SLOW_DRIVE_PROBE_MS = 100.0

#: A stalled holder older than this classifies hung whatever its drive probe says: the probe is
#: drive-wide, so the ceiling keeps a wedged holder from hiding behind a slow drive.
_IO_WAIT_MAX_SECS = 120.0


def _is_io_wait(probe_ms: Optional[float], age_secs: float) -> bool:
    """True when a holder `age_secs` old on a drive that probed `probe_ms` is blocked on I/O, not hung:
    a slow probe and an age under `_IO_WAIT_MAX_SECS`. The one predicate behind the recycle
    classifier and the worker stall record."""
    return probe_ms is not None and probe_ms > _SLOW_DRIVE_PROBE_MS and age_secs < _IO_WAIT_MAX_SECS


#: `subprocess.py` functions that sit in process creation: a holder whose stack is inside one is
#: waiting on the OS to spawn a child, not hung.
_SPAWN_FRAME_FUNCS = frozenset({"__init__", "_execute_child"})

#: Legs of a drive-bound recorder write or read; a holder parked in one on a loaded box is waiting
#: on the filesystem even when the repo-drive probe reads fast.
_DRIVE_IO_LEGS = frozenset(
    {
        "coordinator_core/atomic_append.py::append_line",
        "coordinator_core/session/touch_record.py::agent_owner_sid",
    }
)


def _leg_is_spawn_or_io(record: Any) -> bool:
    """True when a `<claim>.leg` record names a child-spawn frame or a `_DRIVE_IO_LEGS` leg. Keyed on
    frames and leg name, never `kind`: `kind` comes from a process-wide CPU delta that sibling load
    flips to compute."""
    if not isinstance(record, dict):
        return False
    if record.get("leg") in _DRIVE_IO_LEGS:
        return True
    for label in record.get("frames") or ():
        rel, _, rest = str(label).partition("::")
        if rel == "subprocess.py" and rest.rsplit(":", 1)[0] in _SPAWN_FRAME_FUNCS:
            return True
    return False


def _leg_wait_probe(claim) -> Optional[float]:
    """Probe for `_HolderProbeCache` over a claim path: `inf` when its `.leg` names a spawn or drive-I/O
    wait (the `_holder_drive_probe_ms` drive-stall convention), 0.0 for any other leg, None when no
    readable leg exists yet. Never raises."""
    try:
        record = json.loads(Path(f"{os.fspath(claim)}{_LEG_SUFFIX}").read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 -- no leg reads as unknown, never an error
        return None
    return float("inf") if _leg_is_spawn_or_io(record) else 0.0


_CLAIMS_DIRNAME = "dispatch-claims"


def _claim_path(claim_dir, key: Optional[str]) -> Optional[Path]:
    """`<claim_dir>/<key>`, or None when the key cannot be a safe file name
    (a client-supplied key is arbitrary text)."""
    if not claim_dir or not _is_safe_dispatch_key(key):
        return None
    return Path(claim_dir) / key


def _is_safe_dispatch_key(key: Optional[str]) -> bool:
    """Alphanumerics, `-`, `_`, `.`, not dot-leading: safe as a file name and as
    text inside the shell command `_with_reconcile_route` hands an agent."""
    return bool(key) and not key.startswith(".") and all(c.isalnum() or c in "-_." for c in key)


def _take_claim(path: Path, owner_pid: int, on_error: bool = True) -> bool:
    """Atomic O_CREAT|O_EXCL create (NTFS, APFS, ext4). True iff this caller
    created the file. The owner pid is written so the loser of the race can name
    the worker that holds the request. An unusable dir answers `on_error`: the
    worker side keeps the default True (the claim is never a reason to refuse an
    op); the accept side passes False, because a withdrawal it cannot record
    would claim "never ran" about an op a worker may be running."""
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        return False
    except OSError:
        return on_error
    try:
        os.write(fd, str(owner_pid).encode("ascii"))
    except OSError:
        pass
    finally:
        os.close(fd)
    return True


#: Longest the request thread waits on one filesystem step of the overdue path (the claim create, the
#: overdue-worker kill's claim read, fence and journal writes) before treating it as not done. The
#: claim take and the kill run in series on the request thread, so twice this is the worst case.
_OVERDUE_FS_DEADLINE_SECS = 0.2


def _bounded_fs_step(key: str, fn: Callable[[], Any], default: Any) -> Any:
    """`fn()` bounded by `_OVERDUE_FS_DEADLINE_SECS`; `default` when the filesystem does not answer.
    A kernel-blocked call cannot be cancelled, so the request thread stops waiting on it and the
    stalled key answers `default` at once until the call returns."""
    from coordinator_core.bounded_io import run_bounded

    return run_bounded(key, fn, deadline=_OVERDUE_FS_DEADLINE_SECS, default=default)


def _withdraw_unstarted(future: "concurrent.futures.Future", claim: Optional[Path]) -> bool:
    """True when the request provably never ran: the future cancelled, or this process won the claim.
    A claim create that does not answer reads False (started), the indeterminate side."""
    if future.cancel():
        return True
    if claim is None:
        return False
    return bool(
        _bounded_fs_step(f"claim-take:{claim}", lambda: _take_claim(claim, os.getpid(), on_error=False), False)
    )


def _prune_dispatch_claims(claim_dir) -> None:
    try:
        Path(claim_dir).mkdir(parents=True, exist_ok=True)
        for stale in Path(claim_dir).iterdir():
            stale.unlink(missing_ok=True)
    except Exception:  # noqa: BLE001
        pass


#: Reserved `msg` key carrying the accept process's `time.monotonic()` at submit; popped by
#: `_pool_dispatch_worker` before dispatch. Monotonic clocks are system-wide on every platform
#: this engine runs on, so the worker can subtract it from its own reading.
_SUBMIT_STAMP_KEY = "_pool_submit_monotonic"

#: Reserved `msg` key carrying a guard question's `_StartMarks` ticket; popped by `_pool_dispatch_worker`.
_START_PLACE_KEY = "_pool_start_place"

#: Longest a guard question waits in the pool for a worker to start it, and at most a quarter of its budget;
#: then it is answered in this process.
_UNSTARTED_SECS = 1.0


class _StartMarks:
    """Which guard questions a worker has started, in memory shared with the workers. A hook op takes no
    claim file, and `Future.running()` is already true for one that only sits in the call queue.

    A ticket is `(place, generation)`. Its place holds the generation once started, minus it once withdrawn;
    whichever comes first under the lock is final. The lock is held for that comparison alone."""

    _PLACES = 256
    #: A worker killed inside the comparison keeps the lock for good: the server then withdraws nothing and
    #: waits for its workers.
    _LOCK_SECS = 0.05

    def __init__(self) -> None:
        context = multiprocessing.get_context(_POOL_START_METHOD)
        self.shared = (context.RawArray("q", self._PLACES), context.Lock())
        self._generation = itertools.count(1)
        self._free = collections.deque(range(self._PLACES))

    def take_ticket(self) -> Optional[tuple]:
        """None while every place is in use: that question waits for a worker."""
        try:
            return self._free.popleft(), next(self._generation)
        except IndexError:
            return None

    def release(self, ticket: tuple) -> None:
        """The server no longer asks about `ticket`; a worker that still finds it sees a newer generation or its own."""
        self._free.append(ticket[0])

    def started(self, ticket: tuple) -> bool:
        return self.shared[0][ticket[0]] == ticket[1]

    def withdraw(self, ticket: tuple) -> bool:
        """True when no worker had started the question; none runs it from now on."""
        return _settle_start(self.shared, ticket, -ticket[1], self._LOCK_SECS) is True


def _settle_start(shared: tuple, ticket: tuple, mark: int, wait_secs: float) -> Optional[bool]:
    """Write `mark` at `ticket`'s place unless the question, or a newer one there, is settled already. True when
    written, False when settled, None when the lock could not be had."""
    marks, lock = shared
    place, generation = ticket
    if not lock.acquire(timeout=wait_secs):
        return None
    try:
        if abs(marks[place]) >= generation:
            return False
        marks[place] = mark
        return True
    finally:
        lock.release()


#: This worker's view of `_StartMarks.shared`; None in the server process.
_WORKER_START_MARKS: Any = None


def _mark_started(ticket: Any) -> bool:
    """Record in this worker that the question of `ticket` has started; False when the server withdrew it."""
    if _WORKER_START_MARKS is None or ticket is None:
        return True
    return _settle_start(_WORKER_START_MARKS, ticket, ticket[1], 1.0) is not False

#: Reserved `msg` key carrying the connection's enqueue instant as the accept process's
#: `time.monotonic()`; popped by `_pool_dispatch_worker` into `_CONNECTION_ENQUEUE_MONOTONIC`, which
#: the submit hook reads (never `land_deadline`'s queue wait, which re-bases the result window).
_ENQUEUE_STAMP_KEY = "_pool_enqueue_monotonic"

#: Monotonic instant the task being served in this pool worker was enqueued on its connection;
#: None when unforwarded and between tasks. One task at a time per worker process.
_CONNECTION_ENQUEUE_MONOTONIC: Optional[float] = None


def _enqueue_monotonic(stamp: Any) -> Optional[float]:
    """The connection enqueue instant of a `_REQUEST_STAMP` value on the monotonic clock (its
    wall-clock `enqueue_ts` aged by the elapsed time); None when there is no usable stamp."""
    try:
        if stamp is not None and isinstance(stamp[0], (int, float)):
            return time.monotonic() - max(0.0, time.time() - float(stamp[0]))
    except Exception:  # noqa: BLE001
        pass
    return None


def _connection_queue_wait_secs(stamp: Any) -> float:
    """Seconds this connection sat between accept and its worker thread (0.0 with no usable stamp).
    The caller's read deadline runs from its send, so this is spent budget. Never raises."""
    enqueued = _enqueue_monotonic(stamp)
    return 0.0 if enqueued is None else max(0.0, time.monotonic() - enqueued)


def _declare_queue_wait(stamp: Any, method: Optional[str] = None) -> None:
    """Hand bind-minus-submit seconds to `land_deadline`; resets to 0 with no stamp so a prior
    task in this worker process never leaks its wait. Never raises.

    The result window is re-based at bind: a started task's outcome is stamped into the ack store
    and reconcilable after the connection thread withdraws, so the executing bound runs from bind,
    not from submit. Queue wait is reported, never charged to the leg budget."""
    try:
        from coordinator_core.ops.dispatch_emit import land_deadline

        wait = time.monotonic() - float(stamp) if isinstance(stamp, (int, float)) else 0.0
        land_deadline.set_queue_wait(max(0.0, wait), max(0.0, wait) + _executing_bound_secs(method))
    except Exception:  # noqa: BLE001
        pass


class _AdmissionGate:
    """Counting gate over pool slots; waiters are served mutating, then read-only, then hook
    class, FIFO within a class. Hook-class holders are capped at `size - 1` (at least 1, so a
    size-1 pool lets hooks hold its only slot); the caller passes the same `hook` flag to
    `acquire` and to the matching `release`."""

    def __init__(self, size: int, reserve: int = 0, hook_cap: Optional[int] = None) -> None:
        """`reserve` extra slots exist beyond `size` that only hook-class and `light` callers
        can take: heavy (mutating or read-only, non-light) holders are capped at `size`, so
        wedged heavy ops can never occupy the slots light callers need. `hook_cap` overrides the
        hook-class holder cap (default `size - 1`); the guard-pool gate passes its whole size."""
        size = max(1, int(size))
        reserve = max(0, int(reserve))
        self._free = size + reserve
        self._heavy_cap = size
        self._heavy_held = 0
        self._hook_cap_default = hook_cap is None
        self._hook_cap = max(1, size - 1) if hook_cap is None else max(1, int(hook_cap))
        self._hook_held = 0
        self._lock = threading.Lock()
        self._light: "collections.deque[threading.Event]" = collections.deque()
        self._mutating: "collections.deque[threading.Event]" = collections.deque()
        self._reading: "collections.deque[threading.Event]" = collections.deque()
        self._hooks: "collections.deque[threading.Event]" = collections.deque()
        self._recycled_at: Optional[float] = None
        self._next_heavy_at = 0.0
        self._pace = threading.Event()
        self._leases: "dict[int, tuple[float, bool, bool]]" = {}
        self._lease_seq = 0

    def hold(self, lease_secs: float, hook: bool = False, light: bool = False) -> int:
        """Lease the slot the caller just acquired for `lease_secs`; returns the token for
        `drop_lease`. A lease still held past its expiry is reclaimed by the next waiter, so a
        holder parked outside every timeout path never keeps a slot."""
        with self._lock:
            self._lease_seq += 1
            self._leases[self._lease_seq] = (time.monotonic() + max(0.0, lease_secs), hook, light)
            return self._lease_seq

    def drop_lease(self, token: int) -> bool:
        """Release the slot a lease holds; False when it was already released or reclaimed."""
        with self._lock:
            lease = self._leases.pop(token, None)
            if lease is None:
                return False
            self._release_locked(lease[1], lease[2])
            return True

    def reap_expired(self) -> int:
        """Reclaim every lease past its expiry; returns how many."""
        with self._lock:
            return self._reap_expired_locked()

    def _reap_expired_locked(self) -> int:
        now = time.monotonic()
        stale = [token for token, (expiry, _h, _l) in self._leases.items() if expiry <= now]
        for token in stale:
            _expiry, hook, light = self._leases.pop(token)
            self._release_locked(hook, light)
        return len(stale)

    def _release_locked(self, hook: bool, light: bool) -> None:
        self._free += 1
        if hook:
            self._hook_held = max(0, self._hook_held - 1)
        elif not light:
            self._heavy_held = max(0, self._heavy_held - 1)
        self._grant_waiters_locked()

    def resize(self, size: int) -> None:
        """Move the heavy cap to `size`. Growth admits waiters at once; a shrink below the slots held
        leaves `_free` negative until holders release, so no holder is revoked."""
        size = max(1, int(size))
        with self._lock:
            delta = size - self._heavy_cap
            if delta == 0:
                return
            self._heavy_cap = size
            self._free += delta
            if self._hook_cap_default:
                self._hook_cap = max(1, size - 1)
            self._grant_waiters_locked()

    def note_recycle(self) -> None:
        """Stamp a pool recycle: heavy admission is paced for `_POST_RECYCLE_BACKOFF_SECS`."""
        with self._lock:
            self._recycled_at = time.monotonic()
            self._next_heavy_at = 0.0

    def _reserve_pace_slot(self, timeout: float) -> Optional[float]:
        """Seconds a heavy caller must wait for its paced admission slot (0.0 outside the
        post-recycle window), or None when that wait would outlast `timeout`."""
        with self._lock:
            now = time.monotonic()
            if self._recycled_at is None or now - self._recycled_at >= _POST_RECYCLE_BACKOFF_SECS:
                return 0.0
            slot = max(now, self._next_heavy_at)
            if slot - now >= timeout:
                return None
            self._next_heavy_at = slot + _POST_RECYCLE_ADMIT_SPACING_SECS
            return slot - now

    def _grant_waiters_locked(self) -> None:
        while self._free > 0:
            heavy_ok = self._heavy_held < self._heavy_cap
            if self._light:
                self._light.popleft().set()
            elif self._mutating and heavy_ok:
                self._heavy_held += 1
                self._mutating.popleft().set()
            elif self._reading and heavy_ok:
                self._heavy_held += 1
                self._reading.popleft().set()
            elif self._hooks and self._hook_held < self._hook_cap:
                self._hook_held += 1
                self._hooks.popleft().set()
            else:
                return
            self._free -= 1

    def acquire(
        self, mutating: bool, timeout: float, hook: bool = False, light: bool = False
    ) -> Optional[float]:
        """Seconds waited for a slot (0.0 when one was free), or None when `timeout` elapsed.
        Heavy callers (neither `hook` nor `light`) are paced after a recycle; the pacing wait
        counts against `timeout`."""
        paced = 0.0
        if not hook and not light:
            t_pace = time.monotonic()
            delay = self._reserve_pace_slot(timeout)
            if delay is None:
                self._pace.wait(max(0.0, timeout))
                return None
            if delay > 0.0:
                self._pace.wait(delay)
                paced = time.monotonic() - t_pace
                timeout = max(0.0, timeout - paced)
        granted = threading.Event()
        queue = (
            self._hooks
            if hook
            else self._light
            if light
            else self._mutating
            if mutating
            else self._reading
        )
        with self._lock:
            self._reap_expired_locked()
            queue.append(granted)
            self._grant_waiters_locked()
            if granted.is_set():
                return paced
        t0 = time.monotonic()
        while True:
            left = timeout - (time.monotonic() - t0)
            if left <= 0.0:
                break
            with self._lock:
                expiries = [expiry for expiry, _h, _l in self._leases.values()]
            step = left if not expiries else min(left, max(0.0, min(expiries) - time.monotonic()) + 0.005)
            if granted.wait(step):
                return paced + time.monotonic() - t0
            self.reap_expired()
        with self._lock:
            if granted.is_set():
                return paced + time.monotonic() - t0
            for q in (self._light, self._mutating, self._reading, self._hooks):
                if granted in q:
                    q.remove(granted)
        return None

    def release(self, hook: bool = False, light: bool = False) -> None:
        with self._lock:
            self._release_locked(hook, light)


def _pool_dispatch_worker(
    msg: dict,
    caller: Optional[CallerContext],
    dispatch_key: Optional[str] = None,
    claim_dir: Optional[str] = None,
    stall_secs: float = STALL_DUMP_SECS,
) -> dict:
    """Claim the request, arm the stall dump, then `_pool_dispatch_worker_body`.

    The claim is the first act: if the accept process already withdrew this
    key (it won the same O_EXCL create at its deadline), the op does not run.
    """
    stamp = msg.pop(_SUBMIT_STAMP_KEY, None) if isinstance(msg, dict) else None
    if not _mark_started(msg.pop(_START_PLACE_KEY, None) if isinstance(msg, dict) else None):
        return {_NOT_DISPATCHED_MARKER: True}
    enqueued = msg.pop(_ENQUEUE_STAMP_KEY, None) if isinstance(msg, dict) else None
    claim = _claim_path(claim_dir, dispatch_key)
    if claim is not None and not _take_claim(claim, os.getpid()):
        return {_NOT_DISPATCHED_MARKER: True}
    _record_current_op(msg)
    _declare_queue_wait(stamp, msg.get("method") if isinstance(msg, dict) else None)
    probe_root, probe_source = _stall_probe_root(msg)
    disarm = _arm_stall_dump(
        stall_secs, claim, probe_root, probe_source, lambda: _is_reaskable_guard(msg, _effective_method(msg), False)
    )
    dispatch_fence.hold(claim_dir, dispatch_key if claim is not None else None)
    _bind_hook_lane_budget(msg, stamp)
    global _CONNECTION_ENQUEUE_MONOTONIC
    _CONNECTION_ENQUEUE_MONOTONIC = enqueued
    try:
        if not _import_op_module(msg, claim_dir, dispatch_key):
            return {_NOT_DISPATCHED_MARKER: True}
        out = _pool_dispatch_worker_body(msg, caller)
        _journal_landed(msg, claim_dir, dispatch_key, out)
        return out
    finally:
        # invariant: a submission evaluated in this process after the task must not read its enqueue instant.
        _CONNECTION_ENQUEUE_MONOTONIC = None
        dispatch_fence.release()
        disarm()
        _unbind_hook_lane_budget()


#: Seconds before `_HOOK_LANE_BUDGET_SECS` at which a hook chain answers its own verdict, so a result
#: reaches the accept process ahead of the not-answered error that its wait cut would give the caller.
_HOOK_CHAIN_MARGIN_SECS = 0.5


def _unbind_hook_lane_budget() -> None:
    """Clear the task's chain deadline so no later in-worker `run_phased` inherits a stale end."""
    try:
        from coordinator_core.hooks import _preuse_phases

        _preuse_phases.bind_pool_budget(None)
    except Exception:  # noqa: BLE001 -- an unbind never fails an op
        pass


def _bind_hook_lane_budget(msg: Any, stamp: Optional[float]) -> None:
    """Bind (or clear) the hook chain's deadline for this worker's task: submit stamp plus the hook-lane
    budget less `_HOOK_CHAIN_MARGIN_SECS`. A hook that outlives it answers `no_advisory()` as a result,
    never a -32004 that the client counts toward restarting a live engine. Never raises."""
    try:
        from coordinator_core.hooks import _preuse_phases

        method = _effective_method(msg)
        if _is_hook_prefixed(method):
            # `stamp` is the accept process's time.monotonic(); the OS monotonic clock is shared across processes.
            start = stamp if isinstance(stamp, (int, float)) else time.monotonic()
            _preuse_phases.bind_pool_budget(start + _hook_lane_budget_secs(method) - _HOOK_CHAIN_MARGIN_SECS)
        else:
            _preuse_phases.bind_pool_budget(None)
    except Exception:  # noqa: BLE001 -- a budget bind never fails an op
        pass


def _import_op_module(msg: Any, claim_dir: Optional[str], dispatch_key: Optional[str]) -> bool:
    """Import the module owning `msg`'s op ahead of the handler, so a dispatch still inside that
    cold import is visible to its caller (`dispatch_ack.abandon_import_phase`). A warm module costs
    one dict lookup and writes nothing. False only when the caller was told, mid-import, that the
    op never ran: the handler must not start. An import failure is left for dispatch to report.
    An `invoke.from_argv` frame whose entrypoint script is not yet execed at its current stat
    also spans that load in an import phase. Never raises."""
    try:
        method = _effective_method(msg)
        if not isinstance(method, str):
            return True
        from coordinator_core.ops._registry_map import OP_MODULE_MAP

        module = OP_MODULE_MAP.get(method)
        loaded = sys.modules.get(module) if module else None
        if module and (
            loaded is None or getattr(getattr(loaded, "__spec__", None), "_initializing", False)
        ):
            marker = dispatch_ack.begin_import_phase(dispatch_ack.journal_dir_beside(claim_dir), dispatch_key)
            try:
                import importlib

                importlib.import_module(module)
            except Exception:  # noqa: BLE001 -- dispatch re-imports and reports the failure itself
                pass
            if not dispatch_ack.end_import_phase(marker):
                return False
        return _preload_from_argv_entrypoint(msg, claim_dir, dispatch_key)
    except Exception:  # noqa: BLE001 -- the import phase never fails an op
        return True


def _preload_from_argv_entrypoint(msg: Any, claim_dir: Optional[str], dispatch_key: Optional[str]) -> bool:
    """Exec an `invoke.from_argv` frame's entrypoint script under an import phase, so a stall in
    its cold imports is retry-safe. A loaded entrypoint costs one stat and writes no marker. False
    only when the caller was told, mid-load, that the op never ran. Never raises."""
    try:
        if not isinstance(msg, Mapping) or msg.get("method") != "invoke.from_argv":
            return True
        params = msg.get("params")
        if not isinstance(params, dict):
            return True
        from coordinator_core.ops import invoke_from_argv

        if invoke_from_argv.entrypoint_is_loaded(params):
            return True
        marker = dispatch_ack.begin_import_phase(dispatch_ack.journal_dir_beside(claim_dir), dispatch_key)
        invoke_from_argv.preload_entrypoint(params)
        return dispatch_ack.end_import_phase(marker)
    except Exception:  # noqa: BLE001 -- the import phase never fails an op
        return True


_JOURNAL_DROPPED = object()


def _journal_landed(msg: Any, claim_dir: Optional[str], dispatch_key: Optional[str], out: Any) -> None:
    """Journal a mutating keyed op's outcome the moment its handler returns, so a worker killed
    before the accept process stamps it still leaves the landed result readable. Never raises."""
    try:
        journal = dispatch_ack.journal_dir_beside(claim_dir)
        if not journal or dispatch_key is None or not isinstance(out, dict):
            return
        method = _effective_method(msg)
        if not _op_may_mutate(method) or _is_claimless(method):
            # A hook-class verdict is read from the reply and never replayed from the journal.
            return
        # Bounded, not retried or pool-enlarged: a frozen C: would otherwise pin this
        # pool worker inside the journal write; the abandoned write still lands late.
        from coordinator_core.bounded_io import run_bounded

        if "result" in out:
            kind = dispatch_ack.OUTCOME_RESULT
            record = lambda: dispatch_ack.record_outcome(  # noqa: E731
                journal, dispatch_key, dispatch_ack.OUTCOME_RESULT, result=out["result"]
            )
        elif isinstance(out.get("error"), dict):
            err = out["error"]
            kind = dispatch_ack.OUTCOME_ERROR
            record = lambda: dispatch_ack.record_outcome(  # noqa: E731
                journal, dispatch_key, dispatch_ack.OUTCOME_ERROR,
                error_code=err.get("code"), error_message=err.get("message"),
            )
        else:
            return
        if run_bounded(f"journal-outcome:{journal}", record, default=_JOURNAL_DROPPED) is _JOURNAL_DROPPED:
            # bounded_io names only the first stall of a key; every later drop is named here.
            sys.stderr.write(
                f"warm: journal outcome dropped (journal stalled): journal={journal} "
                f"dispatch_key={dispatch_key} kind={kind}\n"
            )
    except Exception:  # noqa: BLE001 -- journaling never fails an op
        pass


def _record_pool_intent(
    claim_dir: Optional[str],
    dispatch_key: Optional[str],
    method: Any,
    repo_root: Any,
    msg: Any = None,
    caller: Optional[CallerContext] = None,
) -> None:
    """Journal a mutating keyed op's intent (op, params digest, request id, owner session id, repo `HEAD`
    now) before it is submitted to the pool, so a successor engine can resolve what a dead engine left
    and report it to the owner session. Bounded like `_journal_landed`; never raises."""
    try:
        journal = dispatch_ack.journal_dir_beside(claim_dir)
        if not journal or dispatch_key is None:
            return
        from coordinator_core.bounded_io import run_bounded

        digest = dispatch_ack.params_digest(msg.get("params")) if isinstance(msg, dict) else None
        request_id = msg.get("id") if isinstance(msg, dict) else None
        session_id = caller.session_id if caller is not None else None
        subject: Optional[dict] = None
        if method == "dispatch.test_leg":
            _params = msg.get("params") if isinstance(msg, dict) else None
            _params = _params if isinstance(_params, dict) else {}
            subject = {"plan_path": _params.get("plan_path"), "run_base_sha": _params.get("run_base_sha")}

        def _write() -> bool:
            head = dispatch_ack.git_head_sha(repo_root) if repo_root is not None else None
            return dispatch_ack.record_pool_intent(
                journal,
                dispatch_key,
                method,
                repo_root=repo_root,
                head=head,
                digest=digest,
                request_id=request_id,
                session_id=session_id,
                subject=subject,
            )

        if run_bounded(f"journal-intent:{journal}", _write, default=_JOURNAL_DROPPED) is _JOURNAL_DROPPED:
            sys.stderr.write(
                f"warm: pool intent dropped (journal stalled): journal={journal} dispatch_key={dispatch_key}\n"
            )
    except Exception:  # noqa: BLE001 -- journaling never fails an op
        pass


def _reconcile_open_intents(engine_root: Any) -> None:
    """Resolve every pool intent a dead engine left open to a typed verdict; run once at boot. Never raises."""
    try:
        journal = dispatch_ack.journal_dir_under(breadcrumb.svc_dir(engine_root))
        for key, resolution in dispatch_ack.reconcile_open_intents(journal, resolve_land=_resolve_land_record):
            sys.stderr.write(
                f"warm: reconciled intent key={key} op={resolution.get('method')} "
                f"verdict={resolution.get('verdict')} session={resolution.get('session_id')} "
                f"request={resolution.get('request_id')}\n"
            )
    except Exception:  # noqa: BLE001 -- an unreconciled intent is resolved by its next poll
        pass


_LEG_SUFFIX = ".leg"
_LEG_MAX_FRAMES = 8


def _leg_path(claim: Path) -> Path:
    return claim.with_name(claim.name + _LEG_SUFFIX)


def _frame_label(frame) -> str:
    """`coordinator_core/<rel>.py::func:line`, or the bare file name outside the package."""
    parts = Path(frame.f_code.co_filename).parts
    if "coordinator_core" in parts:
        idx = len(parts) - 1 - parts[::-1].index("coordinator_core")
        rel = "/".join(parts[idx:])
    else:
        rel = parts[-1] if parts else "?"
    return f"{rel}::{frame.f_code.co_name}:{frame.f_lineno}"


def _handler_thread_ident(frames: dict) -> Optional[int]:
    """The deepest thread running `ipc._run_handler_recording`: the op's own work thread.

    The arming thread only parks in `_run_joining_handler`, so sampling it names the
    same wait leg for every op.
    """
    best, best_depth = None, 0
    for ident, frame in frames.items():
        depth, cursor, hit = 0, frame, False
        while cursor is not None:
            depth += 1
            hit = hit or cursor.f_code.co_name == "_run_handler_recording"
            cursor = cursor.f_back
        if hit and depth > best_depth:
            best, best_depth = ident, depth
    return best


def _write_blocked_leg(claim: Path, op_ident: int, cpu_delta: float, elapsed: float) -> None:
    """Snapshot the op thread's stack to `<claim>.leg` (temp + `os.replace`: the
    accept process reads it, a torn read is impossible). Never raises."""
    try:
        frames = sys._current_frames()
        frame = frames.get(_handler_thread_ident(frames) or op_ident)
        if frame is None:
            return
        chain = []
        while frame is not None:
            chain.append(frame)
            frame = frame.f_back
        innermost = next(
            (f for f in chain if "coordinator_core" in Path(f.f_code.co_filename).parts), chain[0]
        )
        label = _frame_label(innermost)
        leg = label.rsplit(":", 1)[0]
        record = {
            "leg": leg,
            "kind": "compute" if elapsed > 0 and cpu_delta >= 0.5 * elapsed else "wait",
            "frames": [_frame_label(f) for f in chain[:_LEG_MAX_FRAMES]],
        }
        leg_file = _leg_path(claim)
        tmp = leg_file.with_name(leg_file.name + ".tmp")
        tmp.write_text(json.dumps(record), encoding="utf-8", newline="\n")
        os.replace(tmp, leg_file)
    except Exception:  # noqa: BLE001 -- diagnostics never stop an op
        pass


#: Seconds between handler-thread samples once an op is past its stall threshold,
#: and the sample cap (120 s): bounds the post-stall timer's cost on a hung op.
_LEG_SAMPLE_SECS = 0.5
_LEG_SAMPLES_MAX = 240


def _sample_leg(op_ident: int) -> Optional[str]:
    """`<innermost coordinator_core frame> > <leaf frame>` (no line numbers, so
    consecutive samples of one call compare equal) for the op's handler thread."""
    try:
        frames = sys._current_frames()
        leaf = frames.get(_handler_thread_ident(frames) or op_ident)
        if leaf is None:
            return None
        cursor, innermost = leaf, None
        while cursor is not None:
            if "coordinator_core" in Path(cursor.f_code.co_filename).parts:
                innermost = cursor
                break
            cursor = cursor.f_back
        strip = lambda f: _frame_label(f).rsplit(":", 1)[0]  # noqa: E731
        label = strip(innermost or leaf)
        return label if innermost is leaf or innermost is None else f"{label} > {strip(leaf)}"
    except Exception:  # noqa: BLE001 -- diagnostics never stop an op
        return None


#: Leaf frames that mean the op thread is parked in a blocking file read.
#: Only the pathlib readers: a bare `read`/`readinto` leaf is as often a socket or pipe wait, and
#: classing that io-wait would exempt a hung op from the restart.
_BLOCKED_READ_LEAVES = frozenset({"read_bytes", "read_text", "readinto", "readall"})
#: Leaf frames of a parent waiting on a child process; a `git` child there is a pack/object read.
_CHILD_WAIT_LEAVES = frozenset({"communicate", "_communicate", "wait", "_wait"})


def _leaf_blocked_on_read(leaf) -> bool:
    """True when `leaf` (the handler thread's innermost frame) sits in a plain file read or waits
    on a `git` child (a pack read). Never raises."""
    try:
        name = leaf.f_code.co_name
        if name in _BLOCKED_READ_LEAVES:
            return True
        if name in _CHILD_WAIT_LEAVES:
            args = getattr(leaf.f_locals.get("self"), "args", None)
            argv0 = args if isinstance(args, (str, bytes, os.PathLike)) else (args or [""])[0]
            return Path(os.fsdecode(argv0)).stem.lower() == "git"
    except Exception:  # noqa: BLE001 -- diagnostics never stop an op
        pass
    return False


def _op_blocked_on_read(op_ident: int) -> bool:
    """`_leaf_blocked_on_read` over the op's handler thread."""
    try:
        frames = sys._current_frames()
        leaf = frames.get(_handler_thread_ident(frames) or op_ident)
        return leaf is not None and _leaf_blocked_on_read(leaf)
    except Exception:  # noqa: BLE001
        return False


class _LegTrace:
    """Run-length encodes timed leg samples into `[start_ms, elapsed_ms, label]` rows:
    the stall record's per-leg timing, naming the call an op sat in and for how long."""

    def __init__(self) -> None:
        self._rows: list = []

    def note(self, at_s: float, label: Optional[str]) -> None:
        if label is None:
            return
        if self._rows and self._rows[-1][2] == label:
            self._rows[-1][1] = round(at_s * 1000) - self._rows[-1][0]
            return
        self._rows.append([round(at_s * 1000), 0, label])

    def close(self, at_s: float) -> None:
        if self._rows:
            self._rows[-1][1] = round(at_s * 1000) - self._rows[-1][0]

    def render(self) -> str:
        return json.dumps(self._rows)


def _append_legs(record: Optional[Path], trace: "_LegTrace") -> None:
    """Insert a single-line `legs-ms:` header into the written stall record (temp +
    `os.replace`). `legs-ms` rows are `[start_ms_since_armed, elapsed_ms, leg]`."""
    if record is None or not trace._rows:
        return
    try:
        head, sep, rest = record.read_text(encoding="utf-8").partition("--- threads ---")
        tmp = record.with_name(record.name + ".legs.tmp")
        tmp.write_text(
            f"{head}legs-ms: {trace.render()}\n{sep}{rest}", encoding="utf-8", newline="\n"
        )
        os.replace(tmp, record)
    except Exception:  # noqa: BLE001 -- diagnostics never stop an op
        pass


#: Durable stall records under `<svc_dir>/stall-dumps/`; neither prune and no
#: claim release touches them, so they outlive the worker and the claim.
_STALL_DUMPS_DIRNAME = "stall-dumps"
STALL_DUMP_KEEP = 200

#: Set by `_worker_process_init`; None leaves only the per-pid stderr log.
_WORKER_STALL_DIR: Optional[Path] = None


def _stall_record_for(stall_dir, pid: Optional[int], key: str) -> Optional[Path]:
    """The durable record of worker `pid` for claim `key`, or None."""
    if not stall_dir or pid is None:
        return None
    try:
        return next(iter(sorted(Path(stall_dir).glob(f"*-{pid}-{key}.txt"))), None)
    except OSError:
        return None


def _fs_probe_ms(stall_dir) -> str:
    """Milliseconds for one create+unlink in `stall_dir`, or `error:<errno>`.

    Answers "did the filesystem answer in milliseconds at stall time" from inside the
    stalled process, the one place a box-wide measurement from outside cannot see.
    """
    path = Path(stall_dir) / f".probe-{os.getpid()}-{threading.get_ident()}"

    def _probe() -> str:
        t0 = time.perf_counter()
        try:
            os.close(os.open(path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600))
            os.unlink(path)
        except OSError as exc:
            return f"error:{exc.errno}"
        return f"{(time.perf_counter() - t0) * 1000:.2f}"

    from coordinator_core.bounded_io import run_bounded

    return run_bounded(f"fs-probe:{stall_dir}", _probe, default="error:timeout")


def _op_repo_root(msg) -> Optional[Path]:
    """The op's repo root from its envelope, or None. Never raises. Reads the raw field:
    `resolve_request_repo` calls `Path.resolve()`, a realpath on the very drive a stall
    probe must not touch before the stall timer is armed."""
    try:
        for field in ("_origin_worktree", "_caller_cwd"):
            raw = msg.get(field)
            if raw and isinstance(raw, str):
                return Path(raw)
        return None
    except Exception:  # noqa: BLE001 -- diagnostics never stop an op
        return None


def _stall_probe_root(msg) -> "tuple[Optional[Path], str]":
    """`(root, source)` for the stall dump's drive probe: the op worktree, else the
    envelope's raw `repo_root`/`repo` field (read raw, never `Path.resolve()`), else
    `(None, "engine-root")` for `_write_stall_record` to fill. Never raises."""
    root = _op_repo_root(msg)
    if root is not None:
        return root, "op-worktree"
    try:
        params = msg.get("params")
        for holder in (msg, params if isinstance(params, dict) else {}):
            for field in ("repo_root", "repo"):
                raw = holder.get(field)
                if raw and isinstance(raw, str):
                    return Path(raw), "envelope-repo-field"
    except Exception:  # noqa: BLE001 -- diagnostics never stop an op
        pass
    return None, "engine-root"


def _repo_drive_probe_ms(repo_root) -> str:
    """Milliseconds to list `repo_root` and read a byte of its `.git` entry, `unavailable`
    when no root is known, or `error:<errno>`. Read-only and spawn-free: a create in the
    repo would dirty a tree peers are using. Never raises."""
    if not repo_root:
        return "unavailable"
    t0 = time.perf_counter()
    try:
        root = Path(repo_root)
        with os.scandir(root) as it:
            next(it, None)
        git = root / ".git"
        target = git / "HEAD" if git.is_dir() else git
        try:
            with open(target, "rb") as fh:
                fh.read(1)
        except FileNotFoundError:
            pass
    except OSError as exc:
        return f"error:{exc.errno}"
    except Exception:  # noqa: BLE001
        return "unavailable"
    return f"{(time.perf_counter() - t0) * 1000:.2f}"


#: Longest one drive probe may run before its drive is declared stalled.
_DRIVE_PROBE_SECS = 0.25

#: Free bytes under which a drive is full for an op (a named ENOSPC, not a hang).
_DRIVE_FULL_FREE_BYTES = 64 * 1024 * 1024

#: Extra seconds a drive probe may run past `_DRIVE_PROBE_SECS` before an op already running on that
#: drive is failed as stalled: that failure is indeterminate for a mutating op, so it waits for a
#: probe that is hung, not merely slow under box load.
_DRIVE_STARTED_STALL_AFTER_SECS = 3.0

#: How long a healthy verdict is reused, so the admission check stays one probe per drive per second.
_DRIVE_VERDICT_TTL_SECS = 1.0

#: A pool-result wait is cut into slices this long; each slice end re-checks the op's drive.
_DRIVE_WAIT_SLICE_SECS = 1.0

_drive_lock = threading.Lock()
#: drive key -> (probe thread, result box, started monotonic); present while a probe is unfinished.
_drive_probes: dict = {}
_drive_ok_until: dict = {}


class _DriveFault(Exception):
    """A pool-result wait ended because the op's drive is full or not answering."""

    def __init__(self, verdict: dict):
        super().__init__(verdict.get("case"))
        self.verdict = verdict


def _drive_key(path: str) -> str:
    drive = os.path.splitdrive(path)[0]
    return drive.upper() if drive else path


def _probe_drive(root: str, box: dict) -> None:
    """Runs on a throwaway daemon thread: a list of `root` plus its free space. A stalled drive
    parks only this thread."""
    try:
        with os.scandir(root) as it:
            next(it, None)
        box["free"] = shutil.disk_usage(root).free
    except OSError as exc:
        box["errno"] = exc.errno
    except Exception:  # noqa: BLE001 -- an unreadable probe is no verdict
        pass
    finally:
        box["done"] = True


def _drive_verdict(repo_root, stall_after: float = 0.0) -> Optional[dict]:
    """None when `repo_root`'s drive answers and has room; else `{case: drive_stall | enospc, drive,
    ...}`. Never blocks past `_DRIVE_PROBE_SECS`: the probe runs on its own thread, and a drive whose
    probe is still unfinished is stalled at once without another thread. `stall_after` > 0 holds an
    unfinished probe as slow (None) until it is that many seconds past `_DRIVE_PROBE_SECS` old: a
    loaded drive answers in 0.4-1.4s, a stalled one never. Never raises."""
    try:
        if not repo_root:
            return None
        root = os.fspath(repo_root)
        key = _drive_key(root)
        now = time.monotonic()
        with _drive_lock:
            entry = _drive_probes.get(key)
            if entry is None:
                if _drive_ok_until.get(key, 0.0) > now:
                    return None
                box: dict = {"done": False}
                thread = threading.Thread(target=_probe_drive, args=(root, box), daemon=True, name="drive-probe")
                entry = (thread, box, now)
                _drive_probes[key] = entry
                thread.start()
        thread, box, started = entry
        left = _DRIVE_PROBE_SECS - (time.monotonic() - started)
        if left > 0:
            thread.join(left)
        with _drive_lock:
            if not box["done"]:
                if stall_after and time.monotonic() - started < _DRIVE_PROBE_SECS + stall_after:
                    return None
                return {"case": "drive_stall", "drive": key, "probe_secs": _DRIVE_PROBE_SECS}
            if _drive_probes.get(key, (None,))[0] is thread:
                del _drive_probes[key]
            err = box.get("errno")
            free = box.get("free")
            if err == errno.ENOSPC or (free is not None and free < _DRIVE_FULL_FREE_BYTES):
                return {"case": "enospc", "drive": key, "free_bytes": free}
            if err in (errno.EIO, errno.ETIMEDOUT):
                return {"case": "drive_stall", "drive": key, "errno": err}
            _drive_ok_until[key] = time.monotonic() + _DRIVE_VERDICT_TTL_SECS
            return None
    except Exception:  # noqa: BLE001 -- a failing check never fails an op
        return None


def _holder_drive_probe_ms(repo_root) -> Optional[float]:
    """Milliseconds the drive of `repo_root` takes to answer: infinity when `_drive_verdict` reports
    it stalled, None when unknown, full, or erroring (not a slow-drive signal). Spawn-free, never
    raises."""
    try:
        verdict = _drive_verdict(repo_root)
        if verdict is not None:
            return float("inf") if verdict.get("case") == "drive_stall" else None
        return float(_repo_drive_probe_ms(repo_root))
    except Exception:  # noqa: BLE001 -- "unavailable" / "error:<errno>" is no verdict
        return None


#: How long a cached holder drive probe stays fresh.
_HOLDER_PROBE_TTL_SECS = 2.0

#: Longest `_classify_stalled_holders` waits for the first-ever probe of a drive before it
#: classifies that drive's holders hung; a stale entry is served at once, never waited on.
_HOLDER_PROBE_COLD_WAIT_SECS = 0.05

#: Idle seconds after which the holder-probe thread exits (the next miss starts it again).
_HOLDER_PROBE_IDLE_SECS = 30.0


class _HolderProbeCache:
    """Drive-probe results for `_classify_stalled_holders`, refreshed by one background thread so
    the dispatching thread never touches the drive. Never raises. `probe` (default
    `_holder_drive_probe_ms`, resolved at call time) maps a key to its measure; entries older than
    `_HOLDER_PROBE_IDLE_SECS` are dropped on refresh, so per-claim keys never accumulate."""

    def __init__(self, probe: Optional[Callable[[Any], Optional[float]]] = None) -> None:
        self._probe = probe
        self._lock = threading.Lock()
        self._entries: dict = {}
        self._wanted: dict = {}
        self._waiters: dict = {}
        self._wake = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def probe_ms(self, root) -> Optional[float]:
        """The cached `_holder_drive_probe_ms(root)`. Fresh entry: returned. Stale: returned while a
        refresh is requested. Absent: waits at most `_HOLDER_PROBE_COLD_WAIT_SECS` for the first
        probe, else None (reads as hung)."""
        key = os.fspath(root)
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None and time.monotonic() - entry[1] < _HOLDER_PROBE_TTL_SECS:
                return entry[0]
            self._wanted[key] = root
            waiter = self._waiters.setdefault(key, threading.Event()) if entry is None else None
            self._start_locked()
        self._wake.set()
        if entry is not None or waiter is None:
            return entry[0] if entry is not None else None
        waiter.wait(_HOLDER_PROBE_COLD_WAIT_SECS)
        with self._lock:
            entry = self._entries.get(key)
        return entry[0] if entry is not None else None

    def _start_locked(self) -> None:
        if self._thread is not None:
            return
        try:
            thread = threading.Thread(target=self._run, name="holder-drive-probe", daemon=True)
            thread.start()
            self._thread = thread
        except Exception:  # noqa: BLE001 -- no probe thread leaves holders hung, never an error
            pass

    def _run(self) -> None:
        while True:
            if not self._wake.wait(_HOLDER_PROBE_IDLE_SECS):
                with self._lock:
                    if not self._wanted:
                        self._thread = None
                        return
                continue
            self._wake.clear()
            with self._lock:
                batch = list(self._wanted.items())
                self._wanted.clear()
            for key, root in batch:
                try:
                    ms = (self._probe or _holder_drive_probe_ms)(root)
                except Exception:  # noqa: BLE001
                    ms = None
                with self._lock:
                    now = time.monotonic()
                    self._entries[key] = (ms, now)
                    for old in [k for k, (_, at) in self._entries.items() if now - at > _HOLDER_PROBE_IDLE_SECS]:
                        del self._entries[old]
                    waiter = self._waiters.pop(key, None)
                if waiter is not None:
                    waiter.set()


_fs_offload_queue: "queue.SimpleQueue" = queue.SimpleQueue()
_fs_offload_lock = threading.Lock()
_fs_offload_thread: Optional[threading.Thread] = None


def _fs_offload_run() -> None:
    while True:
        fn, args = _fs_offload_queue.get()
        try:
            fn(*args)
        except Exception:  # noqa: BLE001 -- offloaded cleanup never fails an op
            pass


def _offload_fs(fn: Callable, *args: Any) -> None:
    """Run `fn(*args)` on the one fs-offload daemon thread so a dispatching thread never waits on the
    disk for cleanup. Never blocks, never raises."""
    global _fs_offload_thread
    try:
        with _fs_offload_lock:
            if _fs_offload_thread is None:
                thread = threading.Thread(target=_fs_offload_run, name="fs-offload", daemon=True)
                thread.start()
                _fs_offload_thread = thread
        _fs_offload_queue.put((fn, args))
    except Exception:  # noqa: BLE001
        pass


#: Set when the accept process has first received a pool worker's answer; releases boot housekeeping.
_first_pool_answer = threading.Event()

#: Boot housekeeping starts after this long even if no pool answer has arrived.
_BOOT_HOUSEKEEPING_MAX_WAIT_SECS = 5.0
# Pre-ready disk writes (breadcrumb, boot-timing row): each stalls the first answer by at most this.
_BOOT_BREADCRUMB_DEADLINE_SECS = 0.2
_BOOT_TIMING_DEADLINE_SECS = 0.25


def _after_first_pool_answer(work: Callable[[], None], name: str) -> None:
    """Run `work` on a daemon thread once the first pool answer is out (or the wait cap passes):
    housekeeping the first answer does not need stays off its CPU."""

    def _run() -> None:
        _first_pool_answer.wait(_BOOT_HOUSEKEEPING_MAX_WAIT_SECS)
        work()

    threading.Thread(target=_run, daemon=True, name=name).start()


def _note_pool_progress(future: "concurrent.futures.Future") -> None:
    """Count a settled pool future toward the hang watchdog's progress signal. A broken pool or a
    cancelled future is a dead lane, not completed work: it must not suppress a restart."""
    try:
        if future.cancelled() or not future.done():
            return
    except AttributeError:
        return
    if isinstance(future.exception(), concurrent.futures.BrokenExecutor):
        return
    hang_restart.note_progress()


def _await_pool_result(
    future: "concurrent.futures.Future", wait_left: float, repo_root, count_progress: bool = True
) -> dict:
    """`future.result(timeout=wait_left)`, cut into `_DRIVE_WAIT_SLICE_SECS` slices when `repo_root`
    is known: after each slice the op's drive is checked and a full or stalled one raises
    `_DriveFault`, so a blocked disk write fails its one op long before the result deadline.
    `count_progress` False (a guard-lane op) keeps healthy hook traffic from masking a wedged
    dispatch pool. A `wait_left` that is None or not finite is clamped to `_POOL_RESULT_DEADLINE_SECS`,
    and a longer one is cut to it: no pool await outlives that ceiling."""
    try:
        wait_left = float(wait_left)
    except (TypeError, ValueError):
        wait_left = float(_POOL_RESULT_DEADLINE_SECS)
    if wait_left != wait_left or wait_left > float(_POOL_RESULT_DEADLINE_SECS):
        wait_left = float(_POOL_RESULT_DEADLINE_SECS)
    wait_left = max(0.0, wait_left)
    if not repo_root:
        try:
            result = future.result(timeout=wait_left)
        finally:
            if count_progress:
                _note_pool_progress(future)
        _first_pool_answer.set()
        return result
    end = time.monotonic() + wait_left
    while True:
        left = end - time.monotonic()
        step = min(_DRIVE_WAIT_SLICE_SECS, max(left, 0.0))
        done, _pending = concurrent.futures.wait([future], timeout=step)
        if done:
            if count_progress:
                _note_pool_progress(future)
            result = future.result()
            _first_pool_answer.set()
            return result
        if left <= step:
            raise concurrent.futures.TimeoutError()
        verdict = _drive_verdict(repo_root, _DRIVE_STARTED_STALL_AFTER_SECS)
        if verdict is not None:
            raise _DriveFault(verdict)


def _drive_fault_envelope(msg: dict, verdict: dict, *, started: bool) -> dict:
    """The named error for an op failed by its drive. Not started: determinate (`INTERNAL_ERROR`,
    safe to re-run once the drive recovers). Started and mutating: `WARM_DISPATCH_INDETERMINATE`,
    reconcile before re-running."""
    drive = verdict.get("drive")
    if verdict.get("case") == "enospc":
        free = verdict.get("free_bytes")
        what = f"ENOSPC: drive {drive} is full" + (f" ({free // (1024 * 1024)} MiB free)" if isinstance(free, int) else "")
    else:
        what = f"DRIVE_STALL: drive {drive} is not answering"
    if not started:
        message = f"{what}; this request was not started and nothing was written. Re-run once {drive} recovers."
        code = INTERNAL_ERROR
    elif _op_may_mutate(_effective_method(msg)):
        message = (
            f"{what}; this MUTATING op had started and its outcome is unknown. "
            "Reconcile against real state before re-running."
        )
        code = WARM_DISPATCH_INDETERMINATE
    else:
        message = f"{what}; this read-only op was abandoned. Re-run once {drive} recovers."
        code = INTERNAL_ERROR
    diagnosis = {**verdict, "op": msg.get("method"), "phase": "running" if started else "queued"}
    return {
        "jsonrpc": "2.0",
        "id": msg.get("id"),
        "error": {"code": code, "message": message, "data": {"diagnosis": diagnosis}},
    }


def _drive_fault_row(response: Any) -> dict:
    """`drive_fault` / `drive` request-row fields when `response` is a drive-fault envelope."""
    try:
        diagnosis = response["error"]["data"]["diagnosis"]
        if diagnosis.get("case") in ("drive_stall", "enospc") and diagnosis.get("drive"):
            return {"drive_fault": diagnosis["case"], "drive": diagnosis["drive"]}
    except (KeyError, TypeError, AttributeError):
        pass
    return {}


def _stall_timing_lines(op_ident, elapsed, cpu_delta) -> str:
    """`op-elapsed-s`, `process-cpu-s` and `thread-elapsed-s` header lines.

    `thread-elapsed-s` maps each op thread (the arming thread and the handler thread
    `_handler_thread_ident` names) to seconds since the op was armed.
    """
    if elapsed is None:
        return ""
    idents = {op_ident, _handler_thread_ident(sys._current_frames())} - {None}
    per_thread = {f"0x{ident:x}": round(elapsed, 3) for ident in sorted(idents)}
    cpu = "unknown" if cpu_delta is None else f"{cpu_delta:.3f}"
    return (
        f"op-elapsed-s: {elapsed:.3f}\nprocess-cpu-s: {cpu}\n"
        f"thread-elapsed-s: {json.dumps(per_thread)}\n"
    )


def _render_all_thread_stacks() -> str:
    """Every thread's stack in `faulthandler.dump_traceback` layout, rendered in Python. Each header
    adds `native_id=<OS thread id>` and `name=`, so a CPU-hot OS TID maps to its stack.

    Trap: `faulthandler.dump_traceback(file=...)` writes to a real file descriptor with the
    GIL held, so a stalled volume under that file freezes every thread in the process.
    """
    me = threading.get_ident()
    out = []
    named = {}
    try:
        named = {t.ident: t for t in threading.enumerate()}
    except Exception:  # noqa: BLE001 -- a header without ids still beats no dump
        pass
    for ident, frame in sys._current_frames().items():
        label = "Current thread" if ident == me else "Thread"
        thread = named.get(ident)
        native = getattr(thread, "native_id", None)
        tname = getattr(thread, "name", None) or "unknown"
        out.append(
            f"{label} 0x{ident:016x} native_id={native if native is not None else 'unknown'} "
            f"name={tname} (most recent call first):\n"
        )
        depth = 0
        while frame is not None and depth < 100:
            code = frame.f_code
            out.append(f'  File "{code.co_filename}", line {frame.f_lineno} in {code.co_name}\n')
            frame = frame.f_back
            depth += 1
        out.append("\n")
    return "".join(out)


#: One full-stack dump per stall episode: later stalls in the window write a stub record that
#: `hang_restart` still counts (stubs are `<stamp>-<pid>-<key>.txt` like full records).
STALL_EPISODE_WINDOW_SECS = 30.0
_STALL_EPISODE_MARKER = ".episode"


def _ensure_stall_dir(stall_dir) -> Path:
    """Create `stall_dir` and stamp `.owner.json` (creating pid, no ttl) once, when absent.
    The stamp is best-effort: an unstampable dir still takes the dump."""
    stall_dir = Path(stall_dir)
    stall_dir.mkdir(parents=True, exist_ok=True)
    try:
        from coordinator_core import owner_mark

        if not (stall_dir / owner_mark.MARK_FILE).exists():
            owner_mark.write_mark(stall_dir, owner_mark.OWNER_PID, os.getpid())
    except Exception:  # noqa: BLE001 -- diagnostics never stop an op
        pass
    return stall_dir


def _claim_stall_episode(stall_dir, window: float = STALL_EPISODE_WINDOW_SECS) -> bool:
    """True for the one caller (across threads and processes sharing `stall_dir`) that owns the
    full dump of this episode: an `O_CREAT|O_EXCL` marker, taken over from a marker older than
    `window` by renaming it away first (only one renamer wins). Never raises; an unusable marker
    claims, so the diagnostic is never lost."""
    try:
        _ensure_stall_dir(stall_dir)
        marker = Path(stall_dir) / _STALL_EPISODE_MARKER
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
        for _ in range(2):
            try:
                os.close(os.open(marker, flags, 0o600))
                return True
            except FileExistsError:
                pass
            try:
                if time.time() - marker.stat().st_mtime < window:
                    return False
                retired = marker.with_name(f"{_STALL_EPISODE_MARKER}.{os.getpid()}-{threading.get_ident()}.old")
                os.replace(marker, retired)
                retired.unlink(missing_ok=True)
            except FileNotFoundError:
                continue
            except OSError:
                return False
        return False
    except Exception:  # noqa: BLE001
        return True


def _claim_worker_pid(claim: Optional[Path]) -> Optional[int]:
    """The pid a worker recorded in `claim` when it took the request, else None. Never raises."""
    try:
        return int(claim.read_text(encoding="ascii").strip()) if claim is not None else None
    except (OSError, ValueError):
        return None


def _write_stall_record(
    stall_dir,
    claim: Optional[Path],
    *,
    key: Optional[str] = None,
    leg: Optional[str] = None,
    op_ident: Optional[int] = None,
    elapsed: Optional[float] = None,
    cpu_delta: Optional[float] = None,
    repo_root=None,
    full: Optional[bool] = None,
    repo_root_source: str = "op-worktree",
    stall_class: Optional[str] = None,
    sample_box: bool = True,
    key_claim: Optional[Path] = None,
) -> Optional[Path]:
    """One file per stall: sink line, blocked leg json, fs probe, repo-drive probe
    (`repo_root`, the op's repo), a bounded box-side sample (`box_sample`), op timing, every
    thread's stack (temp + `os.replace`), then keep the newest `STALL_DUMP_KEEP`.
    `stall_class` leads the record as a `stall-class:` header line (full record and stub alike).
    `key`/`leg` name a record that has no claim (an accept-side hang). `full` is the caller's
    `_claim_stall_episode` verdict (None claims here); False writes a stub with no stacks or
    probes. `sample_box=False` omits the 2 s box-side sample (a caller on the request thread). Returns the
    record path, or None when nothing was written. Never raises."""
    try:
        if full is None:
            full = _claim_stall_episode(stall_dir)
        if not full:
            try:
                stub = _write_stall_stub(
                    stall_dir, claim, key=key, leg=leg, stall_class=stall_class, key_claim=key_claim
                )
            except Exception:  # noqa: BLE001 -- diagnostics never stop an op
                stub = None
            _restart_check(stall_dir)
            return stub
        sinks = "unavailable"
        try:
            from coordinator_core import atomic_append

            sinks = str(atomic_append.in_flight_sinks())
        except Exception:  # noqa: BLE001
            pass
        if leg is None:
            leg = ""
            if claim is not None:
                try:
                    leg = _leg_path(claim).read_text(encoding="utf-8").strip()
                except OSError:
                    pass
        threads = _render_all_thread_stacks()
        if _WORKER_STALL_DIR is None:
            threads += _collect_worker_stacks(stall_dir)
        stall_dir = _ensure_stall_dir(stall_dir)
        probe = _fs_probe_ms(stall_dir)
        if not repo_root:
            repo_root, repo_root_source = _engine_clone_root(), "engine-root"
        repo_probe = _repo_drive_probe_ms(repo_root)
        from coordinator_core.warm import box_sample

        box_lines = box_sample.box_side_lines() if sample_box else ""
        if key is None:
            key = claim.name if claim is not None else "nokey"
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        final = stall_dir / f"{stamp}-{os.getpid()}-{key}.txt"
        tmp = final.with_name(final.name + ".tmp")
        tmp.write_text(
            f"{_stall_class_line(stall_class)}{_read_engine_stamp_lines()}{_open_path_line()}"
            f"{stall_writer.key_worker_header(key, _claim_worker_pid(key_claim or claim), (key_claim or claim) is None)}"
            f"sinks: {sinks}\nleg: {leg}\nfs-probe-ms: {probe}\nrepo-drive-probe-ms: {repo_probe}\n"
            f"repo-drive-probe-root: {repo_root_source} {repo_root}\n{box_lines}"
            f"{_stall_timing_lines(op_ident, elapsed, cpu_delta)}--- threads ---\n{threads}",
            encoding="utf-8",
            newline="\n",
        )
        os.replace(tmp, final)
        try:
            (stall_dir / _STALL_EPISODE_MARKER).write_text(str(final), encoding="utf-8", newline="\n")
        except OSError:
            pass
        for old in sorted(stall_dir.glob("*.txt"), reverse=True)[STALL_DUMP_KEEP:]:
            old.unlink(missing_ok=True)
    except Exception:  # noqa: BLE001 -- diagnostics never stop an op
        return None
    if _WORKER_STALL_DIR is None:
        try:
            from coordinator_core.warm import io_probe

            io_probe.arm(stall_dir.parent, repo_root)
        except Exception:  # noqa: BLE001 -- the probe never costs the dump or the restart check
            pass
    if key != hang_restart.OPERATOR_STOP_KEY:
        _restart_check(stall_dir)
    return final


def _restart_check(stall_dir) -> None:
    """Run the restart decision in the server process. A pool worker (`_WORKER_STALL_DIR` set)
    writes its record only: the completion counter lives in the server, and a worker-side decision
    would restart a progressing parent. The server counts the worker's disk records itself."""
    if _WORKER_STALL_DIR is not None:
        return
    try:
        hang_restart.maybe_restart(stall_dir, server_pid=os.getpid())
    except Exception:  # noqa: BLE001
        pass


def _read_engine_stamp_lines() -> str:
    """`engine-stamp:` and `source-sha:` header lines from the tree's `_engine_source_head` record (the
    token's source), never the stamp. `unstamped` / `unknown` when the tree has no stamp or no record.
    Never raises."""
    try:
        root = _engine_clone_root()
        raw = skew.read_engine_source_head_bytes(root) if skew.read_engine_stamp_bytes(root) else None
        stamp = " ".join(raw.decode("utf-8", "replace").split()) if raw else "unstamped"
        sha = skew.read_engine_source_head(root) or "unknown"
    except Exception:  # noqa: BLE001
        root, stamp, sha = None, "unstamped", "unknown"
    if root is None:
        return f"engine-stamp: {stamp}\nsource-sha: {sha}\n"
    return stall_writer.engine_stamp_lines(root, stamp, sha)


def _stall_class_line(stall_class: Optional[str]) -> str:
    return f"stall-class: {stall_class}\n" if stall_class else ""


def _open_path_line() -> str:
    """`open-path: <path> <age_ms>ms` for the oldest in-flight bounded read, `open-path: none`
    when none. A lock-held dict copy: no I/O, no spawn. Never raises."""
    try:
        from coordinator_core import bounded_io

        paths = bounded_io.inflight_open_paths()
        if not paths:
            return "open-path: none\n"
        oldest = paths[0]
        return f"open-path: {oldest.path} {int((time.monotonic() - oldest.t0) * 1000)}ms\n"
    except Exception:  # noqa: BLE001
        return "open-path: none\n"


def _write_stall_stub(
    stall_dir,
    claim: Optional[Path],
    *,
    key: Optional[str],
    leg: Optional[str],
    stall_class: Optional[str] = None,
    key_claim: Optional[Path] = None,
) -> Optional[Path]:
    """Light record for a stall inside an episode whose full dump exists: names the episode's
    full record and this stall's key/leg, plus the stack of the worker that claimed this key (its
    own, never the episode's). Counts toward the hang restart like a full record."""
    stall_dir = _ensure_stall_dir(stall_dir)
    if key is None:
        key = claim.name if claim is not None else "nokey"
    key_pid = _claim_worker_pid(key_claim or claim)
    key_block = ""
    # Only the server process collects stacks; a pool worker (_WORKER_STALL_DIR set) writes the header alone.
    if key_pid is not None and _WORKER_STALL_DIR is None:
        key_block = stall_writer.key_worker_block(key, key_pid, _collect_worker_stacks(stall_dir, pids=[key_pid]))
    else:
        key_block = stall_writer.key_worker_header(key, key_pid, (key_claim or claim) is None)
    try:
        episode = (stall_dir / _STALL_EPISODE_MARKER).read_text(encoding="utf-8").strip()
    except OSError:
        episode = ""
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    final = stall_dir / f"{stamp}-{os.getpid()}-{key}.txt"
    tmp = final.with_name(final.name + ".tmp")
    tmp.write_text(
        f"{_stall_class_line(stall_class)}stub: full dump written by the episode's first stall\n{_read_engine_stamp_lines()}"
        f"{_open_path_line()}episode-full-dump: {episode or 'pending'}\nleg: {leg or ''}\n{key_block}",
        encoding="utf-8",
        newline="\n",
    )
    os.replace(tmp, final)
    return final


def _note_stall_in_memory(stall_dir) -> None:
    """Count a detected stall toward the hang restart before any filesystem call. A pool worker
    counts nothing: the decision and the completion counter are the server's. Never raises."""
    if _WORKER_STALL_DIR is not None:
        return
    try:
        hang_restart.note_stall(stall_dir, server_pid=os.getpid())
    except Exception:  # noqa: BLE001
        pass


def _arm_stall_dump(
    stall_secs: float,
    claim: Optional[Path] = None,
    repo_root=None,
    repo_root_source: str = "op-worktree",
    question: Optional[Callable[[], bool]] = None,
) -> Callable[[], None]:
    """Dump every thread's stack to the worker stderr log once `stall_secs`
    pass, and (with a `claim`) write the op thread's blocked leg beside it; the
    returned callable disarms it. Never raises.

    A Python timer thread calls `faulthandler.dump_traceback`, which holds the
    GIL. `faulthandler.dump_traceback_later` walks the op thread's live frames
    from a C thread without the GIL and access-violates (0xC0000005) when the
    op frees a frame-stack chunk mid-walk.

    Trap: the timer needs the GIL to fire, so an op wedged inside a C call that
    never releases it gets no dump; that case surfaces only as the caller's
    -32004.
    """
    stderr = _WORKER_STDERR_FILE
    stall_dir = _WORKER_STALL_DIR
    if (stderr is None and claim is None and stall_dir is None) or stall_secs <= 0:
        return lambda: None
    done = threading.Event()
    op_ident = threading.get_ident()
    cpu0 = time.process_time()
    t0 = time.monotonic()

    def _watch() -> None:
        if done.wait(stall_secs):
            return
        stall_class = None
        if stall_dir is not None:
            # Fires once, at ~`stall_secs` (< `_IO_WAIT_MAX_SECS`): a wedge on a slow drive is
            # io-wait here by construction and reaches recovery via the pool recycle ceiling only.
            if _op_blocked_on_read(op_ident) or _is_io_wait(
                _holder_drive_probe_ms(repo_root or _engine_clone_root()), time.monotonic() - t0
            ):
                stall_class = hang_restart.IO_WAIT_STALL_CLASS
            elif question is not None and question():
                stall_class = hang_restart.GUARD_QUESTION_CLASS
            else:
                _note_stall_in_memory(stall_dir)
        trace = _LegTrace()
        trace.note(time.monotonic() - t0, _sample_leg(op_ident))
        record = _emit(stall_class)
        for _ in range(_LEG_SAMPLES_MAX):
            if done.wait(_LEG_SAMPLE_SECS):
                break
            trace.note(time.monotonic() - t0, _sample_leg(op_ident))
        trace.close(time.monotonic() - t0)
        _append_legs(record, trace)

    def _emit(stall_class: Optional[str] = None) -> Optional[Path]:
        record = None
        if claim is not None:
            _write_blocked_leg(
                claim, op_ident, time.process_time() - cpu0, time.monotonic() - t0
            )
        full = True
        if stall_dir is not None:
            full = _claim_stall_episode(stall_dir)
            record = _write_stall_record(
                stall_dir,
                claim,
                op_ident=op_ident,
                elapsed=time.monotonic() - t0,
                cpu_delta=time.process_time() - cpu0,
                repo_root=repo_root,
                full=full,
                repo_root_source=repo_root_source,
                stall_class=stall_class,
            )
        if stderr is None or not full:
            return record
        try:
            try:
                from coordinator_core import atomic_append

                stderr.write(f"stall-dump sinks: {atomic_append.in_flight_sinks()}\n")
                stderr.flush()
            except Exception:  # noqa: BLE001 -- the sink line never costs the traceback
                pass
            stderr.write(_render_all_thread_stacks())
            stderr.flush()
        except Exception:  # noqa: BLE001 -- diagnostics never stop an op
            pass
        return record

    try:
        watcher = threading.Thread(target=_watch, name="stall-dump", daemon=True)
        watcher.start()
    except Exception:  # noqa: BLE001
        return lambda: None

    def _disarm() -> None:
        """Stop the watcher; an armed-and-fired one is joined (bounded) so the
        record's `legs-ms` is final when the op returns."""
        done.set()
        watcher.join(timeout=2.0)

    return _disarm


def _arm_accept_stall(
    stall_dir,
    stall_secs: float,
    claim: Optional[Path],
    key: Optional[str],
    phase: list,
    repo_root=None,
    engine_root=None,
    capacity_wait: Optional[Callable[[], bool]] = None,
    question: Optional[Callable[[], bool]] = None,
) -> Callable[[], None]:
    """Pool-admission twin of `_arm_stall_dump`: a request still without a worker
    claim after `stall_secs` writes a record naming `phase[0]` (`gate`, `submit` or
    `result`) and this connection thread's stack; the returned callable disarms it.
    The record key is `pool-admission-<key>` for gate/submit and `pool-result-<key>` for result.

    A request a worker has claimed is the worker's record, so a claimed one writes
    nothing here, but a claimed op still running `2 * stall_secs` runs the server's restart
    decision over the worker records on disk. `capacity_wait`, when given, answers whether
    the request waits only for a free worker: while it holds, the holders' own records are
    the evidence and this watcher re-arms instead of dumping. Never raises.
    """
    if stall_dir is None or stall_secs <= 0:
        return lambda: None
    done = threading.Event()
    conn_ident = threading.get_ident()
    t0 = time.monotonic()
    cpu0 = time.process_time()

    def _capacity_only() -> bool:
        try:
            return capacity_wait is not None and bool(capacity_wait())
        except Exception:  # noqa: BLE001 -- an unanswerable predicate keeps the dump
            return False

    def _watch() -> None:
        if done.wait(stall_secs):
            return
        while _capacity_only():
            if done.wait(stall_secs):
                return
        if phase[0] not in ("result", "gate"):
            _note_stall_in_memory(stall_dir)
        try:
            if claim is not None and claim.exists():
                # The worker's record is the stall evidence; its watcher decides nothing, so the
                # server counts the worker records on disk once the op is still running a
                # second `stall_secs` later (the worker's record is written by then).
                if not done.wait(stall_secs):
                    _restart_check(stall_dir)
                return
            if engine_root is not None:
                telemetry.flush_requests(engine_root)
            waiting = hang_restart.IO_WAIT_STALL_CLASS if phase[0] == "gate" else None
            if phase[0] == "result" and question is not None and question():
                waiting = hang_restart.GUARD_QUESTION_CLASS
            _write_accept_record(waiting)
            if phase[0] == "result" and claim is not None and not done.wait(stall_secs):
                # Accepted by a worker that never claimed it (cold import): no worker record will
                # ever exist, so the server decides itself. A claim that appeared is the claimed
                # branch's evidence; a slow drive is io-wait and never restarts.
                if claim.exists():
                    _restart_check(stall_dir)
                    return
                if _is_io_wait(
                    _holder_drive_probe_ms(repo_root or _engine_clone_root()), time.monotonic() - t0
                ):
                    _write_accept_record(hang_restart.IO_WAIT_STALL_CLASS)
                    return
                _write_accept_record(None)
                _restart_check(stall_dir)
        except Exception:  # noqa: BLE001 -- diagnostics never stop an op
            pass

    def _write_accept_record(stall_class: Optional[str]) -> None:
        frame = sys._current_frames().get(conn_ident)
        chain = []
        while frame is not None:
            chain.append(frame)
            frame = frame.f_back
        leg = json.dumps(
            {
                "leg": f"coordinator_core/warm/server.py::_pool_dispatch:{phase[0]}",
                "kind": "wait",
                "frames": [_frame_label(f) for f in chain[:_LEG_MAX_FRAMES]],
            }
        )
        _write_stall_record(
            stall_dir,
            None,
            key=f"{'pool-result' if phase[0] == 'result' else 'pool-admission'}-{key or 'nokey'}",
            leg=leg,
            op_ident=conn_ident,
            elapsed=time.monotonic() - t0,
            cpu_delta=time.process_time() - cpu0,
            repo_root=repo_root,
            stall_class=stall_class,
            key_claim=claim,
        )

    try:
        threading.Thread(target=_watch, name="pool-admission-stall", daemon=True).start()
    except Exception:  # noqa: BLE001
        return lambda: None
    return done.set


def _pool_dispatch_worker_body(msg: dict, caller: Optional[CallerContext]) -> dict:
    """The `DISPATCH_PROCESS_POOL_SIZE` worker-process target -- identical
    body to `_run_dispatch`, factored out as its own top-level (picklable)
    function because `concurrent.futures.ProcessPoolExecutor.submit` needs
    an importable `__module__`/`__qualname__` target, not a closure or a
    bound method. Runs entirely inside a WORKER PROCESS, so this is the one
    piece of C6's fix that actually gets dispatch off the accept process's
    GIL (see `DISPATCH_PROCESS_POOL_SIZE`'s own comment): the OS, not the
    interpreter lock, schedules concurrent calls to this function across
    `DISPATCH_PROCESS_POOL_SIZE` separate processes.

    `entry_seam.per_request_state`'s contextvars and `coordinator_core.ipc`'s
    own declared-writes scoping are per-PROCESS state, so opening them here
    (inside the worker) is exactly as safe as opening them on the accept
    process's own connection thread was -- each worker process has entirely
    its own contextvar storage, with no cross-process sharing to guard
    against.

    Opens `per_request_state(..., isolated=True)` UNCONDITIONALLY (C3) --
    unlike `_run_dispatch`, this function has no other production shape:
    every call runs inside a freshly-dispatched worker process no concurrent
    request shares, on both transport legs (Windows named pipe, POSIX
    socket), so the `os.environ` identity mirror `isolated=True` opens is
    always safe here and never conditional on a caller-supplied flag.

    STDOUT CAPTURE (W9). This worker's own stdout is bound to `os.devnull`
    by `_bind_null_std_streams` (`_worker_process_init`, `pythonw.exe` spawn)
    -- a handler `print()` here is silently discarded, not merely
    unobserved, unless captured before that binding matters. Same
    `contextlib.redirect_stdout` capture as `_run_dispatch`'s own "STDOUT
    CAPTURE" note, folded into the same `_stderr` sibling field.
    """
    import asyncio
    import contextlib
    import io as _io
    import time as _time

    from coordinator_core.ipc import (
        LATE_COMPLETION,
        MEASUREMENT_SCOPE_PER_OP_PROCESS,
        LateCompletion,
        dispatch_message,
        record_op_process_time,
        resolve_caller_cwd,
        resolve_request_repo,
    )
    from coordinator_core.telemetry.op_latency import new_correlation_id

    diagnostics: list = []
    _handler_stdout = _io.StringIO()
    _handler_stderr = _io.StringIO()
    # C9: this function runs entirely inside a `ProcessPoolExecutor` worker
    # process, one task at a time by the pool's own contract (this
    # function's own docstring above) -- a `time.process_time()` delta taken
    # around the dispatch call is that op's own CPU, uncontaminated by any
    # peer (peers run in SEPARATE worker processes). Recorded under
    # MEASUREMENT_SCOPE_PER_OP_PROCESS -- contrast `_run_dispatch` above,
    # whose accept-process threads share one interpreter and one clock.
    _t_start = _time.time()
    _process_start = _time.process_time()
    _thread_start = _time.thread_time()
    _spawn_start = _spawn_count_or_none()
    _caller_route = "coordinator_core.warm.server._pool_dispatch_worker"
    _preuse_fields: dict = {}
    _corr_id = new_correlation_id()
    session_id = caller.session_id if caller is not None else None
    caller_pid = caller.pid if caller is not None else None
    env_for_bind = caller.env if caller is not None else None
    _restore_worker_environ_to_pristine()
    try:
        with per_request_state(
            env=env_for_bind,
            session_id=session_id,
            settings_home=caller.settings_home if caller is not None else None,
            caller_pid=caller_pid,
            verified_native_actor=caller.verified_native_actor if caller is not None else None,
            diagnostics=diagnostics,
            warm_served=True,
            isolated=True,
        ):
            with contextlib.redirect_stdout(_handler_stdout), contextlib.redirect_stderr(_handler_stderr):
                _late = LateCompletion()
                _late_token = LATE_COMPLETION.set(_late)
                _sink_token = _ipc.PREUSE_ROW_FIELDS_SINK.set(_preuse_fields)
                try:
                    response = _run_joining_handler(
                        dispatch_message(msg, caller=_caller_route, corr_id=_corr_id)
                    )
                finally:
                    _ipc.PREUSE_ROW_FIELDS_SINK.reset(_sink_token)
                    LATE_COMPLETION.reset(_late_token)
                _late_envelope = _late.late_envelope()
                if _late_envelope is not None:
                    response = _late_envelope
    finally:
        _process_ms = (_time.process_time() - _process_start) * 1000.0
        _cpu_ms = (_time.thread_time() - _thread_start) * 1000.0
        _preuse_fields["cpu_ms"] = _cpu_ms
        _repo_root = resolve_request_repo(msg) or resolve_caller_cwd(msg)
        method = msg.get("method") if isinstance(msg, dict) else None
        record_op_process_time(
            op=method if isinstance(method, str) else "<unknown>",
            process_ms=_process_ms,
            measurement_scope=MEASUREMENT_SCOPE_PER_OP_PROCESS,
            source_path="pool_worker",
            t_start=_t_start,
            repo_root=_repo_root,
            sid=session_id or None,
            corr_id=_corr_id,
            spawns=_spawn_delta(_spawn_start, _spawn_count_or_none()),
            caller=_caller_route,
            cpu_ms=_cpu_ms,
        )

    _captured = _handler_stdout.getvalue()
    _captured_stderr = _handler_stderr.getvalue()
    _stderr_lines = list(diagnostics)
    if _captured:
        _stderr_lines.append(_captured)
    if _captured_stderr:
        _stderr_lines.append(_captured_stderr)
    if _stderr_lines and isinstance(response, dict):
        response = {**response, "_stderr": "\n".join(_stderr_lines)}
    if _preuse_fields and isinstance(response, dict):
        response = {**response, _ROW_FIELDS_KEY: dict(_preuse_fields)}
    return response


#: Reserved response key a pool worker uses to hand a `hooks.preuse_*` op's
#: `slow_phase`/`spans` to the accept process; `_pool_dispatch` pops it before
#: the reply, so no caller ever sees it.
_ROW_FIELDS_KEY = "_row_fields"


#: Ceiling on how long `_pool_dispatch` blocks its connection thread waiting for
#: a pool worker's result. NEGATIVE SPEC: strictly shorter than the client's own
#: read deadline (`_withdrawal_deadline_secs` takes the margin off it) -- an equal
#: or longer server deadline replies after the caller gave up, so a withdrawn
#: request reads `indeterminate`. This constant stays the ceiling and the
#: executing bound (`_executing_bound_secs`); the per-op client deadline only narrows it.
_POOL_RESULT_DEADLINE_SECS = MUTATION_READ_DEADLINE_SECS

#: Room left for the server's determinate reply to reach the client: the server
#: withdraws this long (at most a quarter of the client's deadline) before the
#: client gives up, so a withdrawn request reads `not started`, never `indeterminate`.
_WITHDRAW_MARGIN_SECS = 2.0

#: Seconds past its own result deadline that a dispatch may hold an `_AdmissionGate` slot before a
#: waiter reclaims it; above `_HOOK_LANE_IO_HOLD_SECS`, the longest hold any timeout path takes.
_SLOT_LEASE_GRACE_SECS = 5.0


def _withdrawal_deadline_secs(method: Optional[str], msg: Any = None) -> float:
    """Seconds `_pool_dispatch` may spend at the gate plus waiting on the result:
    strictly inside this op's client read deadline. Taken off the per-op deadline
    (which can be below `_POOL_RESULT_DEADLINE_SECS`), never off the constant alone."""
    try:
        client = float(_ipc.mutation_read_deadline_for(method, msg))
    except Exception:  # noqa: BLE001 -- fall back to the constant ceiling
        client = float(_POOL_RESULT_DEADLINE_SECS)
    client = min(client, float(_POOL_RESULT_DEADLINE_SECS))
    return max(0.0, client - min(_WITHDRAW_MARGIN_SECS, client * 0.25))


#: Hook-class methods (`hooks.`, `session.`, `warm_guard.` from the hook fence, plus
#: `bash_guards.`): non-mutating members of these share the capped hook lane.
_HOOK_LANE_PREFIXES = hook_http.ROUTABLE_OP_PREFIXES + ("bash_guards.",)


#: The `entrypoint` the door omits from its frame: the `coordinator-invoke` image, whose
#: `params.argv[0]` is the op name.
_DEFAULT_DOOR_ENTRYPOINT = "coordinator-invoke"

#: The one door entrypoint for every DoE-registered hook (`coordinator/bin/hook-run.py`):
#: its op is the `hooks.<name>` argument, never the entrypoint name.
_HOOK_RUN_ENTRYPOINT = "hook-run"


def _effective_method(msg: Any) -> Any:
    """The op a frame asks for. An `invoke.from_argv` door frame resolves to `params.argv[0]`
    when it targets the default image, and to the named CLI when `params.entrypoint` names
    another (a CLI's first argument is never an op). Every other frame is its own method."""
    method = msg.get("method") if isinstance(msg, Mapping) else None
    if method != "invoke.from_argv":
        return method
    params = msg.get("params")
    if not isinstance(params, Mapping):
        return method
    entrypoint = params.get("entrypoint")
    argv = params.get("argv")
    if entrypoint == _HOOK_RUN_ENTRYPOINT and isinstance(argv, list):
        # Every live harness hook arrives this way: `hook-run [--advisory] hooks.<name>`.
        for arg in argv:
            if isinstance(arg, str) and arg.startswith("hooks."):
                return arg
        return entrypoint
    if entrypoint and entrypoint != _DEFAULT_DOOR_ENTRYPOINT:
        return entrypoint if isinstance(entrypoint, str) else method
    if isinstance(argv, list) and argv:
        return _replay_op_name({"method": method, "params": {"argv": argv}})
    return method


def _tag_wrapper(wrapper: str, op: Any, start_ts: float, end_ts: float) -> None:
    """Add `wrapper` to the ring row this thread just recorded (matched on op and both
    timestamps). `telemetry.record_request` has no `wrapper` keyword; never raises."""
    try:
        for row in reversed(telemetry.request_samples()):
            if row.get("op") == op and row.get("start_ts") == start_ts and row.get("end_ts") == end_ts:
                row["wrapper"] = wrapper
                return
    except Exception:  # noqa: BLE001 -- telemetry never fails a caller
        return


#: Hook-prefixed ops that redraw and guard nothing: they take no reserved hook slot and no hook budget.
_NOT_HOOK_WORK_OPS = frozenset({"hooks.status_line"})


def _is_hook_lane(method: Any) -> bool:
    return (
        isinstance(method, str)
        and method.startswith(_HOOK_LANE_PREFIXES)
        and method not in _NOT_HOOK_WORK_OPS
        and not _op_may_mutate(method)
    )


def _is_hook_prefixed(method: Any) -> bool:
    """True for any hook-prefixed op, read-only or not: the class whose held or unstarted answer is the
    DR-402 allow, since the fail-closed mutation predicate marks hook ops mutating."""
    return (isinstance(method, str) and method.startswith(_HOOK_LANE_PREFIXES)
            and method not in _NOT_HOOK_WORK_OPS)


#: Short ops that take a reserved slot like a hook, so heavy wedged holders cannot starve them.
_LIGHT_MUTATING_OPS = frozenset(
    {"memo.send", "ping", "groupem.roll_call", "groupem.roll_call_status", "host_session.handle"})

#: Ops whose body runs a pytest subprocess: they take the long-op lane, never a dispatch-pool slot.
_LONG_OP_OPS = frozenset(
    {
        "review.reverify",
        "dispatch.test_leg",
        "dispatch.land_run",
        "cutover.gate",
        "repo_setup.copy_console_subprocess_tripwire",
    }
)

#: Ops that land a commit (the op names and the CLI entrypoint that fronts them): they never wait on
#: a dispatch worker held by a long op, and answer `lane_busy` naming the occupant instead.
_COMMIT_CLASS_OPS = frozenset({"ceremony.commit_v2", "session.safe_commit_offer", "coordinator-safe-commit"})


def _is_commit_class(method: Any) -> bool:
    """True for a `_COMMIT_CLASS_OPS` member."""
    return isinstance(method, str) and method in _COMMIT_CLASS_OPS


#: Lane keys of the pool lifecycle helpers. The dispatch and guard lanes keep their bool keys
#: (False / True) so a caller passing the historical `guard` flag still addresses the same lane.
_LANE_DISPATCH = False
_LANE_GUARD = True
_LANE_LONG_OP = "long_op"


def _is_long_op(method: Any) -> bool:
    """True for a `_LONG_OP_OPS` member: runs on the long-op pool, off the dispatch pool."""
    return isinstance(method, str) and method in _LONG_OP_OPS


def _long_op_pool_workers() -> int:
    """Worker count of the long-op pool; also the size of its admission gate. Half the dispatch
    pool, at least 2."""
    return max(2, int(DISPATCH_PROCESS_POOL_SIZE) // 2)


def _long_op_pool_applies(ctx_state: Mapping) -> bool:
    """Long ops get their own pool on a context that owns one, unless its heavy pool was replaced
    by a non-process stand-in and no long-op pool was injected beside it."""
    if "_long_op_pool_lock" not in ctx_state:
        return False
    heavy = ctx_state.get("_dispatch_pool")
    return (
        ctx_state.get("_long_op_pool") is not None
        or heavy is None
        or isinstance(heavy, concurrent.futures.ProcessPoolExecutor)
    )


#: Light ops that never take a dispatch claim: a claim create on a stalled svc dir would park the
#: pool worker, and these ops have no withdrawal guarantee to arbitrate.
_CLAIMLESS_OPS = frozenset({"ping"})


def _guard_pool_applies(ctx_state: Mapping) -> bool:
    """Guard-class ops get their own pool on a context that owns one, unless its heavy pool was
    replaced by a non-process stand-in and no guard pool was injected beside it."""
    if "_guard_pool_lock" not in ctx_state:
        return False
    heavy = ctx_state.get("_dispatch_pool")
    return (
        ctx_state.get("_guard_pool") is not None
        or heavy is None
        or isinstance(heavy, concurrent.futures.ProcessPoolExecutor)
    )


def _guard_pool_workers() -> int:
    """Worker count of the guard pool; also the size of the guard-class admission gate."""
    return max(1, DISPATCH_PROCESS_POOL_SIZE - 1) + _LIGHT_RESERVE_WORKERS


def _is_claimless(method: Any) -> bool:
    """True for a hook-prefixed op or a `_CLAIMLESS_OPS` member: dispatched with no claim file."""
    return isinstance(method, str) and (method in _CLAIMLESS_OPS or method.startswith(_HOOK_LANE_PREFIXES))

#: Pool workers beyond `DISPATCH_PROCESS_POOL_SIZE` that only hook-class and light ops may use.
_LIGHT_RESERVE_WORKERS = 2

#: A recycle victim's record is dropped this long after it was made if no waiting caller consumed it.
_RECYCLED_ENTRY_TTL_SECS = 600.0

#: Ceiling on terminated-but-still-alive workers from recycled pools; at it, a stalled pool is
#: not recycled again and requests are refused as saturated instead of spawning more workers.
#: Boot-floor value; admission reads `_max_retired_workers()`, which follows the headroom ceiling.
_MAX_RETIRED_WORKERS = DISPATCH_PROCESS_POOL_SIZE + _LIGHT_RESERVE_WORKERS


def _max_retired_workers() -> int:
    """`_MAX_RETIRED_WORKERS` at the live pool ceiling: a grown pool leaves that many workers behind a recycle."""
    return _dispatch_pool_ceiling() + _LIGHT_RESERVE_WORKERS

#: Workers started the moment a pool loses one (guard pool; the heavy pool starts one), so the
#: replacement pool's first frames meet booted workers, not a cold `_worker_process_init`.
_HEAL_PREWARM_WORKERS = 2

#: Start method of every worker pool. TRAP: POSIX Python 3.14 defaults to `forkserver`, whose one server
#: process parents the workers of every pool, so its death breaks all of them at once.
_POOL_START_METHOD = "spawn"

#: Guard-pool workers started at engine boot: one per request of a three-run-start burst plus its refire.
_BOOT_PREWARM_GUARD_WORKERS = 4

#: Ceiling on the background prewarm of a replacement pool.
_HEAL_PREWARM_WAIT_SECS = 30.0

#: How long a COMPUTE_ONLY op whose worker died waits for the replacement pool before it falls
#: back to running in the accept process; half the door's 8s hook read deadline.
_HEAL_RETRY_WAIT_SECS = 4.0


_PREWARM_BUG_BLITZ_MODULES = (
    "coordinator_core.hooks.submit_bug_blitz",
    "coordinator_core.bug_blitz.evidence",
    "coordinator_core.bug_blitz.mint",
    # Function-local dependencies of grind composition and mint settlement.
    "coordinator_core.backlog_grind_assemble",
    "coordinator_core.ops.test_leg_run",
    "coordinator_core.ops.review_reverify_probe",
    "coordinator_core.ops.ceremony.commit_v2",
    "coordinator_core.ops.session.safe_commit_offer",
    "coordinator_core.resolution.facade",
    "coordinator_core.warm.workflow_peer",
)

#: Modules the submit ops import inside function bodies.
_PREWARM_SUBMIT_MODULES = (
    *_PREWARM_BUG_BLITZ_MODULES,
    "coordinator_core.sizing_assemble",
    "coordinator_core.roadmap.plan_gate",
    "coordinator_core.roadmap.gate_v2",
    "coordinator_core.roadmap.blitz_land",
    "coordinator_core.roadmap.authoring_constraints",
    "coordinator_core.bash_guards.guard_heavy_command_admission",
    "coordinator_core.install.write_surface",
    "coordinator_core.ops.invoke_from_argv",
    "coordinator_core.hooks._engine_ask_gates",
    "coordinator_core.warm.serve_classifier",
    "coordinator_core.bash_guards._rag_serving",
    "coordinator_core.engine_provenance_counter",
    "coordinator_core.telemetry.log_rotation",
    "coordinator_core.install.provisioned_interpreter",
    "tomllib",
)


def _prewarm_noop() -> None:
    """Submitted to a fresh pool so `_worker_process_init` runs, and the dispatch core and the submit op are
    imported, before a real frame needs them."""
    import importlib

    from coordinator_core import ipc
    from coordinator_core.ops._registry_map import OP_MODULE_MAP

    ipc.resolve_request_repo  # noqa: B018 -- the import is the warmth
    module = OP_MODULE_MAP.get("hooks.submit_engine_ask")
    if module:
        importlib.import_module(module)
        from coordinator_core.hooks import _eager_import_all as _hooks_eager_import_all

        _hooks_eager_import_all()
        import pkgutil

        package = importlib.import_module("coordinator_core.ops.dispatch_emit")
        for info in pkgutil.iter_modules(package.__path__):
            importlib.import_module(f"{package.__name__}.{info.name}")
        for name in _PREWARM_SUBMIT_MODULES:
            importlib.import_module(name)
    _prewarm_guard_bodies()
    _prewarm_op_modules()


#: Modules `engine.drift` imports inside its call path (engine_version, probe_engine_drift).
_PREWARM_ENGINE_DRIFT_MODULES = (
    "coordinator_core.engine_root",
    "coordinator_core.git.git_state",
    "coordinator_core.git.repo_root",
    "coordinator_core.warm.skew",
)


def _prewarm_op_modules() -> None:
    """Import every module OP_MODULE_MAP names, so a dispatch never reads a cold module off disk.

    TRAP: a failed import is swallowed here and reported by the dispatch that needs it."""
    import importlib

    from coordinator_core.ops._registry_map import OP_MODULE_MAP

    for name in (*sorted(set(OP_MODULE_MAP.values())), *_PREWARM_ENGINE_DRIFT_MODULES):
        try:
            importlib.import_module(name)
        except Exception:  # noqa: BLE001 -- dispatch re-imports and reports its own failure
            pass


#: Packages whose guard bodies the hook chains import lazily, per check.
_PREWARM_GUARD_PACKAGES = ("coordinator_core.bash_guards", "coordinator_core.write_guards")


def _prewarm_guard_bodies() -> None:
    """Import every guard body (~0.2s CPU warm) so a fresh worker's first hooks do not pay it.

    TRAP: left lazy, a just-restarted engine's first hooks imported ~240 modules each under Defender
    load, 2-3s wall on near-zero CPU, and tripped the stall arm on every publish (2026-11-19, live)."""
    import importlib
    import pkgutil

    # Not pkgutil.walk_packages: it imports every subpackage it descends into, `tests` included.
    pending = list(_PREWARM_GUARD_PACKAGES)
    while pending:
        try:
            package = importlib.import_module(pending.pop())
        except Exception:  # noqa: BLE001 -- a guard that fails to import fails on its own first call
            continue
        for info in pkgutil.iter_modules(getattr(package, "__path__", ())):
            if info.name == "tests":
                continue
            name = f"{package.__name__}.{info.name}"
            if info.ispkg:
                pending.append(name)
                continue
            try:
                importlib.import_module(name)
            except Exception:  # noqa: BLE001 -- as above
                pass


def _is_light_mutating(method: Any) -> bool:
    """True for a hook-prefixed op the fail-closed mutation predicate classifies as mutating
    (e.g. `hooks.preuse_write_dispatch`), or a named short mutating op."""
    return isinstance(method, str) and (method in _LIGHT_MUTATING_OPS or _is_hook_prefixed(method))


_QUEUES_ON_SATURATION_OPS = frozenset({"dispatch.ask_gate"})


def _stall_arm_secs(deadline: float) -> float:
    """Stall-dump arming delay: `STALL_DUMP_SECS`, or half this op's withdrawal budget when that is
    shorter, so an op that crosses its budget always has a dump on disk first."""
    return min(STALL_DUMP_SECS, deadline * 0.5) if deadline > 0 else STALL_DUMP_SECS


def _name_stall_dump(data: dict, dump_note: str) -> None:
    """Put the dump path in `error.data` as `stall_dump`, or the reason none exists as
    `stall_dump_absent_reason`. `dump_note` is `_ensure_overdue_stall_dump`'s sentence."""
    diagnosis = data.get("diagnosis") if isinstance(data.get("diagnosis"), dict) else {}
    if dump_note.startswith("Stall dump:") and diagnosis.get("stall_dump"):
        data["stall_dump"] = diagnosis["stall_dump"]
    else:
        data["stall_dump_absent_reason"] = dump_note.replace("No stall dump written: ", "", 1)


def _name_stall_dir(response: Any, stall_dir) -> None:
    """Append `Stall dir: <dir>.` to a -32004 reply's message and set `error.data.stall_dir`, so a
    caller whose op was cut finds the dumps. Idempotent; leaves every other reply untouched."""
    error = response.get("error") if isinstance(response, dict) else None
    if not stall_dir or not isinstance(error, dict) or error.get("code") != WARM_DISPATCH_INDETERMINATE:
        return
    sentence = f"Stall dir: {stall_dir}."
    # The literal is the suffix `client._indeterminate_envelope` / `ipc._timeout_error_envelope` append.
    message = str(error.get("message", "")).replace(" stall_dir=unknown", "")
    if sentence not in message and f"stall_dir={stall_dir}" not in message:
        message = f"{message} {sentence}".strip()
    error["message"] = message
    if not isinstance(error.get("data"), dict):
        error["data"] = {}
    if error["data"].get("stall_dir") in (None, "", "unknown"):
        error["data"]["stall_dir"] = str(stall_dir)


#: Longest a recycling thread waits for the killed ops' stall records; a slower disk finishes them late.
_RECYCLE_DUMP_WAIT_SECS = 0.5


def _capture_recycle_stacks(stall_dir, claim_dir, victims: list) -> None:
    """Write one `<key>-recycle` stall record per victim (`{"op", "dispatch_key", "root"}` dicts) and
    set its `stall_dump`: the killed worker's own record when one exists, else this record. The
    `-recycle` suffix keeps the hang-restart count from reading it as a stall. Bounded by
    `_RECYCLE_DUMP_WAIT_SECS`; a late finish still fills `stall_dump`. Never raises."""
    from coordinator_core.bounded_io import run_bounded

    def _write() -> None:
        for info in victims:
            key = info.get("dispatch_key")
            safe = key if _is_safe_dispatch_key(key) else "nokey"
            worker_dump = None
            try:
                claim = _claim_path(claim_dir, key) if safe != "nokey" else None
                pid = int(claim.read_text(encoding="ascii").strip()) if claim is not None else None
                worker_dump = _stall_record_for(stall_dir, pid, safe)
            except (OSError, ValueError):
                worker_dump = None
            written = _write_stall_record(
                stall_dir,
                None,
                key=f"{safe}-recycle",
                leg=json.dumps(
                    {
                        "leg": "coordinator_core/warm/server.py::_recycle_stalled_pool",
                        "kind": "kill",
                        "op": info.get("op"),
                        "worker_dump": str(worker_dump) if worker_dump else None,
                    }
                ),
                op_ident=threading.get_ident(),
                repo_root=info.get("root"),
                full=True,
                stall_class="pool-recycle",
                sample_box=False,
            )
            chosen = worker_dump or written
            if chosen is not None:
                info["stall_dump"] = str(chosen)

    try:
        run_bounded(f"recycle-dump:{stall_dir}", _write, deadline=_RECYCLE_DUMP_WAIT_SECS, default=None)
    except Exception:  # noqa: BLE001 -- diagnostics never stop a recycle
        pass


_POOL_RECYCLED_MESSAGE = (
    "warm dispatch killed: the warm engine recycled its stalled dispatch pool while this op ({op}) "
    "was running, and its worker was terminated. It was NOT retried. {outcome}"
)


def _pool_recycled_envelope(msg: dict, info: dict, stall_dir) -> dict:
    """The definite failure a caller gets when a pool recycle killed its op: names the op and the
    stall dump taken before the kill. A mutating op is `WARM_DISPATCH_INDETERMINATE` (it may have
    half-applied: reconcile, never resend); a read-only one is `INTERNAL_ERROR`, safe to re-run."""
    op = info.get("op") or msg.get("method")
    mutating = _op_may_mutate(_effective_method(msg))
    outcome = (
        "It may have partly applied: poll warm.request_status for its dispatch key and reconcile "
        "against real state; never resend it blind."
        if mutating
        else "It is read-only, so re-running it is safe."
    )
    dump = info.get("stall_dump")
    text = _POOL_RECYCLED_MESSAGE.format(op=op, outcome=outcome)
    text += f" Stall dump: {dump}." if dump else " No stall dump was written before the kill."
    diagnosis: dict = {"phase": "recycled", "op": op}
    if dump:
        diagnosis["stall_dump"] = str(dump)
    envelope = {
        "jsonrpc": "2.0",
        "id": msg.get("id"),
        "error": {
            "code": WARM_DISPATCH_INDETERMINATE if mutating else INTERNAL_ERROR,
            "message": text,
            "data": {"diagnosis": diagnosis},
        },
    }
    _name_stall_dir(envelope, stall_dir)
    return envelope


class StallDirPointerRefused(RuntimeError):
    """The settings home that names the stall-dir pointer is absent."""


STALL_DIR_POINTER_NAME = "warm-stall-dir.txt"


def publish_stall_dir_pointer(stall_dir) -> Path:
    """Write `stall_dir` to `<settings home>/state/warm-stall-dir.txt`, where a door finds the dumps.
    Raises `StallDirPointerRefused` naming `COORDINATOR_SETTINGS_HOME` when that home is not a
    directory. Replaces the file atomically and leaves no temp file behind."""
    from coordinator_core._settings_home import settings_home

    home = settings_home()
    if not Path(home).is_dir():
        raise StallDirPointerRefused(
            f"COORDINATOR_SETTINGS_HOME resolves to {home}, which is not a directory: "
            f"the stall dir {stall_dir} was not published."
        )
    target = Path(home) / "state" / STALL_DIR_POINTER_NAME
    target.parent.mkdir(parents=True, exist_ok=True)
    from coordinator_core.atomic_replace import atomic_write_bytes

    atomic_write_bytes(target, str(stall_dir).encode("utf-8"), preserve_mode=False)
    return target


def _owns_stall_dir_pointer() -> bool:
    """Whether this serving process may name its stall dir in the settings home: not when its service folder was redirected
    (`breadcrumb.RUNTIME_BASE_ENV`), which a test or a falsifier does while the settings home may still be the box's own."""
    return not os.environ.get(breadcrumb.RUNTIME_BASE_ENV, "").strip()


def _publish_stall_dir_pointer_logged(stall_dir) -> None:
    try:
        publish_stall_dir_pointer(stall_dir)
    except Exception:  # noqa: BLE001 -- a missing pointer never stops dispatch; the refusal is logged
        import logging

        logging.getLogger(__name__).warning("stall-dir pointer not published", exc_info=True)


_POOL_BROKEN_INDETERMINATE_MESSAGE = (
    "warm dispatch indeterminate: this MUTATING op was submitted to the warm "
    "engine's dispatch process pool, and the worker executing it died "
    "(BrokenProcessPool) before a result came back. The op may have "
    "COMPLETED -- a dead worker is not proof the work was not performed. "
    "Reconcile against real state (e.g. `git log`) before re-running; "
    "re-running blind is how a duplicate commit happens. Deliberately NOT "
    "re-run in-process here: re-executing a delivered mutation whose "
    "outcome is unknown is exactly the double-execution this refusal "
    "prevents."
)


#: A DETERMINATE refusal: the request queued past `_POOL_RESULT_DEADLINE_SECS`
#: and was cancelled before any worker picked it up. Worded so it cannot be read
#: as the outcome-unknown case, because the two demand opposite responses.
_POOL_NOT_STARTED_MESSAGE = (
    "warm dispatch not started: the request waited {0:.0f}s in the warm engine's "
    "dispatch queue and was withdrawn before any worker ran it. Nothing was "
    "executed or written; it is safe to re-run."
).format(_POOL_RESULT_DEADLINE_SECS)


def _pool_not_started_envelope(msg: dict, occupancy: Optional[dict] = None) -> dict:
    """The envelope for a request cancelled before it started.

    POOL_NOT_STARTED_ERROR, never WARM_DISPATCH_INDETERMINATE: the whole value of the
    successful cancel is that it PROVES the op did not run, and an indeterminate
    code would throw that proof away and tell a caller to reconcile a write that
    cannot exist.

    `occupancy` (`pool_size`, `outstanding`) tells the single re-run whether the
    queue was saturated: outstanding >= pool_size means every worker was taken.
    """
    diagnosis: dict = {"phase": "queued", "op": msg.get("method")}
    if occupancy:
        diagnosis.update(occupancy)
    return {
        "jsonrpc": "2.0",
        "id": msg.get("id"),
        "error": {
            "code": POOL_NOT_STARTED_ERROR,
            "message": _POOL_NOT_STARTED_MESSAGE,
            "data": {"diagnosis": diagnosis},
        },
    }


#: Upper bound on `_ctx_shutdown` waiting for cancelled-queue connections to write their reply.
_CANCELLED_REPLY_SETTLE_SECS = 2.0

#: The `failure_text` journaled for a request still running when a skew exit's drain ceiling passed.
_SKEW_CUT_MESSAGE = "cut_by_skew"

_POOL_SATURATED_MESSAGE = (
    "warm dispatch refused: {scope} past {secs:.0f}s, so this "
    "request was not submitted. Nothing was executed or written; it is safe to re-run "
    "once a holder finishes."
)


def _saturation_scope(holders: int, size: int, workers: int) -> str:
    """`every dispatch worker` only when the holders fill the whole worker pool; else the sized gate."""
    if holders >= workers:
        return f"every dispatch worker ({workers}) has held a task"
    return f"{holders} of {size} dispatch slots (gate size; {workers} pool workers) hold a task"


def _saturation_holders_sentence(diagnosis: dict) -> str:
    """The holders as message text: the door relays `error.message` only, never `error.data`, so
    the pinning ops reach the caller here."""
    def _count(ops: list) -> str:
        counts: dict = {}
        for op in ops:
            counts[op] = counts.get(op, 0) + 1
        return ", ".join(f"{op} x{n}" if n > 1 else str(op) for op, n in sorted(counts.items(), key=lambda kv: str(kv[0])))

    parts = []
    for label, key in (("hung", "hung"), ("io-wait", "io_wait")):
        ops = diagnosis.get(key) or []
        if ops:
            parts.append(f"{label}: {_count(ops)}")
    if not parts and diagnosis.get("holders"):
        parts.append(f"holders: {_count(diagnosis['holders'])}")
    if diagnosis.get("stall_dump"):
        parts.append(f"stall_dir={diagnosis['stall_dump']}")
    return (" Holders -- " + "; ".join(parts) + ".") if parts else ""


def _lane_busy_envelope(msg: dict, occupants: list) -> dict:
    """Determinate refusal (POOL_NOT_STARTED_ERROR): the request was never submitted because every
    dispatch worker is held and a long op is among the holders. `occupants` are
    `{op, age_secs, dispatch_key, worker_pid}` rows from the worker claim table; the message names
    them because the door relays `error.message` only."""
    named = ", ".join(
        f"{o.get('op')} (key {o.get('dispatch_key') or 'none'}, worker pid {o.get('worker_pid') or 'unknown'}, "
        f"{float(o.get('age_secs') or 0.0):.0f}s)"
        for o in occupants
    )
    return {
        "jsonrpc": "2.0",
        "id": msg.get("id"),
        "error": {
            "code": POOL_NOT_STARTED_ERROR,
            "message": (
                f"lane_busy: every dispatch worker is held and {named or 'a long op'} occupies one, so this "
                "commit-class request was not submitted. Nothing was executed or written; it is safe to re-run "
                "once the occupant finishes."
            ),
            "data": {"diagnosis": {"phase": "lane_busy", "op": msg.get("method"), "occupants": occupants}},
        },
    }


def _pool_saturated_envelope(
    msg: dict, holders: list, stall_dump, hung: Optional[list] = None, io_wait: Optional[list] = None
) -> dict:
    """Determinate refusal (POOL_NOT_STARTED_ERROR, never indeterminate): the request was
    never submitted. `holders` names the ops pinning the workers; `hung` / `io_wait`, when given,
    split them by class."""
    size = _dispatch_pool_size()
    workers = _dispatch_pool_ceiling()
    diagnosis: dict = {
        "phase": "saturated",
        "op": msg.get("method"),
        "pool_size": size,
        "pool_ceiling": workers,
        "holders": holders,
    }
    if hung is not None or io_wait is not None:
        diagnosis["hung"] = list(hung or [])
        diagnosis["io_wait"] = list(io_wait or [])
    if stall_dump:
        diagnosis["stall_dump"] = str(stall_dump)
    return {
        "jsonrpc": "2.0",
        "id": msg.get("id"),
        "error": {
            "code": POOL_NOT_STARTED_ERROR,
            "message": _POOL_SATURATED_MESSAGE.format(
                scope=_saturation_scope(len(holders), size, workers), secs=STALL_DUMP_SECS
            )
            + _saturation_holders_sentence(diagnosis),
            "data": {"diagnosis": diagnosis},
        },
    }


def _ensure_overdue_stall_dump(
    diagnosis: dict, stall_dir, dispatch_key: Optional[str], elapsed: float, repo_root=None,
    stall_class: Optional[str] = None,
) -> str:
    """Make sure a budget-crossing stall has a durable record. Reuses the worker's record when
    `diagnosis` names one under `stall_dir`, else writes this thread's all-thread dump. Returns
    the sentence appended to the -32004 message: the dump path, or that none was written."""
    existing = diagnosis.get("stall_dump")
    if existing and stall_dir and str(existing).endswith(".txt") and Path(existing).parent == Path(stall_dir):
        return f"Stall dump: {existing}."
    if not stall_dir:
        return "No stall dump written: no stall directory is configured."
    key = f"overdue-{dispatch_key if _is_safe_dispatch_key(dispatch_key) else 'nokey'}"
    written = _write_stall_record(
        stall_dir,
        None,
        key=key,
        leg=json.dumps({"leg": "coordinator_core/warm/server.py::_pool_dispatch:result", "kind": "wait"}),
        op_ident=threading.get_ident(),
        elapsed=elapsed,
        repo_root=repo_root,
        stall_class=stall_class,
        sample_box=False,
    )
    if written is None:
        return "No stall dump written: the stall directory refused the write."
    diagnosis["stall_dump"] = str(written)
    return f"Stall dump: {written}."


def _running_phase_diagnosis(claim: Optional[Path], stderr_dir, stall_dir=None) -> dict:
    """`phase: running` plus the holding worker's durable stall record when one
    exists, else its stderr log, read from the pid its claim file records.
    Falls back to the log directory when the claim carries no pid yet. Never
    raises."""
    diagnosis: dict = {"phase": "running"}
    pid = None
    try:
        if claim is not None:
            pid = int(claim.read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        pid = None
    record = _stall_record_for(stall_dir, pid, claim.name) if claim is not None else None
    if record is not None:
        diagnosis["stall_dump"] = str(record)
    elif stderr_dir:
        diagnosis["stall_dump"] = str(
            _worker_stderr_log(stderr_dir, pid) if pid is not None else stderr_dir
        )
    leg = None
    try:
        if claim is not None:
            leg = json.loads(_leg_path(claim).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        leg = None
    if leg is None and record is not None:
        try:
            line = record.read_text(encoding="utf-8").split("\n", 2)[1]
            leg = json.loads(line.partition("leg: ")[2])
        except (OSError, ValueError, IndexError):
            leg = None
    if isinstance(leg, dict) and leg.get("leg"):
        diagnosis["blocked_leg"] = leg
    return diagnosis


_RECONCILE_COMMAND_TEMPLATE = (
    '"${{COORDINATOR_SETTINGS_HOME:-$HOME/{home_name}}}/bin/coordinator-invoke" '
    "{method} '{{\"key\":\"{key}\",\"wait_secs\":{wait},"
    "\"expect_engine\":{{\"pid\":{pid},\"boot_ns\":{boot_ns}}}}}' --bare"
)


def _with_reconcile_route(envelope: dict, dispatch_key: Optional[str]) -> dict:
    """Name the poll on a keyed -32004: `error.data` gains `dispatch_key`,
    `reconcile` and the runnable door-form `reconcile_command`. A keyless
    envelope is returned untouched (nothing to poll)."""
    error = envelope.get("error") if isinstance(envelope, dict) else None
    if dispatch_key is None or not isinstance(error, dict) or not _is_safe_dispatch_key(dispatch_key):
        return envelope
    data = error.get("data")
    if not isinstance(data, dict):
        data = {}
        error["data"] = data
    data["dispatch_key"] = dispatch_key
    data["reconcile"] = _REQUEST_STATUS_METHOD
    data["engine_pid"] = os.getpid()
    data["engine_boot_ns"] = _ack_store.boot_ns
    from coordinator_core._settings_home import settings_home_basename
    from coordinator_core.ops.dispatch_emit.invoke_form import bind_settings_home

    data["reconcile_command"] = bind_settings_home(_RECONCILE_COMMAND_TEMPLATE.format(
        home_name=settings_home_basename(),
        method=_REQUEST_STATUS_METHOD,
        key=dispatch_key,
        wait=int(_POOL_RESULT_DEADLINE_SECS),
        pid=os.getpid(),
        boot_ns=_ack_store.boot_ns,
    ))
    return envelope


def _stamp_pool_future(
    dispatch_key: str,
    future: "concurrent.futures.Future",
    claim: Optional[Path] = None,
    not_dispatched: bool = False,
) -> None:
    """Stamp from the resolved future; with `claim`, then release that file. `not_dispatched`: the
    withdrawn-claim marker was already stripped from the reply, so stamp `not-dispatched`."""
    try:
        if not_dispatched:
            _ack_store.stamp(dispatch_key, dispatch_ack.OUTCOME_NOT_DISPATCHED)
        else:
            _stamp_pool_future_outcome(dispatch_key, future)
    finally:
        _release_claim(claim)


_stamp_queue: "queue.SimpleQueue" = queue.SimpleQueue()
_stamp_writer_lock = threading.Lock()
_stamp_writer: Optional[threading.Thread] = None


def _stamp_writer_loop() -> None:
    while True:
        item = _stamp_queue.get()
        dispatch_key = item[0]
        try:
            if callable(dispatch_key):
                dispatch_key()
            else:
                _stamp_pool_future(*item)
        except Exception as exc:  # noqa: BLE001 -- one failed stamp must not end the writer
            print(f"[warm-server] ack stamp failed for {dispatch_key}: {exc!r}", file=sys.stderr)


def _queue_stamp(*item: Any) -> None:
    """Hand the single writer thread the arguments of `_stamp_pool_future`, or one callable. In order, so a
    journal entry replaced after a stamp is not written over by it."""
    global _stamp_writer
    _stamp_queue.put(item)
    if _stamp_writer is None or not _stamp_writer.is_alive():
        with _stamp_writer_lock:
            if _stamp_writer is None or not _stamp_writer.is_alive():
                _stamp_writer = threading.Thread(target=_stamp_writer_loop, name="ack-stamp-writer", daemon=True)
                _stamp_writer.start()


def _stamp_pool_future_async(
    dispatch_key: str,
    future: "concurrent.futures.Future",
    claim: Optional[Path] = None,
) -> None:
    """Done-callback entry: queue the stamp for the single writer thread. The callback runs on the
    ProcessPoolExecutor management thread, which must never wait on a journal write (a slow disk
    there stops every other future of the pool from resolving)."""
    # The withdrawn-claim marker is stripped here, on the callback thread, because the connection
    # thread returns this same dict as the reply: stripping it from the writer thread would let a
    # backlogged writer leak the marker to the client.
    not_dispatched = False
    if not future.cancelled() and future.exception() is None:
        result = future.result()
        not_dispatched = isinstance(result, dict) and bool(result.pop(_NOT_DISPATCHED_MARKER, None))
    _queue_stamp(dispatch_key, future, claim, not_dispatched)


def _worker_locator(claim: Path, pool: Any) -> Callable[[], Optional[tuple]]:
    """`AckStore.bind_worker` locator for a dispatch submitted to `pool`: the pid the worker wrote into
    `claim` when it took it, with that worker's `Process.is_alive` when the pool still lists it. None
    until a worker claims (and when the claim names this process: an accept-side withdrawal)."""

    def locate() -> Optional[tuple]:
        try:
            pid = int(claim.read_text(encoding="ascii").strip())
        except (OSError, ValueError):
            return None
        if pid == os.getpid():
            return None
        proc = (getattr(pool, "_processes", None) or {}).get(pid)
        return pid, (proc.is_alive if proc is not None else None)

    return locate


def _release_claim(claim: Optional[Path]) -> None:
    if claim is None:
        return
    leg = _leg_path(claim)
    for path in (claim, leg, leg.with_name(leg.name + ".tmp")):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def _record_pool_timeout(msg: dict, t_start: float, diagnosis: dict) -> None:
    """Op-latency `timeout` row for a running-phase -32004, carrying the blocked
    leg. Never raises."""
    try:
        from coordinator_core.ipc import resolve_caller_cwd, resolve_request_repo

        leg = diagnosis.get("blocked_leg")
        op_latency.record_op_latency(
            op=msg.get("method") if isinstance(msg.get("method"), str) else "<unknown>",
            t_start=t_start,
            elapsed_ms=(time.time() - t_start) * 1000.0,
            outcome="timeout",
            repo_root=resolve_request_repo(msg) or resolve_caller_cwd(msg),
            error_code=WARM_DISPATCH_INDETERMINATE,
            error_kind="pool deadline: op still running",
            blocked_leg=leg.get("leg") if isinstance(leg, dict) else None,
        )
    except Exception:  # noqa: BLE001
        pass


def _release_loss_hold(future: Any, dispatch_key: Optional[str]) -> None:
    """The connection thread stops waiting on a held `future`: the callback stamps as usual again,
    and a loss it already skipped is stamped here."""
    if not getattr(future, "_loss_held", False):
        return
    future._loss_held = False
    if future.done() and not future.cancelled() and isinstance(future.exception(), BrokenProcessPool):
        _ack_store.stamp(dispatch_key, dispatch_ack.OUTCOME_WORKER_LOST)


def _hook_payload(msg: Mapping) -> Mapping:
    """The hook payload of a frame: a `hooks.*` frame's own params, or the JSON an `invoke.from_argv`
    frame carries in `params.stdin`. Empty when there is none."""
    params = msg.get("params")
    if msg.get("method") == "invoke.from_argv":
        stdin = params.get("stdin") if isinstance(params, Mapping) else None
        if not isinstance(stdin, str):
            return {}
        try:
            params = json.loads(stdin)
        except ValueError:
            return {}
    return payload_of(params)


def _question_as_hook_op(msg: Mapping, caller: Optional[CallerContext]) -> Optional[dict]:
    """The guard op an `invoke.from_argv` hook frame asks, as a direct frame; `msg` itself when it already
    is one. None when hook-run does more than dispatch the op, or when the question can mint a run and
    must not be left running behind a cold one, so only a cold run can answer it.

    TRAP: serving `invoke.from_argv` in this process swaps its cwd, environment and std streams, which
    loses the verdicts of overlapping questions and is inherited by a worker started meanwhile."""
    if _hook_payload(msg).get("tool_name") == "Workflow":
        return None
    if msg.get("method") != "invoke.from_argv":
        return dict(msg)
    params = msg["params"]
    argv = params.get("argv")
    if params.get("entrypoint") != "hook-run" or not isinstance(argv, list) or not argv:
        return None
    op = argv[-1] if argv in ([argv[-1]], ["--stdin-hook", argv[-1]]) else None  # both doors strip the flag
    if not _is_hook_prefixed(op) or op in WORKTREE_SCOPED_OPS:
        return None
    event = {"cwd": params.get("cwd"), **json.loads(params["stdin"])}
    if not isinstance(event.get("env"), dict):
        home = {k: os.environ[k] for k in ("HOME", "USERPROFILE") if k in os.environ}
        event["env"] = {**home, **(caller.env if caller is not None and caller.env else {})}
    payload = hook_http.payload_from_event(event, hook_http.FORWARDED_ENV_NAMES)
    return {"jsonrpc": "2.0", "id": msg.get("id"), "method": op, "params": {"payload": payload}}


def _question_cwd(msg: Mapping) -> Optional[str]:
    """The folder a worker or a cold run would stand in for this question."""
    params = msg.get("params")
    asked = params.get("cwd") if isinstance(params, Mapping) and msg.get("method") == "invoke.from_argv" else None
    return asked or _hook_payload(msg).get("cwd")


#: Longest a question may wait for a place and run in this process; it leaves the door time for a cold run. One answer takes
#: about 40 ms, 24 at once under 300 ms.
_ANSWER_HERE_SECS = 2.0

#: Questions running in this process at once, those left behind after `_ANSWER_HERE_SECS` included, so
#: a wedged guard cannot pile up threads here. One more waits for a place, then goes cold.
_ANSWERS_HERE = threading.BoundedSemaphore(24)

#: What a question asked again on a fresh worker keeps of its hook budget for the run itself.
_FRESH_WORKER_RUN_SECS = 1.0


def _ask_cold(msg: Mapping, why: str, dispatch_key: Optional[str], unjudged: str = "") -> dict:
    """The refusal on which the door and `warm.client` run the call in the caller's own process. `unjudged` goes
    under `_NO_VERDICT_KEY`."""
    if dispatch_key is not None:
        _ack_store.stamp(dispatch_key, dispatch_ack.OUTCOME_NOT_DISPATCHED)
    return {
        "jsonrpc": "2.0",
        "id": msg.get("id"),
        "error": {"code": _ENTRYPOINT_NOT_WARM_LOADABLE_ERROR, "message": f"{msg.get('method')}: {why}; runs cold"},
        **({_NO_VERDICT_KEY: unjudged} if unjudged else {}),
    }


def _names_irreversible_command(msg: Mapping) -> bool:
    """True when the hook payload's command is in the closed irreversible set the door also denies unchecked."""
    from coordinator_core.hooks.preuse_bash_dispatch import _irreversible_on_import_failure

    tool_input = _hook_payload(msg).get("tool_input")
    command = tool_input.get("command") if isinstance(tool_input, Mapping) else None
    return _irreversible_on_import_failure(command) is not None


def _is_reaskable_guard(msg: Mapping, eff: Any, started: bool) -> bool:
    """True when a frame whose worker was lost is safe to ask again: a hook op answering a PreToolUse
    question. A started Workflow question is not, because it can mint a run. Parses the payload, so it
    is asked only once a worker is lost."""
    if not _is_hook_prefixed(eff):
        return False
    payload = _hook_payload(msg)
    if payload.get("hook_event_name") != "PreToolUse":
        return False
    return not (started and payload.get("tool_name") == "Workflow")


def _stamp_pool_future_outcome(dispatch_key: str, future: "concurrent.futures.Future") -> None:
    """`_pool_dispatch`'s done-callback stamp leg (contract § 3). Fires once
    the pool future actually resolves -- normal return, a raised
    `BrokenProcessPool`, or a successful pre-dispatch cancel -- covering the
    completion this connection thread's own blocking `future.result()` call
    may have already timed out on and answered indeterminately. Also fires
    (as a harmless no-op re-stamp; `AckStore.stamp` only stamps an
    `_ADMITTED` record) when the connection thread's own except-block already
    stamped the same key directly, e.g. `BrokenProcessPool`'s `worker-lost`
    or a successful cancel's `not-dispatched`.
    """
    if getattr(future, "_answered_here", False):
        return  # the key gets the answer the caller got
    if future.cancelled():
        _ack_store.stamp(dispatch_key, dispatch_ack.OUTCOME_NOT_DISPATCHED)
        return
    try:
        exc = future.exception()
    except Exception:  # noqa: BLE001 -- stamping must never raise on the caller's behalf
        exc = None
    if isinstance(exc, BrokenProcessPool):
        if not getattr(future, "_loss_held", False):
            _ack_store.stamp(dispatch_key, dispatch_ack.OUTCOME_WORKER_LOST)
        return
    if exc is not None:
        return
    try:
        result = future.result()
    except Exception:  # noqa: BLE001 -- see above
        return
    if isinstance(result, dict) and result.pop(_NOT_DISPATCHED_MARKER, None):
        _ack_store.stamp(dispatch_key, dispatch_ack.OUTCOME_NOT_DISPATCHED)
        return
    _stamp_dispatch_outcome(dispatch_key, result)


#: Bound on the dead worker's stderr tail carried in the envelope.
_WORKER_STDERR_TAIL_BYTES = 2048

#: How long the post-mortem waits for a dying pool's processes to report an
#: exit code; the pool terminates survivors only after it marks itself broken.
_WORKER_EXIT_SETTLE_SECS = 1.0

_WORKER_STDERR_DIRNAME = "pool-worker-stderr"

#: Module-level so the file object outlives `_bind_worker_stderr_log`'s frame.
_WORKER_STDERR_FILE = None


def _worker_stderr_log(stderr_dir, pid: int) -> Path:
    return Path(stderr_dir) / f"{pid}.log"


def _bind_worker_stderr_log(stderr_dir) -> None:
    """Point this worker's `sys.stderr` and `faulthandler` at `<dir>/<pid>.log`
    so the server can read the tail of a worker that died. A resident server
    is detached with stderr discarded, so without a file nothing a dying
    worker writes survives it. Best-effort: an unwritable dir leaves stderr
    as it was."""
    global _WORKER_STDERR_FILE
    if not stderr_dir:
        return
    fh = None
    try:
        Path(stderr_dir).mkdir(parents=True, exist_ok=True)
        fh = open(
            _worker_stderr_log(stderr_dir, os.getpid()),
            "w", buffering=1, encoding="utf-8", newline="\n",
        )
        faulthandler.enable(file=fh, all_threads=True)
    except Exception:  # noqa: BLE001 -- diagnostics must never stop a worker booting
        if fh is not None:
            fh.close()
        return
    _WORKER_STDERR_FILE = fh
    sys.stderr = fh


_WORKER_CRASHES_DIRNAME = "worker-crashes"

#: Newest crash records kept under `<stall_dir>/worker-crashes`; older ones are deleted.
WORKER_CRASH_KEEP = 20

#: Tail of a worker log scanned for the fatal-handler header.
_WORKER_CRASH_SCAN_BYTES = 1 << 20

_FATAL_MARK = b"Fatal Python error"


def _record_current_op(msg: Any) -> None:
    """Write `op: <effective method> <utc ts>` to this worker's stderr log, so a fatal-signal dump
    is followed by the op that was running. The log is line-buffered: the line is on disk before
    the op starts. No-op without a bound log. Never raises."""
    fh = _WORKER_STDERR_FILE
    if fh is None:
        return
    try:
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        fh.write(f"op: {_effective_method(msg)} {stamp}\n")
    except Exception:  # noqa: BLE001 -- a diagnostics line never fails an op
        pass


def _trim_worker_crashes(crash_dir: Path) -> None:
    try:
        with os.scandir(crash_dir) as it:
            names = [e.name for e in it if e.name.endswith(".log")]
    except Exception:  # noqa: BLE001
        return
    aged = []
    for n in names:
        try:
            aged.append((os.stat(crash_dir / n).st_mtime, n))
        except OSError:
            continue
    aged.sort(reverse=True)
    for _mtime, old in aged[WORKER_CRASH_KEEP:]:
        try:
            (crash_dir / old).unlink(missing_ok=True)
        except OSError:
            continue


def _retain_worker_crash(log: Path, stall_dir, pid: int) -> Optional[Path]:
    """Move a dead worker's stderr log to `<stall_dir>/worker-crashes/<pid>-<utc>.log` and trim the
    directory to `WORKER_CRASH_KEEP`. None when the move failed (the log is then deleted). Never raises."""
    try:
        crash_dir = Path(stall_dir) / _WORKER_CRASHES_DIRNAME
        crash_dir.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        target = crash_dir / f"{pid}-{stamp}.log"
        try:
            os.replace(log, target)
        except OSError:
            shutil.copyfile(log, target)
            log.unlink(missing_ok=True)
        _trim_worker_crashes(crash_dir)
        return target
    except Exception:  # noqa: BLE001
        try:
            log.unlink(missing_ok=True)
        except Exception:  # noqa: BLE001
            pass
        return None


def _log_has_fatal(path: Path) -> bool:
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - _WORKER_CRASH_SCAN_BYTES))
            return _FATAL_MARK in fh.read()
    except Exception:  # noqa: BLE001
        return False


def _consume_worker_stderr(
    stderr_dir, pid: int, stall_dir=None, exitcode: Optional[int] = None
) -> tuple:
    """`(tail, crash_record)` for a dead worker: the last `_WORKER_STDERR_TAIL_BYTES` of its stderr
    log, and the path the log was moved to under `<stall_dir>/worker-crashes` when the worker exited
    non-zero or the log holds a fatal-handler dump. A clean or empty log is deleted; no `stall_dir`
    also deletes. `("", None)` when there is no log. Never raises."""
    if not stderr_dir:
        return "", None
    path = _worker_stderr_log(stderr_dir, pid)
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - _WORKER_STDERR_TAIL_BYTES))
            tail = fh.read().decode("utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        return "", None
    record = None
    try:
        crashed = (exitcode not in (None, 0)) or _log_has_fatal(path)
        if stall_dir and crashed and path.stat().st_size > 0:
            record = _retain_worker_crash(path, stall_dir, pid)
        path.unlink(missing_ok=True)
    except Exception:  # noqa: BLE001
        pass
    return tail, record


def _prune_worker_stderr_logs(stderr_dir, stall_dir=None) -> None:
    """Clear stale per-worker logs at pool build; a log holding a fatal-handler dump is moved to
    `<stall_dir>/worker-crashes` first, so a death only the rebuild sees is still retained.
    `stall_dir` defaults to the `stall-dumps` sibling of `stderr_dir`."""
    try:
        if stall_dir is None:
            stall_dir = Path(stderr_dir).parent / _STALL_DUMPS_DIRNAME
        for stale in Path(stderr_dir).glob("*.log"):
            if stall_dir and _log_has_fatal(stale):
                pid = int(stale.stem) if stale.stem.isdigit() else 0
                _retain_worker_crash(stale, stall_dir, pid)
            stale.unlink(missing_ok=True)
    except Exception:  # noqa: BLE001
        pass


_WORKER_STACKS_DIRNAME = "worker-stacks"

#: Longest the server waits, in total, for the live workers to append their stacks to a stall record.
WORKER_STACK_WAIT_SECS = 0.25

#: Module-level so the file outlives `_arm_worker_stack_dump`'s frame.
_WORKER_STACK_FILE = None

#: Live pools the server dispatches into; weak, so a retired pool drops out by itself.
_STACK_POOLS: "weakref.WeakSet" = weakref.WeakSet()


def _worker_stack_path(stall_dir, pid: int) -> Path:
    return Path(stall_dir) / _WORKER_STACKS_DIRNAME / f"{pid}.txt"


def _worker_stack_event_name(pid: int) -> str:
    return f"Local\\agent-klabauter-warm-worker-stacks-{pid}"


def _worker_stack_fifo_path(stall_dir, pid: int) -> Path:
    return Path(stall_dir) / _WORKER_STACKS_DIRNAME / f"{pid}.fifo"


def _append_rendered_stacks(fh, header: str = "") -> None:
    """Append `header` and every thread's rendered stack to `fh`; a failed dump never stops the worker."""
    try:
        fh.write(f"{header}{_render_all_thread_stacks()}")
        fh.flush()
    except Exception:  # noqa: BLE001
        pass


def _worker_stack_fifo_loop(fd: int, fh) -> None:
    """POSIX: append this worker's stacks to `fh` once per read of the request FIFO `fd`.

    Trap: a Python thread needs the GIL to render, so a worker wedged inside a C call that never
    releases it answers nothing; the server's record then names that worker as unanswering.
    """
    while True:
        try:
            data = os.read(fd, 4096)
        except InterruptedError:
            continue
        except OSError:
            return
        if not data:
            return
        _append_rendered_stacks(fh)


def _worker_stack_event_loop(fh, handle) -> None:
    """Windows: append this worker's stacks to `fh` each time the server signals `handle`.

    Trap: a Python thread needs the GIL to render, so a worker wedged inside a C call that never
    releases it answers nothing; the server's record then names that worker as unanswering.
    """
    import ctypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    kernel32.WaitForSingleObject.restype = ctypes.c_uint32
    while kernel32.WaitForSingleObject(handle, 0xFFFFFFFF) == 0:
        _append_rendered_stacks(fh)


def _arm_worker_stack_dump(stall_dir) -> None:
    """Let the server pull this worker's every-thread stack on demand.

    A daemon thread renders the stacks in Python, so it needs the GIL: a worker wedged in a C call
    that never releases it answers nothing and is named as unanswering. No signal is ever sent to a
    worker: `faulthandler.register` walks running threads' frames from a signal handler without the
    GIL and crashed workers with SIGSEGV in `_Py_DumpTracebackThreads`. POSIX: the thread blocks
    reading `<stall_dir>/worker-stacks/<pid>.fifo`, which the server writes one byte to. Windows:
    the thread waits on a named event (`_worker_stack_event_name`) the server sets. Stacks append
    to `<stall_dir>/worker-stacks/<pid>.txt`, created only once the transport is open. Best-effort
    and never raises.
    """
    global _WORKER_STACK_FILE
    if not stall_dir:
        return
    fh = None
    fd = None
    try:
        path = _worker_stack_path(stall_dir, os.getpid())
        path.parent.mkdir(parents=True, exist_ok=True)
        if sys.platform != "win32":
            fifo = _worker_stack_fifo_path(stall_dir, os.getpid())
            fifo.unlink(missing_ok=True)
            os.mkfifo(fifo, 0o600)
            fd = os.open(fifo, os.O_RDWR)
        fh = open(path, "a", buffering=1, encoding="utf-8", newline="\n")
        if sys.platform == "win32":
            import ctypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CreateEventW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_wchar_p]
            kernel32.CreateEventW.restype = ctypes.c_void_p
            handle = kernel32.CreateEventW(None, False, False, _worker_stack_event_name(os.getpid()))
            if not handle:
                raise OSError("CreateEventW failed")
            threading.Thread(
                target=_worker_stack_event_loop, args=(fh, handle), name="warm-pool-stack-dump", daemon=True
            ).start()
        else:
            threading.Thread(
                target=_worker_stack_fifo_loop, args=(fd, fh), name="warm-pool-stack-dump", daemon=True
            ).start()
    except Exception:  # noqa: BLE001 -- diagnostics must never stop a worker booting
        if fh is not None:
            fh.close()
        if fd is not None:
            os.close(fd)
        return
    _WORKER_STACK_FILE = fh


def _signal_worker_stack(pid: int, stall_dir) -> bool:
    """Ask worker `pid` (a child of a live pool) to append its stacks. False when it cannot be reached."""
    try:
        if sys.platform == "win32":
            import ctypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenEventW.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_wchar_p]
            kernel32.OpenEventW.restype = ctypes.c_void_p
            kernel32.SetEvent.argtypes = [ctypes.c_void_p]
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            handle = kernel32.OpenEventW(0x0002, False, _worker_stack_event_name(pid))  # EVENT_MODIFY_STATE
            if not handle:
                return False
            try:
                return bool(kernel32.SetEvent(handle))
            finally:
                kernel32.CloseHandle(handle)
        try:
            fd = os.open(_worker_stack_fifo_path(stall_dir, pid), os.O_WRONLY | os.O_NONBLOCK)
        except OSError:
            return False
        try:
            os.write(fd, b"\0")
        except BlockingIOError:
            return True  # FIFO full: a request is already pending
        finally:
            os.close(fd)
        return True
    except Exception:  # noqa: BLE001
        return False


def _register_stack_pool(pool) -> None:
    """Make `pool`'s workers reachable by `_collect_worker_stacks`."""
    try:
        _STACK_POOLS.add(pool)
    except Exception:  # noqa: BLE001
        pass


def _collect_worker_stacks(stall_dir, wait: float = WORKER_STACK_WAIT_SECS, pids=None) -> str:
    """Every live pool worker's stack, pulled now, as one `--- pool workers ---` block.

    Only workers that are children of a registered live pool are signalled (a recycled pid is never
    a target); one that appends nothing within `wait` in total is named as unanswering. `pids`, when
    given, narrows the pull to those workers (a pid no live pool holds is named as not live).
    Consumes each stack file it reads and removes files of workers no live pool holds. Never raises.
    """
    try:
        live: dict = {}
        for pool in list(_STACK_POOLS):
            for pid, proc in list((getattr(pool, "_processes", None) or {}).items()):
                try:
                    if proc.is_alive():
                        live[int(pid)] = proc
                except Exception:  # noqa: BLE001
                    continue
        lines = ["--- pool workers ---\n"]
        pending: dict = {}
        live_all = set(live)
        wanted = sorted(live) if pids is None else sorted({int(p) for p in pids})
        for pid in wanted:
            if pid not in live:
                lines.append(f"worker-pid: {pid}\nnot a live pool worker\n\n")
                continue
            path = _worker_stack_path(stall_dir, pid)
            try:
                size = path.stat().st_size
            except OSError:
                lines.append(f"worker-pid: {pid}\nno stack file: worker never armed its dump\n\n")
                continue
            if _signal_worker_stack(pid, stall_dir):
                pending[pid] = size
            else:
                lines.append(f"worker-pid: {pid}\nstack request could not be delivered\n\n")
        deadline = time.monotonic() + wait
        grown: set = set()
        while len(grown) < len(pending) and time.monotonic() < deadline:
            for pid, size in pending.items():
                try:
                    if pid not in grown and _worker_stack_path(stall_dir, pid).stat().st_size > size:
                        grown.add(pid)
                except OSError:
                    pass
            if len(grown) < len(pending):
                time.sleep(0.01)
        if grown:
            time.sleep(0.03)  # the faulthandler handler writes in several chunks
        for pid, size in pending.items():
            path = _worker_stack_path(stall_dir, pid)
            if pid not in grown:
                lines.append(f"worker-pid: {pid}\nno answer within {wait:.2f}s (wedged holding the GIL or in a C call)\n\n")
                continue
            try:
                with open(path, "rb") as fh:
                    fh.seek(size)
                    text = fh.read().decode("utf-8", errors="replace")
                lines.append(f"worker-pid: {pid}\n{text}\n")
                with open(path, "r+b") as fh:
                    fh.truncate(0)
            except OSError:
                lines.append(f"worker-pid: {pid}\nstack file unreadable\n\n")
        try:
            for stale in (Path(stall_dir) / _WORKER_STACKS_DIRNAME).glob("*.*"):
                if stale.suffix in (".txt", ".fifo") and stale.stem.isdigit() and int(stale.stem) not in live_all:
                    stale.unlink(missing_ok=True)
        except OSError:
            pass
        if len(lines) == 1:
            lines.append("no live pool workers\n")
        return "".join(lines)
    except Exception as exc:  # noqa: BLE001 -- diagnostics never stop an op
        return f"--- pool workers ---\nunavailable: {exc!r}\n"


def _describe_exit(exitcode: int) -> str:
    if exitcode < 0:
        try:
            return f"signal {signal.Signals(-exitcode).name}"
        except ValueError:
            return f"signal {-exitcode}"
    return f"exit code {exitcode}"


def _dead_worker_diagnosis(broken_pool, stderr_dir, stall_dir=None) -> dict:
    """What a `BrokenProcessPool` can still say about the worker that died.

    The pool does not record which worker held which task, so the culprit is
    the first process with a nonzero exit that is not the pool's own SIGTERM
    teardown of survivors; absent one, the first process that exited at all.
    Never raises.
    """
    diagnosis: dict = {"case": "worker_died"}
    try:
        procs = list((getattr(broken_pool, "_processes", None) or {}).items())
        deadline = time.monotonic() + _WORKER_EXIT_SETTLE_SECS
        for _pid, proc in procs:
            if proc.exitcode is None:
                proc.join(max(0.0, deadline - time.monotonic()))
        exited = [(pid, p.exitcode) for pid, p in procs if p.exitcode is not None]
        sigterm = -int(signal.SIGTERM)
        culprit = next(
            ((pid, code) for pid, code in exited if code not in (0, sigterm)),
            exited[0] if exited else None,
        )
        diagnosis["workers_exited"] = len(exited)
        if culprit is not None:
            pid, code = culprit
            tail, record = _consume_worker_stderr(stderr_dir, pid, stall_dir, code)
            diagnosis.update(
                worker_pid=pid,
                exitcode=code,
                exit=_describe_exit(code),
                stderr_tail=tail,
            )
            if record is not None:
                diagnosis["crash_record"] = str(record)
    except Exception as exc:  # noqa: BLE001 -- a failing post-mortem must not mask the envelope
        diagnosis["postmortem_error"] = repr(exc)
    return diagnosis


def _postmortem_lost_pool(ctx: Any, broken: Any) -> dict:
    """Diagnose the dead worker of `broken`, mark its acks and shut the pool down. Joins workers for
    up to `_WORKER_EXIT_SETTLE_SECS`."""
    diagnosis = _dead_worker_diagnosis(
        broken, getattr(ctx, "_worker_stderr_dir", None), getattr(ctx, "_stall_dir", None)
    )
    dead_pid = diagnosis.get("worker_pid")
    if isinstance(dead_pid, int):
        _ack_store.mark_worker_dead(dead_pid)
    if broken is not None:
        try:
            broken.shutdown(wait=False)
        except Exception:
            pass
    return diagnosis


def _start_postmortem(ctx: Any, broken: Any) -> "queue.Queue":
    """`_postmortem_lost_pool` off the request path: its joins must not spend the caller's budget. The diagnosis
    goes into the returned queue."""
    found: queue.Queue = queue.Queue()
    threading.Thread(
        target=lambda: found.put(_postmortem_lost_pool(ctx, broken)), name="warm-pool-postmortem", daemon=True
    ).start()
    return found


#: Longest a question about work that cannot be got back waits to learn why its worker died.
_LOST_CAUSE_SECS = 1.0

#: What that wait leaves of the question's budget to write the answer. Measured at 100% CPU: 23 ms at most for a
#: usual command, 201 ms for the longest one `_unjudged_work_loss` reads.
_ANSWER_WRITE_SECS = 0.25


def _lost_cause_wait_secs(msg: Mapping, deadline: float) -> float:
    """How long to wait for the cause of a lost worker. `deadline` is the question's own, on the monotonic clock."""
    from coordinator_core.hooks import _unjudged_work_loss as loss

    if not loss.destroys_work(_shell_question(msg)):
        return 0.25
    return max(0.0, min(_LOST_CAUSE_SECS, deadline - _ANSWER_WRITE_SECS - time.monotonic()))


def _why_worker_was_lost(postmortem: "queue.Queue", secs: float) -> str:
    """The `_NO_VERDICT_KEY` value for a question whose worker died while judging it: lost, but broken where the
    worker died importing or its diagnosis is not in after `secs`, since asking again may then meet the same break."""
    from coordinator_core.hooks import _unjudged_work_loss as loss

    try:
        diagnosis = postmortem.get(timeout=secs)
    except queue.Empty:
        return f"{loss.BROKEN}: worker died, cause not known in time"
    tail = str(diagnosis.get("stderr_tail") or "").strip()
    importing = "<frozen importlib._bootstrap" in tail or re.match(
        r"(ImportError|ModuleNotFoundError)\b", tail.rsplit("\n", 1)[-1]
    )
    if importing or "exitcode" not in diagnosis:
        return f"{loss.BROKEN}: worker died {'importing' if importing else 'without a trace'}: {tail[-300:]}"
    return loss.LOST


def _pool_broken_indeterminate_envelope(msg: dict, diagnosis: Optional[dict] = None) -> dict:
    """A JSON-RPC error envelope for a MUTATING op whose pool worker died
    with the request's outcome unknown -- the server-side sibling of
    `warm.client._indeterminate_envelope`, same `WARM_DISPATCH_INDETERMINATE`
    code so the client's existing pass-through (any well-formed envelope
    that is not ENGINE_SKEW is returned to the caller verbatim) surfaces
    this exactly as it would surface a client-detected indeterminate case.

    Returned, never raised: `_pool_dispatch`'s caller (`_serve_line`) treats
    a raised exception as a generic INTERNAL_ERROR, which would erase the
    distinction this envelope exists to carry (the op may have SUCCEEDED,
    not merely failed).

    `diagnosis` (`_dead_worker_diagnosis`) lands in `error.data.diagnosis` and
    is summarised in the message, because the caller's ladder prints the
    message and may not print `data`.
    """
    message = _POOL_BROKEN_INDETERMINATE_MESSAGE
    error: dict = {"code": WARM_DISPATCH_INDETERMINATE}
    if diagnosis:
        op = _effective_method(msg)
        diagnosis = {**diagnosis, "op": op}
        summary = f" [worker_died: op={op!r}"
        if "exit" in diagnosis:
            summary += f", worker pid {diagnosis['worker_pid']} died with {diagnosis['exit']}"
        tail = diagnosis.get("stderr_tail")
        summary += f", stderr tail: {tail!r}]" if tail else ", no stderr captured]"
        message += summary
        error["data"] = {"diagnosis": diagnosis}
    error["message"] = message
    return {"jsonrpc": "2.0", "id": msg.get("id"), "error": error}


def _declare_execution_route() -> None:
    """Stamp this process's op-latency rows as the `warm_server` route (AC6c).

    `telemetry.op_latency.execution_route` reads
    `COORDINATOR_EXECUTION_ROUTE` and defaults to `in_process` for every
    caller that has not declared itself. Nothing declared itself until this
    call existed, so every row in the corpus -- including rows written by
    this server, which is by definition NOT the in-process route -- read
    `in_process`, and `op_latency.double_routed_corr_ids` could not fire:
    a detector for one `corr_id` under two routes is inert while the corpus
    holds exactly one route value.

    AN ENV VAR, NOT AN IMPORT, AND THE DIRECTION MATTERS. `op_latency` sits
    on the dispatch hot path and must never import `warm.server` (or
    anything that pulls the engine in) to answer "which route am I" -- so
    the serving process declares itself outward instead. Do not invert this
    by having telemetry ask the server.

    POOL WORKERS INHERIT IT, WHICH IS WHY `_worker_process_init` DOES NOT
    SET IT. Since C6, the process that executes an op -- and therefore the
    process that writes its record -- is a `ProcessPoolExecutor` worker
    (`_pool_dispatch_worker`), not this one. `os.environ` assignment goes
    through `putenv`, so the mutation lands in this process's real
    environment block, and multiprocessing's Windows spawn passes that block
    to each worker at `CreateProcess` time; verified live 2026-08-19, worker
    processes read `warm_server`. The pool is built lazily on first dispatch
    (`_ensure_dispatch_pool`), long after this boot-time call, so the
    ordering that inheritance depends on holds by construction. The
    `BrokenProcessPool` fallback in `_pool_dispatch` executes the op in THIS
    process, which carries the same declaration -- the route follows the
    executor either way.
    """
    os.environ[op_latency.ROUTE_ENV] = op_latency.WARM_SERVER
    from coordinator_core.warm import residency

    residency.mark_serving()


#: Test-isolation overrides an op honours only in a CALLING process
#: (`op_latency.execution_route() == IN_PROCESS`), never in a long-lived
#: server that inherited them from whoever spawned it. Defense in depth
#: alongside each op's own route check (`queue_append._output_root_override`,
#: `queue_promote._outbox_root_override`) -- dropped here so a future op that
#: forgets its own route check still cannot read a stale one. Enumerated by
#: grepping `PYTEST_CURRENT_TEST` across `coordinator_core/ops`.
_TEST_HARNESS_ENV_KEYS = (
    "PYTEST_CURRENT_TEST",
    "QUEUE_APPEND_OUTPUT_ROOT",
    "LESSON_PROMOTE_OUTBOX_ROOT",
)


def _pin_cwd(repo_root: Path) -> None:
    """Move this process's cwd to the engine root, the one directory that lives
    as long as the server does.

    A detached spawn inherits its spawner's cwd, often a session or test temp
    dir. Once that dir is deleted, every ``os.getcwd()`` (and every relative
    path resolve) in a request raises ``FileNotFoundError``, the worker drops
    the connection unanswered, and every door call on the box reads -32004
    until the server is replaced. Pool workers fork after this and inherit it.
    """
    try:
        os.chdir(repo_root)
    except OSError as exc:
        print(f"[warm-server] could not pin cwd to {repo_root}: {exc!r}", file=sys.stderr)


def _scrub_test_harness_env() -> None:
    """Drop test-harness-only env vars from this process's own `os.environ`.

    Boot-time only (called once from `main()`, before the accept loop) --
    not on the dispatch hot path, so it costs nothing against the warm
    budget. 2026-09-18 incident: a server spawned from inside a pytest run
    carried `PYTEST_CURRENT_TEST` and `QUEUE_APPEND_OUTPUT_ROOT` for its
    entire life, resolving the latter for every unrelated request it served
    afterward.
    """
    for key in _TEST_HARNESS_ENV_KEYS:
        os.environ.pop(key, None)
    _scrub_caller_prefixed_env()


def _scrub_caller_prefixed_env() -> None:
    """Drop every per-session guard override this server inherited from the
    session that spawned it (`env_forwarding.CALLER_PREFIXES`).

    Those values are the spawner's, not any caller's. An isolated dispatch
    re-binds each caller's own from its `_env`; the unisolated
    `BrokenProcessPool` fallback does not borrow at all, and without this it
    would hand one session's override to every caller on the box.
    """
    from coordinator_core.warm.env_forwarding import is_caller_prefixed

    for key in [k for k in os.environ if is_caller_prefixed(k)]:
        os.environ.pop(key, None)


#: Filename in the per-clone svc dir that a stack dump is written to. A SEPARATE
#: file from `telemetry.jsonl`, which is one row per server LIFE -- a dump is
#: free-form multi-thread text, appended at an operator's request, and mixing the
#: two would make neither parseable.
STACK_DUMP_FILENAME = "stack-dump.txt"

#: Module-level so the file object outlives `_register_stack_dump_signal`'s frame.
_STACK_DUMP_FILE = None


def _stack_dump_path(engine_root=None):
    return breadcrumb.svc_dir(engine_root) / STACK_DUMP_FILENAME


def _register_stack_dump_signal(engine_root=None) -> "str | None":
    """Make a slow server answerable: `kill -USR1 <pid>` dumps every thread's
    stack to `<svc dir>/stack-dump.txt`.

    THE GAP THIS CLOSES. On 2026-09-21 a resident door answered a no-op `ping`
    in up to 28.8s while its own process and all 30 pool members sat at 0.0%
    CPU, state `S`, holding no lock. Every fact in that sentence is EXTERNAL --
    `ps` can say a thread is asleep and cannot say on what -- because this
    server registers no handler that reports its own threads. The diagnosis
    stalled there (`docs/research/warm-door-in-process-reentry/
    c1-isolation-boundary.md` § The premise did not reproduce).

    Writes to a FILE, not `sys.stderr`. A resident server is started detached
    with `stderr=DEVNULL` (`ops.ceremony.detached_spawn`), so a dump to stderr
    is a dump into nothing -- the same mistake the `_suppress_pool_worker_consoles`
    docstring records for worker output.

    The handler is a Python one that starts a short daemon thread to render
    the stacks, never `faulthandler.register`, whose C handler walks running
    threads' frames without the GIL and can crash the process it inspects. A
    main thread wedged in C never runs the handler and answers nothing; the
    `dump-request` file is the route then.

    RETURNS the remediation line, or `None` where the signal does not exist.
    SIGUSR1 is POSIX-only: on Windows this registers nothing and says so,
    rather than shipping a handler that silently is not there and letting an
    operator believe the box has an instrument it does not.

    Never raises. An unwritable svc dir, a call off the main thread or a
    platform without the signal degrade to `None` -- a server that cannot
    describe itself must still serve.
    """
    global _STACK_DUMP_FILE

    sig = getattr(signal, "SIGUSR1", None)
    if sig is None:
        return None
    try:
        path = _stack_dump_path(engine_root)
        path.parent.mkdir(parents=True, exist_ok=True)
        dump_file = open(path, "a", buffering=1, encoding="utf-8", newline="\n")
        _STACK_DUMP_FILE = dump_file

        render_gate = threading.Lock()

        def _render_once() -> None:
            try:
                _append_rendered_stacks(dump_file)
            finally:
                render_gate.release()

        def _on_signal(_signum, _frame) -> None:
            if not render_gate.acquire(blocking=False):
                return
            try:
                threading.Thread(target=_render_once, name="warm-stack-dump", daemon=True).start()
            except Exception:  # noqa: BLE001
                render_gate.release()

        signal.signal(sig, _on_signal)
    except Exception:  # noqa: BLE001 -- see docstring; a server that cannot describe itself still serves
        if _STACK_DUMP_FILE is not None:
            _STACK_DUMP_FILE.close()
        _STACK_DUMP_FILE = None
        return None
    return "kill -USR1 {0}   # every thread's stack -> {1}".format(os.getpid(), path)


#: Operator dump-request file in the svc dir; the `warm-engine-stop.py` twin
#: constant is pinned equal by `test_warm_engine_stop_confirm.py`.
DUMP_REQUEST_FILENAME = "dump-request"
#: Loopback port of the poll thread's wake socket, written beside the request file; the
#: `warm-engine-stop.py` twin constant is pinned equal by `test_warm_engine_stop_confirm.py`.
DUMP_REQUEST_PORT_FILENAME = "dump-request.port"
#: Idle wait of the poll thread: serves a request file written with no wake datagram.
DUMP_REQUEST_POLL_SECS = 5.0


class _DumpPollStop(threading.Event):
    """Stop event of the dump poll thread: `set()` also sends the thread a wake datagram."""

    _wake_port = 0

    def set(self) -> None:
        super().set()
        port = self._wake_port
        if port:
            _send_dump_wake(port)


def _send_dump_wake(port: int) -> None:
    """One empty datagram to the poll thread's loopback port; its content is never read. Never raises."""
    import socket

    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.sendto(b"", ("127.0.0.1", port))
    except OSError:
        pass


def _bind_dump_wake_socket(svc: Path) -> "Any":
    """UDP socket on 127.0.0.1 port 0 with its port written to `<svc>/dump-request.port`; None when it
    cannot be bound or published (the poll then relies on its timeout alone)."""
    import socket

    sock = None
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.bind(("127.0.0.1", 0))
        (svc / DUMP_REQUEST_PORT_FILENAME).write_text(str(sock.getsockname()[1]), encoding="utf-8", newline="\n")
        return sock
    except OSError:
        if sock is not None:
            sock.close()
        return None


def _poll_dump_requests(svc: Path, stall_dir: Path, stop: "threading.Event") -> None:
    """Answer each `<svc>/dump-request` with an all-threads record in `stall_dir`, then
    delete the request (the deletion is the ack). Blocks on a loopback datagram socket for up
    to `DUMP_REQUEST_POLL_SECS`; a datagram or a timeout only makes it look at the request file.
    Depends on neither the accept loop nor the pool; works on Windows, which has no SIGUSR1.
    The record is not hang evidence: no restart decision follows it. Never raises."""
    import socket

    request = svc / DUMP_REQUEST_FILENAME
    sock = _bind_dump_wake_socket(svc)
    if sock is not None:
        sock.settimeout(DUMP_REQUEST_POLL_SECS)
        if isinstance(stop, _DumpPollStop):
            stop._wake_port = sock.getsockname()[1]
    try:
        while not stop.is_set():
            if sock is None:
                if stop.wait(DUMP_REQUEST_POLL_SECS):
                    break
            else:
                try:
                    sock.recvfrom(64)
                except socket.timeout:
                    pass
                except OSError:
                    if stop.wait(0.5):
                        break
                if stop.is_set():
                    break
            try:
                if not request.exists():
                    continue
                _write_stall_record(stall_dir, None, key=hang_restart.OPERATOR_STOP_KEY, full=True)
                request.unlink(missing_ok=True)
            except Exception:  # noqa: BLE001 -- diagnostics never stop the server
                pass
    finally:
        if sock is not None:
            sock.close()
            try:
                (svc / DUMP_REQUEST_PORT_FILENAME).unlink(missing_ok=True)
            except OSError:
                pass


def _start_dump_request_poll(engine_root=None) -> "threading.Event":
    """Start the daemon `dump-request-poll` thread; returns its stop event."""
    stop = _DumpPollStop()
    svc = breadcrumb.svc_dir(engine_root)
    try:
        (svc / DUMP_REQUEST_FILENAME).unlink(missing_ok=True)
        threading.Thread(
            target=_poll_dump_requests,
            args=(svc, svc / _STALL_DUMPS_DIRNAME, stop),
            name="dump-request-poll",
            daemon=True,
        ).start()
    except Exception:  # noqa: BLE001
        pass
    return stop


def _suppress_pool_worker_consoles() -> None:
    """Point multiprocessing's Windows spawn at the console-subsystem
    interpreter so pool workers open no window and raise no busy cursor.

    multiprocessing builds its own `CreateProcess` call, so
    `win_portability.no_console_creationflags` cannot be splatted into it. The
    seam is `install_console_less_spawn_default` (which wraps
    `_winapi.CreateProcess`, the call `multiprocessing.popen_spawn_win32`
    makes): it adds `CREATE_NO_WINDOW` while this process has no console and
    ORs `STARTF_FORCEOFFFEEDBACK` in on every launch. A console exe
    (`python.exe`) under that seam shows no window and no AppStarting cursor;
    `pythonw.exe` (a GUI-subsystem exe) is what this function used to select
    and is never chosen now.

    Invariants:
        - `install_console_less_spawn_default()` MUST run before any pool is
          built; the server entry calls it right after this function.
        - Workers have real (console-inherited or hidden-console) stdio, so
          `_bind_null_std_streams` only fills a `None` stream when a launcher
          supplies none.

    Negative-spec:
        - Does NOT run off Windows, where there is no console to suppress.
        - Does NOT fall back to some other interpreter: `console_python`
          returns `sys.executable` unchanged when no `python.exe` sibling
          exists.
    """
    if os.name != "nt":
        return
    from coordinator_core.win_portability import console_python

    multiprocessing.set_executable(console_python(sys.executable))


_DARWIN_WORKER_EXE_DIRNAME = "worker-exe"


def _darwin_non_bundle_executable(base_executable: str, dest_dir: Path) -> Optional[str]:
    """Path of a copy of the framework's `Python.app` Mach-O placed outside any
    `.app` bundle, or None when the layout is not a macOS framework build.

    macOS raises its "quit unexpectedly" dialog for a crashed process whose
    executable lives in an application bundle. A framework `bin/pythonX.Y` is a
    stub that execs `Resources/Python.app/Contents/MacOS/Python`, so every
    interpreter reachable from `sys.executable` ends in the bundle; the Mach-O
    links the framework dylib by absolute path. The copy is refreshed when the
    source's size or mtime differs and replaced atomically.

    Negative-spec:
        - Never substitutes a different interpreter: the bytes are the
          source interpreter's own.
        - Returns None on any OS error; the caller keeps its executable.
    """
    try:
        real = Path(os.path.realpath(base_executable))
        version_dir = real.parent.parent
        if real.parent.name != "bin":
            return None
        source = version_dir / "Resources" / "Python.app" / "Contents" / "MacOS" / "Python"
        # trap: macOS rejects a copied executable whose signature seals the bundle's Info.plist.
        if (source.parent.parent / "Info.plist").is_file():
            return None
        if not source.is_file():
            return None
        target = Path(dest_dir) / "python-worker"
        src_stat = source.stat()
        try:
            dst_stat = target.stat()
            fresh = (dst_stat.st_size, dst_stat.st_mtime_ns) == (src_stat.st_size, src_stat.st_mtime_ns)
        except FileNotFoundError:
            fresh = False
        if not fresh:
            Path(dest_dir).mkdir(parents=True, exist_ok=True)
            staged = target.with_name(f"{target.name}.{os.getpid()}.tmp")
            try:
                shutil.copy2(source, staged)
                os.replace(staged, target)
            finally:
                try:
                    staged.unlink()
                except FileNotFoundError:
                    pass
        return str(target)
    except OSError:
        return None


def _select_darwin_worker_executable(svc_dir) -> None:
    """Point multiprocessing at a non-bundle interpreter on darwin so a crashing
    pool worker raises no macOS crash dialog.

    Negative-spec:
        - Does nothing off darwin or inside a venv (`sys.prefix` differs from
          `sys.base_prefix`), and leaves the executable alone when
          `_darwin_non_bundle_executable` finds no framework bundle.
        - Never writes a user-global CrashReporter default.
    """
    if sys.platform != "darwin" or sys.prefix != sys.base_prefix:
        return
    exe = _darwin_non_bundle_executable(
        getattr(sys, "_base_executable", sys.executable), Path(svc_dir) / _DARWIN_WORKER_EXE_DIRNAME
    )
    if exe:
        multiprocessing.set_executable(exe)


def _seed_worker_environment() -> None:
    """Export what every pool worker would otherwise rediscover into
    `os.environ`, before the pool spawns: the `repos.agent_klabauter`
    machine-local lookup (one bounded spawn here replaces one per fresh
    worker) and git's non-interactive credential mapping, which hook-dispatched
    work inherits so a credential prompt never opens a window. An already-set
    git variable is left alone."""
    from coordinator_core._agent_klabauter_root import seed_machine_local
    from coordinator_core.git.run import _NON_INTERACTIVE_CREDENTIALS

    seed_machine_local("repos.agent_klabauter")
    for name, value in _NON_INTERACTIVE_CREDENTIALS.items():
        os.environ.setdefault(name, value)
    _seed_posix_home_and_tmpdir()


def _dir_is_writable(path: object) -> bool:
    return isinstance(path, str) and bool(path) and os.path.isdir(path) and os.access(path, os.W_OK | os.X_OK)


def _seed_posix_home_and_tmpdir() -> None:
    # invariant: never raises; a usable value is kept; no-op off POSIX, where the temp roots are TEMP/TMP.
    if os.name != "posix":
        return
    try:
        if not _dir_is_writable(os.environ.get("HOME")):
            import pwd

            home = pwd.getpwuid(os.getuid()).pw_dir
            if _dir_is_writable(home):
                os.environ["HOME"] = home
        if not _dir_is_writable(os.environ.get("TMPDIR")):
            for candidate in ("/tmp", "/var/tmp", "/usr/tmp"):
                if _dir_is_writable(candidate):
                    os.environ["TMPDIR"] = candidate
                    break
            else:
                os.environ.pop("TMPDIR", None)
    except Exception as exc:  # noqa: BLE001 -- seeding is best effort; the server boots without it
        print(f"[warm-server] could not seed HOME/TMPDIR: {exc!r}", file=sys.stderr)


def _wait_for_parent_exit(parent_pid: int) -> None:
    """Block until the process `parent_pid` is gone. Returns, never raises.

    Windows has no POSIX parent-death signal and no process-group teardown,
    so this waits on a handle to the parent instead: `OpenProcess(SYNCHRONIZE)`
    plus an infinite `WaitForSingleObject`, which costs one blocked thread and
    zero polling. A handle that cannot be opened means the parent is already
    gone (or unreachable, which we treat the same way) and returns at once.
    Off Windows, `os.getppid()` re-parenting is the equivalent signal and is
    polled, since there is no handle to wait on.
    """
    if os.name == "nt":
        import ctypes

        SYNCHRONIZE = 0x00100000
        INFINITE = 0xFFFFFFFF
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [
            ctypes.c_uint32,
            ctypes.c_int,
            ctypes.c_uint32,
        ]
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        kernel32.WaitForSingleObject.restype = ctypes.c_uint32
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_int
        handle = kernel32.OpenProcess(SYNCHRONIZE, False, parent_pid)
        if not handle:
            return
        try:
            kernel32.WaitForSingleObject(handle, INFINITE)
        finally:
            kernel32.CloseHandle(handle)
        return
    while os.getppid() == parent_pid and not _server_ended_beside(parent_pid):
        time.sleep(1.0)


def _server_ended_beside(parent_pid: int) -> bool:
    """True when `parent_pid` is a forkserver, not the server, and the server has ended: a forkserver can
    outlive it, and the worker with it."""
    server_process = multiprocessing.parent_process()
    return server_process is not None and server_process.pid != parent_pid and not server_process.is_alive()


def _process_to_outlive() -> int:
    """The pid a pool worker watches: the server's, or, off Windows, the forkserver's that stands between them."""
    above = os.getppid()
    # trap: a server that ends while its pool is starting is no longer the parent here, and the watch would wait for
    # process 1. The start itself says who the server is.
    server_process = multiprocessing.parent_process()
    if server_process is None or server_process.pid is None:
        return above
    # trap: a forkserver's worker is never the server's child, so a watch on the server's pid ends it at once.
    # `_server_ended_beside` watches the server there.
    if os.name != "nt" and above not in (1, server_process.pid) and server_process.is_alive():
        return above
    return server_process.pid


def _exit_with_parent(parent_pid: int) -> None:
    """Daemon-thread body: outlive nothing. When the server dies, so does this
    worker.

    THE LEAK THIS CLOSES. `_ctx_shutdown` tears the pool down properly, but it
    runs only on the four sanctioned exit triggers that reach `begin_shutdown`
    / `drain_and_exit`. A server that dies any OTHER way -- crash, `taskkill`,
    OOM, a killed console -- never sends the pool its sentinel, and a worker
    blocked on its call-queue `get()` waits for a parent that will never speak
    again. Observed live 2026-08-19: two orphaned workers (PIDs 70016, 11844)
    whose parents had no `Win32_Process` row at all, each still holding the
    console window Windows had allocated it, unreachable except by `taskkill`.

    WHY NOT A JOB OBJECT, which is the textbook Windows answer: a job with
    `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE` on the SERVER would take down every
    descendant, and `ops/app_session.py`'s `launch` op deliberately spawns
    processes meant to outlive the op that started them -- it persists their
    handles precisely so a later `teardown` can signal them. Killing a
    developer's running app because the engine idled out is a far worse bug
    than the leak being fixed. This watchdog binds ONLY the dispatch pool's
    own workers to the server's lifetime, which is the actual invariant.

    `os._exit`, not `sys.exit`: this runs on a non-main thread, where
    `SystemExit` would be swallowed, and a worker whose parent is gone has
    nothing left to flush.
    """
    _wait_for_parent_exit(parent_pid)
    os._exit(1)


def _bind_null_std_streams() -> None:
    for name in ("stdout", "stderr"):
        if getattr(sys, name, None) is None:
            setattr(sys, name, open(os.devnull, "w", encoding="utf-8", newline="\n"))


_worker_pristine_environ: Optional[dict] = None
"""This worker process's whole `os.environ`, copied as the last act of
`_worker_process_init`; `None` in any process that never ran it (the accept
process, direct importers), where restore must not fire.

A pooled worker is reused, and an op that mutates `os.environ` (a test run, a
replay, a borrow whose `finally` never ran) would otherwise hand that state to
whichever op lands on the worker next.
"""


def _restore_worker_environ_to_pristine() -> None:
    """Reset `os.environ` to the snapshot taken at worker init, before the next
    request's borrow opens. Compares through `os.environ` itself so Windows
    key case-folding applies to both sides. A no-op when uncaptured.
    """
    pristine = _worker_pristine_environ
    if pristine is None:
        return
    for key in [k for k in os.environ if k not in pristine]:
        os.environ.pop(key, None)
    for key, value in pristine.items():
        if os.environ.get(key) != value:
            os.environ[key] = value


_FORWARD_QUEUE_MAX = 1024
_FORWARD_DRAIN_POLL_SECS = 0.5


def _start_telemetry_drain(q) -> threading.Event:
    """Drain pool workers' forwarded telemetry into the parent's bounded writer; set the returned event to stop it.

    The parent is the only process that opens the sinks, so `append_line_bounded`'s drop-on-stall governs.
    """
    from coordinator_core import atomic_append

    stop = threading.Event()

    def _drain() -> None:
        while not stop.is_set():
            try:
                sink, encoded, retain = q.get(timeout=_FORWARD_DRAIN_POLL_SECS)
            except queue.Empty:
                continue
            except (OSError, EOFError, ValueError):
                return
            except Exception:
                continue
            atomic_append.append_line_bounded(sink, encoded, retain)

    threading.Thread(target=_drain, name="warm-telemetry-drain", daemon=True).start()
    return stop


#: POSIX only: the pre-boost nice, exported so spawned pool workers can undo the inherited boost.
_BASE_NICE_ENV = "COORDINATOR_WARM_BASE_NICE"
_WINDOWS_HIGH_PRIORITY_CLASS = 0x00000080
_POSIX_ENGINE_NICE = -5


def _raise_engine_priority() -> bool:
    """Run the accept process above its pool workers and git children: HIGH_PRIORITY_CLASS
    on Windows (not inherited by children), nice -5 on POSIX where permitted (the base nice is
    recorded so `_worker_process_init` restores it). Never raises; True when raised."""
    try:
        if sys.platform == "win32":
            import ctypes

            kernel32 = ctypes.windll.kernel32
            kernel32.GetCurrentProcess.restype = ctypes.c_void_p
            kernel32.SetPriorityClass.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
            return bool(
                kernel32.SetPriorityClass(kernel32.GetCurrentProcess(), _WINDOWS_HIGH_PRIORITY_CLASS)
            )
        base = os.getpriority(os.PRIO_PROCESS, 0)
        os.setpriority(os.PRIO_PROCESS, 0, min(base, _POSIX_ENGINE_NICE))
        os.environ[_BASE_NICE_ENV] = str(base)
        return True
    except Exception:  # noqa: BLE001 -- priority is best-effort
        return False


_WINDOWS_ABOVE_NORMAL_PRIORITY_CLASS = 0x00008000
_POSIX_WORKER_NICE = -2


def _raise_worker_priority(posix_nice: int = _POSIX_WORKER_NICE) -> bool:
    """Run a pool worker (or the supervisor) above batch work: ABOVE_NORMAL_PRIORITY_CLASS on
    Windows, `min(base, posix_nice)` on POSIX where permitted. Workers default below the accept
    process's -5; the base is the pre-boost nice recorded in `_BASE_NICE_ENV`, else the current
    one. Never raises; True when raised."""
    try:
        if sys.platform == "win32":
            import ctypes

            kernel32 = ctypes.windll.kernel32
            kernel32.GetCurrentProcess.restype = ctypes.c_void_p
            kernel32.SetPriorityClass.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
            return bool(
                kernel32.SetPriorityClass(
                    kernel32.GetCurrentProcess(), _WINDOWS_ABOVE_NORMAL_PRIORITY_CLASS
                )
            )
        recorded = os.environ.get(_BASE_NICE_ENV)
        base = int(recorded) if recorded is not None else os.getpriority(os.PRIO_PROCESS, 0)
        os.setpriority(os.PRIO_PROCESS, 0, min(base, posix_nice))
        os.environ.setdefault(_BASE_NICE_ENV, str(base))
        return True
    except Exception:  # noqa: BLE001 -- priority is best-effort
        return False


def _log_priority_boost(role: str, held: bool) -> None:
    """One stderr line per process start, so a boost that did not hold is visible. Never raises."""
    try:
        print(f"[warm-priority] {role} boost held={held}", file=sys.stderr)
    except Exception:  # noqa: BLE001
        pass


def _prime_posix_worker() -> bool:
    """True on a POSIX prime-tenant box, where a pool worker must not drop to nice 19: the unprivileged
    `_raise_worker_priority` cannot lower nice again (EPERM) and would strand the worker at 19. Never raises."""
    try:
        return sys.platform != "win32" and tenant_priority.is_prime_tenant()
    except Exception:  # noqa: BLE001 -- priority is best-effort
        return False


def _start_emit_prewarm() -> threading.Thread:
    """Run `_prewarm_emit_chain` on a daemon thread and return at once, so the caller is charged
    no import CPU and a first dispatch blocks on the in-flight import at worst."""
    thread = threading.Thread(target=_prewarm_emit_chain, name="warm-worker-emit-prewarm", daemon=True)
    thread.start()
    return thread


def _import_hook_chain() -> None:
    """Import the hook modules and every guard body in this worker, before it is marked resident.

    Bounded by `_WORKER_IMPORT_BUDGET_SECS`: modules past it stay lazy, imported by the first op that needs one.

    TRAP: a failed import is swallowed; the hook that needs the module re-imports and reports it."""
    deadline = time.monotonic() + _WORKER_IMPORT_BUDGET_SECS
    try:
        from coordinator_core.hooks import _eager_import_all as _hooks_eager_import_all

        _hooks_eager_import_all(deadline=deadline)
    except Exception:  # noqa: BLE001 -- as above
        pass
    if time.monotonic() < deadline:
        _prewarm_guard_bodies()


_WORKER_IMPORT_BUDGET_SECS = STALL_DUMP_SECS / 2


def _drop_worker_priority(hook_lane: bool) -> None:
    """Drop a pool worker to background priority, except a POSIX hook-lane worker.

    TRAP: the POSIX nice drop is irreversible for an unprivileged process (`_raise_worker_priority`
    gets EPERM), so a hook-lane worker dropped to nice 19 stays there and its guard verdicts wait on
    whatever else the box runs (wall far above its CPU time)."""
    if _prime_posix_worker():
        return
    if hook_lane and sys.platform != "win32":
        return
    from coordinator_core.warm import polite_io

    polite_io.lower_own_priority()


def _worker_process_init(
    stderr_dir=None, stall_dir=None, forward_queue=None, prewarm_emit=False, hook_lane=False, start_marks=None
) -> None:
    global _worker_pristine_environ, _WORKER_STALL_DIR, _WORKER_START_MARKS
    _bind_null_std_streams()  # invariant: first, so nothing below writes to a missing stream
    _WORKER_START_MARKS = start_marks
    _WORKER_STALL_DIR = Path(stall_dir) if stall_dir else None

    from coordinator_core.warm import pool_hold

    pool_hold.set_ceiling(STALL_DUMP_SECS - _POOL_HOLD_MARGIN_SECS)

    if forward_queue is not None:
        from coordinator_core import atomic_append

        # A worker must never block at exit flushing a queue whose reader is gone.
        forward_queue.cancel_join_thread()
        atomic_append.set_forwarder(lambda sink, encoded, retain: forward_queue.put_nowait((sink, encoded, retain)))

    from coordinator_core.warm import final_path

    final_path.install()
    from coordinator_core.telemetry import op_latency

    op_latency.defer_writes()
    _drop_worker_priority(hook_lane)
    boosted = _raise_worker_priority()  # after the POSIX nice-19 drop, which it supersedes
    # Without this a worker's git/console children can open a visible console or raise a busy cursor.
    from coordinator_core.win_portability import install_console_less_spawn_default

    install_console_less_spawn_default()
    _bind_worker_stderr_log(stderr_dir)
    _arm_worker_stack_dump(stall_dir)
    _log_priority_boost("worker", boosted)
    threading.Thread(
        target=_exit_with_parent,
        args=(_process_to_outlive(),),
        name="warm-pool-parent-watchdog",
        daemon=True,
    ).start()
    _worker_pristine_environ = dict(os.environ)
    from coordinator_core.warm import residency

    _import_hook_chain()
    residency.mark_resident()
    if prewarm_emit:
        _start_emit_prewarm()


#: Seconds an ambient `plugin_root` resolution is reused; the uncached probe re-parses the machine registry per request.
_AMBIENT_PLUGIN_ROOT_TTL_SECS = 30.0
_ambient_plugin_root: "tuple[float, Optional[str]] | None" = None


def _with_cached_plugin_root(payload: Optional[Mapping]) -> Optional[Mapping]:
    """`payload` with an ambient `plugin_root` joined on when the caller sent none, so
    `resolve_caller_context` skips its per-call registry probe. A caller-sent root wins untouched."""
    global _ambient_plugin_root
    if isinstance(payload, Mapping):
        sent = payload.get("plugin_root")
        if isinstance(sent, str) and sent:
            return payload
    cached = _ambient_plugin_root
    now = time.monotonic()
    if cached is None or now - cached[0] > _AMBIENT_PLUGIN_ROOT_TTL_SECS:
        from coordinator_core.subagent_sandbox.provision_report import resolve_plugin_root

        cached = _ambient_plugin_root = (now, resolve_plugin_root())
    if cached[1] is None:
        return payload
    return {**(payload if isinstance(payload, Mapping) else {}), "plugin_root": cached[1]}


def _strip_ambient_pid(
    caller: CallerContext, caller_payload: object
) -> CallerContext:
    """Drop `pid` unless the WIRE actually carried one -- never let this
    server's own pid answer on an unidentified caller's behalf.

    `resolve_caller_context` gives `pid` an `os.getpid()` fallback rung, and
    that rung is correct where it was designed to fire: CLIENT-side, in
    `warm.client` and `warm.hook_http`, where this process genuinely IS the
    caller. Its own docstring says so and names the exclusion in terms --
    the rung exists "for a genuinely fresh dispatch (payload absent
    entirely) rather than for a server reading an incomplete wire payload."
    This IS that server, so the rung must not fire here.

    WHY THIS IS NOT DEFENSIVE PADDING. `session_id` and `agent_id` have no
    ambient rung at all, so the no-identity path resolves them to `None` and
    binds nothing -- the omit-never-substitute contract. `pid` breaks that
    symmetry, and once `entry_seam._environ_identity_borrow` began SETTING
    `CLAUDE_PID` from the carried pid rather than only popping it, the
    asymmetry became load-bearing: a request arriving with no `_caller` at
    all (older client, or a transport that cannot identify its caller) would
    have stamped THIS ENGINE's pid into the dispatch's environment, and
    `harness_registry.self_record()` -- which keys off `CLAUDE_PID` and
    nothing else -- would have classified the dispatch as the engine owner.
    That is the exact misattribution docs/plans/2026-08-30-every-op-runs-in-
    the-callers-environment.md exists to close, re-entering through the one
    field that has a fallback. Popping (the pre-C1b behaviour) resolves
    nothing and is safe; substituting is worse than either.
    """
    if isinstance(caller_payload, Mapping):
        carried = caller_payload.get("pid")
        if isinstance(carried, str) and carried:
            return caller
    return replace(caller, pid=None)


def _bind_trusted_caller_pid(msg: dict, method: object, caller: CallerContext) -> None:
    """For `proc.stop_own_child`, set `params.caller_pid` from the transport's `_caller.pid`
    (overriding any client value); drop it when that pid is absent or non-decimal."""
    if method != "proc.stop_own_child" or not isinstance(msg, dict):
        return
    params = msg.get("params")
    if not isinstance(params, dict):
        params = msg["params"] = {}
    pid = caller.pid
    if isinstance(pid, str) and pid.isdecimal():
        params["caller_pid"] = int(pid)
    else:
        params.pop("caller_pid", None)


def _untrusted_caller_response(request_id) -> dict:
    """JSON-RPC 2.0 error envelope for a request that carried no
    `_engine_token` field at all.

    THE GAP THIS CLOSES. `_engine_token is not None and version_state.
    is_skewed(...)` (`_serve_line`, below) skipped the skew check entirely
    for a tokenless request -- served by whatever generation happened to be
    listening, however stale, with no comparison ever attempted. Found
    empirically 2026-08-21: a hand-written client that omitted the field
    was served a `ping` without complaint. Every in-tree caller
    (`warm.client.engine_token`) always stamps a token -- it falls back to
    the literal string `"unversioned"` rather than omitting the field on
    any failure to compute one -- so this was unreachable from any traffic
    this box has ever sent itself; it stops being latent the moment a
    caller outside this module's own client (e.g. a non-Python door) speaks
    the wire protocol without stamping one. Ruling this responds to is the
    same one `skew.UnstampedEngineRootError` already enforces one layer up
    ("an engine root is a stamped build; no stamp, no engine"): a request
    with no way to prove its generation gets no default trust.

    NOT `skew.evict_on_skew`. A tokenless request is evidence about the
    CALLER, not about this server's own generation -- treating it as
    skew would run `close_listener` + `drain`, tearing down the resident
    server this whole shared box depends on, on the word of any single
    anonymous request. That turns a missing field into a one-line remote
    kill switch for every session sharing this pipe. This returns a refusal
    over the SAME connection and nothing more: the listener stays open, no
    other connection is affected, matching module docstring's "NEVER FAIL A
    CALLER" for this caller specifically, while still never dispatching to
    `coordinator_core.ipc.dispatch_message` on its behalf.
    """
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {
            "code": UNTRUSTED_CALLER_ERROR,
            "message": (
                "warm dispatch refused: request carried no _engine_token. "
                "Dispatch through coordinator_core.warm.client, or stamp "
                "skew.compute_client_token() yourself before sending."
            ),
        },
    }


def _settings_home_refusal(request_id, claim: str, resolved: str) -> dict:
    """JSON-RPC 2.0 error envelope for a request that named a settings home
    this server does not serve.

    WHAT IS BEING REFUSED, AND WHY REFUSAL IS THE ANSWER. This server resolved
    `settings_home()` ONCE, out of the environment of whoever spawned it, and
    its identity key is (user, engine-clone, engine-token) -- the settings home
    is not in it. A request naming a different home therefore had exactly two
    possible outcomes before this check existed, and both were silent: the op
    read the WRONG home and returned a correct-looking result, or it WROTE to
    the wrong home. Verified 2026-08-29 through both `coordinator-invoke.cmd`
    and `coordinator-invoke.exe` -- `fleet.mode_show` reporting `fleet_value:
    null` while the overridden home held a set record -- and the diagnosis run
    that found it wrote a fleet-wide advisory suppression into the REAL shared
    home of a box carrying ~50 live sessions
    (state/bug-backlog/2026-08-29-the-warm-server-answers-against-its-spaw-
    f1bcc4154ca4.yaml).

    NOT AN ADVISORY-STATE PROBLEM. `bash_guards/_blanket_disarm.py ::
    marker_path()` resolves the blanket-disarm marker -- a file whose PRESENCE
    turns guards off -- through `settings_home()`, `authz/classification.py`
    keys op authorization off it, and `secrets/` is a directory inside it. A
    silently-wrong home on those paths answers in the direction that DISARMS,
    which is why this is a refusal rather than a warning, and why the posture
    matches the guard directories' own stated default on ambiguity: deny.

    BEFORE `dispatch`, AND THAT IS THE LOAD-BEARING PART. `_run_dispatch` runs
    this check, gated on `isolated=False`, strictly before it opens
    `entry_seam.per_request_state` or calls `dispatch_message` -- so a refused
    request provably never reached a handler and cannot have mutated anything.
    That is what earns -32008 its place in `door_core.c ::
    is_provably_undispatched`, which lets the native door fall through and run
    the call COLD -- in the caller's own process, where `settings_home()`
    resolves the home the caller actually named. The refusal is the honest
    answer on this side of the pipe; the cold leg is the working one. (Prior
    to C2, docs/plans/2026-08-31-the-settings-home-crosses-the-warm-boundary.md,
    this same comparison ran in `_serve_line`; moved to cover the
    `BrokenProcessPool` fallback and the default `dispatch=` leg, neither of
    which `_serve_line`'s own placement ever reached.)

    NOT `skew.evict_on_skew`, for the same reason `_untrusted_caller_response`
    is not: a caller naming another home is evidence about the CALLER's
    environment, not about this server's generation. Tearing down the resident
    server every session on this box shares, on the word of one request's env
    var, would turn an env var into a remote kill switch.

    NOT A FIX FOR THE UNDERLYING DEFECT, said plainly: a warm server still
    serves exactly one settings home, and callers that want another still do
    not get warm service. Resolving the home per REQUEST -- following
    `warm/caller_context.py`'s payload-first shape -- is the second step of
    that row's disposition, plan-sized because ~30 non-test callers of
    `settings_home()` need auditing for import-time resolution. This chunk
    converts a silent wrong answer into a visible one; it does not deliver
    isolation and must not be read as having done so.
    """
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {
            "code": SETTINGS_HOME_MISMATCH_ERROR,
            "message": settings_home_claim.mismatch_message(claim, resolved),
        },
    }


#: Seconds a poll served on a guard-lane thread may wait for its stamp: the lane has
#: `_GUARD_LANE_THREADS` readers, so a longer hold would starve the other polls and hooks.
_GUARD_POLL_WAIT_CAP_SECS = 1.0

#: `.secs` is set only around a guard-lane poll serve; `_store_poll` reads it.
_POLL_WAIT_CAP = threading.local()


def _clamped_wait_secs(params: Mapping) -> float:
    """The poll's `wait_secs`, clamped strictly inside the client read deadline (the answer must
    reach the caller before it gives up) and to the guard-lane cap on a guard-lane thread."""
    raw = params.get("wait_secs")
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or raw != raw:
        return 0.0
    ceiling = float(_POOL_RESULT_DEADLINE_SECS)
    ceiling -= min(_WITHDRAW_MARGIN_SECS, ceiling * 0.25)
    lane_cap = getattr(_POLL_WAIT_CAP, "secs", None)
    if lane_cap is not None:
        ceiling = min(ceiling, float(lane_cap))
    return min(max(float(raw), 0.0), ceiling)


def _store_poll(params: Mapping) -> Optional[dict]:
    """The poll answered from this process's `AckStore`, optionally waiting
    (clamped to `_POOL_RESULT_DEADLINE_SECS`) for the stamp. None when `params`
    carries no usable key."""
    key = params.get("key") or params.get("dispatch_key")
    if not isinstance(key, str) or not key:
        return None
    wait_secs = _clamped_wait_secs(params)
    claimed = params.get("expect_engine")
    expect_engine = dict(claimed) if isinstance(claimed, Mapping) else None
    extra = {"expect_engine": expect_engine} if expect_engine is not None else {}
    status = _ack_store.wait(key, wait_secs, **extra) if wait_secs > 0 else _ack_store.status(key, **extra)
    return {**status, "engine_boot_ns": _ack_store.boot_ns, "engine_pid": os.getpid()}


def _accepts_dispatch_key(dispatch: Callable[..., dict]) -> bool:
    """Whether `dispatch` takes `dispatch_key=`. A caller-injected `dispatch=`
    predating the contract does not, and is called unkeyed (contract § 1)."""
    try:
        params = inspect.signature(dispatch).parameters
    except (TypeError, ValueError):
        return False
    return "dispatch_key" in params or any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
    )


def _door_poll_argv(method: Any, params: Any) -> Optional[list]:
    """argv of an `invoke.from_argv` frame that is the door-form reconcile
    poll: no `entrypoint`, `argv[0]` exactly `warm.request_status`."""
    if method != "invoke.from_argv" or not isinstance(params, Mapping):
        return None
    argv = params.get("argv")
    if params.get("entrypoint") or not isinstance(argv, list) or not argv:
        return None
    return argv if argv[0] == _REQUEST_STATUS_METHOD else None


def _is_self_stopping_entrypoint(method: Any, params: Any) -> bool:
    return (
        method == "invoke.from_argv"
        and isinstance(params, Mapping)
        and params.get("entrypoint") in _SELF_STOPPING_ENTRYPOINTS
    )


def _is_relayed_foreign_hook(method: Any, params: Any) -> bool:
    """True for a `hook-run hooks.foreign_hook` relay: run here it would give the script this
    server's environment instead of its caller's."""
    if method != "invoke.from_argv" or not isinstance(params, Mapping):
        return False
    argv = params.get("argv")
    return params.get("entrypoint") == "hook-run" and isinstance(argv, list) and "hooks.foreign_hook" in argv


def _is_from_argv_result(value: Any) -> bool:
    return (
        isinstance(value, dict)
        and isinstance(value.get("stdout"), str)
        and isinstance(value.get("stderr"), str)
        and isinstance(value.get("exit_code"), int)
        and not isinstance(value.get("exit_code"), bool)
    )


def _door_poll_params_text(argv: list, cwd: Any) -> Optional[str]:
    """The poll's params JSON text: `--params-file PATH` (relative to the caller's `cwd`) when
    given, else the first positional. The CLI's own `--params-file` form never reaches its
    argparse on this path, so it is read here or the documented reconcile is unreachable."""
    if "--params-file" in argv:
        i = argv.index("--params-file")
        if i + 1 >= len(argv) or not isinstance(argv[i + 1], str):
            return None
        path = Path(argv[i + 1])
        if not path.is_absolute() and isinstance(cwd, str) and cwd:
            path = Path(cwd) / path
        try:
            return path.read_text(encoding="utf-8-sig")
        except OSError:
            return None
    positional = [a for a in argv[1:] if isinstance(a, str) and not a.startswith("--")]
    return positional[0] if positional else None


def _door_poll_reply(argv: list, cwd: Any = None) -> dict:
    """The `invoke.from_argv` result for a door-form poll. A finished key whose
    retained result is a from_argv reply is replayed verbatim (the landed op's
    own stdout, stderr and exit code); every other state prints the status
    JSON with exit 0. Only a malformed key exits 1."""
    params: Any = None
    text = _door_poll_params_text(argv, cwd)
    if text is not None:
        try:
            params = json.loads(text)
        except ValueError:
            params = None
    status = _store_poll(params) if isinstance(params, Mapping) else None
    if status is None:
        return {
            "stdout": "",
            "stderr": (
                f"{_REQUEST_STATUS_METHOD} requires 'key' (non-empty string): "
                "pass '{\"key\": \"<dispatch_key>\"}' or --params-file PATH\n"
            ),
            "exit_code": 1,
        }
    retained = status.get("result")
    if status.get("state") == dispatch_ack.STATE_FINISHED and _is_from_argv_result(retained):
        return dict(retained)
    return {"stdout": json.dumps(status) + "\n", "stderr": "", "exit_code": 0}


def _serve_line(
    raw_line: bytes,
    *,
    write: Callable[[bytes], None],
    version_state: "skew.ServerVersionState",
    server_sha: Optional[str],
    close_listener: Callable[[], None],
    drain: Callable[[], None],
    release_in_flight: Callable[[], None],
    dispatch: Callable[..., dict] = _run_dispatch,
    mark_invocation: Callable[[], None] = idle.mark_invocation,
    record_invocation: Callable[[bool], None] = lambda warm: None,
    record_exit: Callable[..., None] = lambda reason, detail=None: None,
    record_served_repo: Callable[[Any], None] = lambda repo_root: None,
    rearm_spool_drain: Callable[[Any], None] = lambda repo_root: None,
    engine_root: Optional[Path] = None,
    transport_stream: Any = None,
    legacy_token: Optional[str] = None,
    server_token: Optional[str] = None,
    outstanding: Optional[Callable[[], int]] = None,
) -> None:
    """Process one request frame for one connection: write exactly one
    response frame (or delegate that write to `warm.skew.evict_on_skew`'s
    own `respond` callable on a detected skew), then release this request's
    in-flight slot. Never raises -- see module docstring's "NEVER FAIL A
    CALLER".

    A frame with no `_engine_token` at all is refused via
    `_untrusted_caller_response` BEFORE `version_state.is_skewed` is ever
    consulted -- a fail-CLOSED default distinct from the skew path itself:
    this does not close the listener or drain, it only refuses this one
    connection, so an untrusted caller cannot use its own missing token to
    evict a server every other session on the box is relying on. See
    `_untrusted_caller_response`'s own docstring for the full defect.

    `release_in_flight` is idempotency-guarded here (not by the caller) so
    it is safe to call it once inline (right after the response is written,
    which is what lets a skew-triggered `drain()` observe this request as
    already-released rather than deadlocking on its own count) and have the
    connection thread's own cleanup call it again as a no-op safety net.

    Pops `_caller` (the caller's own resolved identity SET, set by
    `warm.client._try_warm_dispatch_inner` and by `door.c`) off `msg` the
    same way `_engine_token` is already popped, resolves it into a
    `warm.caller_context.CallerContext` via `caller_context.
    resolve_caller_context`, and passes that object through to `dispatch`
    as a `caller=` kwarg -- `_run_dispatch`'s own docstring covers the
    bind/no-op contract from there. Absent entirely (older client, or a
    caller this transport cannot identify) resolves to a `CallerContext`
    whose `session_id`/`agent_id` are `None` (no ambient fallback for a
    per-call fact -- see `caller_context`'s own docstring), which is a
    no-op bind, not a fabricated identity. No deprecated top-level
    `_session_id` key is read any more (docs/plans/2026-08-30-every-op-
    runs-in-the-callers-environment.md § C1b) -- `door.c` and `warm.client`
    both send `_caller` now, and this repo publishes and installs both
    images in lockstep, so the mixed-version state an alias would defend
    against does not occur.

    Pops `_settings_home` (the caller's own resolved settings home, stamped
    by `warm.client._try_warm_dispatch_inner` and by the native door only
    when that caller EXPLICITLY set `COORDINATOR_SETTINGS_HOME`) and joins it
    onto `caller` (`dataclasses.replace(caller, settings_home=claimed_home)`)
    rather than comparing it here -- the mismatch check itself now lives in
    `_run_dispatch`, gated on `isolated=False`, so it is reached from every
    unisolated dispatch leg `dispatch=` might be bound to, not only this
    function's own call site. Absent (no override in the caller's
    environment, which is every ordinary invocation) is not a mismatch and
    costs one `dict.pop`, no `settings_home()` resolution; see
    `_settings_home_refusal` for the defect and `warm/settings_home_claim.py`
    for why absence may never refuse.

    Pops `_env` (C4, the declared-env-set envelope object the rewritten door
    legs emit) and folds it onto `caller` via `caller_context.merge_env_axis`
    -- the server's ONE dual-read seam, consuming either the new `_env`
    shape or the legacy `_caller`/`_settings_home` shape this function
    already joined above, and resolving both to the same effective caller
    facts (`test_envelope_producer_parity.py ::
    test_dual_read_legacy_and_env_agree`). See that function's own
    docstring for the merge; this function's job is only to pop the field
    and hand it over.

    `mark_invocation` runs for EVERY frame this function is handed,
    including a skew-evicting one -- `warm.idle`'s own module docstring
    ("IDLE CLOCK OWNERSHIP") calls this out as deliberate, not a bug to
    suppress. `record_invocation` records a served (warm) request for
    `warm.telemetry`; `record_exit` records why this server is about to
    exit, called before `drain` on the skew path so `_ctx_shutdown`'s later
    `telemetry.flush()` observes the reason.

    `record_served_repo` is called, once per request that carries one, with
    the envelope's own `_origin_worktree` (`ipc.resolve_request_repo`) --
    this is `warm.push_cadence`'s THE REPO SET derivation: the set of repos
    a server has actually served is built from exactly this call, never
    from a disk scan. Resolved here (before `dispatch`, zero spawns, an
    in-process read of the already-parsed envelope) rather than inside
    `_run_dispatch`/`_pool_dispatch_worker`, so it is recorded identically
    whether this request runs in-process or in a pool worker process --
    `_pool_dispatch_worker` runs in a SEPARATE process and cannot write
    back into this server's own served-repo set. A request naming no
    worktree (a central/`none`-scoped op) records nothing.
    `rearm_spool_drain` is called with the same repo once the response is written, so an ask the door
    spooled while the request ran drains at once instead of on the repo's next request.

    An `engine.stop_probe` frame carrying `params.report_outstanding` is a read: answered with
    `outstanding()` (what a drain waits out, this frame's own slot excluded) before the skew check,
    so it never evicts, and a source-stale server (every token skewed) still reports.
    """
    mark_invocation()
    released = False

    def _release() -> None:
        nonlocal released
        if not released:
            released = True
            release_in_flight()

    def _write_and_release(response: dict) -> None:
        write(_encode(response))
        _release()

    try:
        msg = _parse_frame(raw_line)
    except _FrameError as exc:
        _write_and_release(exc.response)
        return

    request_id = msg.get("id")
    # A private Workflow engine authenticates the accepted kernel pipe peer,
    # before caller resolution, skew side effects or operation dispatch.
    from coordinator_core.warm import workflow_peer
    try:
        verified_peer = workflow_peer.authorize(transport_stream, msg, engine_root=engine_root)
    except workflow_peer.PrivatePeerRefused:
        _write_and_release(_untrusted_caller_response(request_id))
        return
    client_token = msg.pop("_engine_token", None)
    caller_payload = msg.pop("_caller", None)
    caller = caller_context.resolve_caller_context(
        _with_cached_plugin_root(caller_payload if isinstance(caller_payload, Mapping) else None)
    )
    caller = _strip_ambient_pid(caller, caller_payload)

    if client_token is None:
        _write_and_release(_untrusted_caller_response(request_id))
        return

    probe_params = msg.get("params") if msg.get("method") == _STOP_PROBE_METHOD else None
    if isinstance(probe_params, Mapping) and probe_params.get("report_outstanding") is True:
        held = outstanding() if outstanding is not None else None
        _write_and_release(
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": {"outstanding": max(held - 1, 0) if held is not None else None},
            }
        )
        return

    # invariant: answered before the swap-window and eviction branches, so an old-derivation
    # token never evicts this server; the stop ask keeps its evict path.
    if (
        legacy_token is not None
        and client_token == legacy_token
        and msg.get("method") != _STOP_PROBE_METHOD
    ):
        _write_and_release(_token_skew_reply_for(server_token or "")(request_id, client_token))
        return

    # A publish swap window: this pair keeps evaluating the requests bound to its own generation
    # until the successor answers; the copy raising the source axis never evicts it. A request
    # bound to another generation is refused (no eviction, no drain, no exit record) so the caller
    # goes cold and parks; eviction proceeds after the round. Ordered after the trust check. The
    # publish's own stop ask (engine.stop_probe, deliberately skewed token) takes the skew
    # eviction below: respond, close listener, drain, exit.
    in_swap_window = (
        engine_root is not None
        and msg.get("method") != _STOP_PROBE_METHOD
        and _swap_window_open(engine_root)
    )
    if in_swap_window:
        if version_state.is_token_skewed(client_token):
            _write_and_release(skew.build_skew_response(request_id, server_sha, client_token))
            return
    elif version_state.is_skewed(client_token):
        axes = getattr(version_state, "last_skew_axes", ())
        record_exit(
            telemetry.EXIT_REASON_SKEW,
            ",".join(axes) if axes else None,
        )
        skew.evict_on_skew(
            respond=_write_and_release,
            close_listener=close_listener,
            drain=drain,
            request_id=request_id,
            server_sha=server_sha,
            client_token=client_token,
        )
        return
    elif engine_root is not None and _engine_landing.tree_moved_since_import(engine_root):
        record_exit(telemetry.EXIT_REASON_SKEW, "engine_moved")
        skew.evict_on_skew(
            respond=_write_and_release,
            close_listener=close_listener,
            drain=drain,
            request_id=request_id,
            server_sha=server_sha,
            client_token=client_token,
        )
        return

    claimed_home = settings_home_claim.request_claim(msg)
    msg.pop(settings_home_claim.SETTINGS_HOME_FIELD, None)
    caller = replace(caller, settings_home=claimed_home)

    # THE ONE DECLARED-ENV-SET AXIS (C4). Pops the envelope-level `_env`
    # object (the new door legs' emission, C2/C3) the same way `_caller` and
    # `_settings_home` are popped above, and folds it onto `caller` via
    # `caller_context.merge_env_axis` -- which DUAL-READS: a request
    # carrying `_env` uses it verbatim, a request carrying only the legacy
    # `_caller`/`_settings_home` fields (every `warm.client`/`warm.hook_http`
    # request today, since neither producer moves to `_env` in this plan --
    # see `test_envelope_producer_parity.py`) has an equivalent env axis
    # synthesized from what was already joined onto `caller` above. Popped
    # unconditionally, even when absent (`None`), so `dispatch_message`
    # never sees transport metadata leak into an op's params.
    env_payload = msg.pop("_env", None)
    caller = caller_context.merge_env_axis(caller, env_payload)
    if verified_peer is not None and verified_peer.get('kind') == 'worker':
        caller = caller_context.with_verified_native_actor(
            caller, verified_peer['verified_native_actor'],
        )

    # THE DISPATCH-ACK KEY (contract § 1, § 9). Popped the same way
    # `_engine_token`/`_caller`/`_settings_home`/`_env` are popped above --
    # transport metadata, never an op param. Absent for an unkeyed frame
    # (an old door, or an old client caught in a rollout skew window): that
    # frame is dispatched exactly as before this contract existed, and
    # recorded nowhere (contract § 1).
    dispatch_key = msg.pop("_dispatch_key", None)
    method = msg.get("method") if isinstance(msg, dict) else None
    _bind_trusted_caller_pid(msg, method, caller)

    # POLL INTERCEPT (D5, contract § 9). Answered directly from `AckStore`
    # in THIS accept process, before `admit` and before `dispatch` --
    # `warm.request_status` is never submitted to the pool (a pool worker
    # cannot see this process's memory) and never itself subject to
    # `admit`'s tombstone/skew refusal, so a poll always resolves to one of
    # the four states, never a -32004.
    if method == _REQUEST_STATUS_METHOD:
        params = msg.get("params")
        status = _store_poll(params if isinstance(params, Mapping) else {})
        if status is None:
            status = {
                "state": dispatch_ack.STATE_UNKNOWABLE,
                "reason": dispatch_ack.REASON_NO_RESIDENT_ENGINE,
                "engine_boot_ns": _ack_store.boot_ns,
                "engine_pid": os.getpid(),
            }
        record_invocation(True)
        _write_and_release({"jsonrpc": "2.0", "id": request_id, "result": status})
        return

    # DOOR-FORM POLL: the native door sends the poll as `invoke.from_argv`
    # with `argv[0] == "warm.request_status"`. Answered here for the same
    # reason as the bare form -- a pool worker cannot see this process's store.
    door_poll_argv = _door_poll_argv(method, msg.get("params"))
    if door_poll_argv is not None:
        record_invocation(True)
        _write_and_release(
            {"jsonrpc": "2.0", "id": request_id, "result": _door_poll_reply(door_poll_argv, (msg.get("params") or {}).get("cwd"))}
        )
        return

    if _is_self_stopping_entrypoint(method, msg.get("params")):
        record_invocation(True)
        _write_and_release(
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {
                    "code": _ENTRYPOINT_NOT_WARM_LOADABLE_ERROR,
                    "message": (
                        "invoke.from_argv: this entrypoint stops the engine that would serve "
                        "it; not dispatched, run it cold"
                    ),
                },
            }
        )
        return

    if _is_relayed_foreign_hook(method, msg.get("params")):
        record_invocation(True)
        _write_and_release(
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {
                    "code": _ENTRYPOINT_NOT_WARM_LOADABLE_ERROR,
                    "message": "invoke.from_argv: hooks.foreign_hook runs under its caller's own "
                    "environment; not dispatched, run it cold",
                },
            }
        )
        return

    # An unkeyed MUTATING frame (every door frame) is keyed here, so a later
    # -32004 can name a key the poll resolves (contract § 1).
    if dispatch_key is None and method and _accepts_dispatch_key(dispatch) and _op_may_mutate(method):
        dispatch_key = dispatch_ack.mint_key()

    # ADMIT (D2, D3). Only non-COMPUTE_ONLY methods are recorded, matching
    # `_op_may_mutate`'s own fail-closed rule -- a COMPUTE_ONLY dispatch is
    # free to re-run and gets no record. Runs AFTER every refusal above that
    # already proves a frame was never dispatched (untrusted caller, skew)
    # and BEFORE `dispatch(...)` -- the settings-home refusal is NOT one of
    # these; it fires later, inside `_run_dispatch`/`_pool_dispatch`'s
    # `BrokenProcessPool` fallback, and is covered by the `not-dispatched`
    # stamp there instead (contract § 2).
    if dispatch_key is not None and _op_may_mutate(method):
        try:
            admitted = _ack_store.admit(dispatch_key, method)
        except Exception:  # noqa: BLE001 -- a raising store refuses, never dispatches unacknowledged
            admitted = False
        if not admitted:
            response = {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {
                    "code": DISPATCH_KEY_TOMBSTONED_ERROR,
                    "message": (
                        "dispatch key already recorded (admitted, stamped, or "
                        "tombstoned): this frame must not be re-dispatched. "
                        f"poll it instead via {_REQUEST_STATUS_METHOD}."
                    ),
                },
            }
            record_invocation(True)
            _pending_row = getattr(_REQUEST_ROW, "value", None)
            if isinstance(_pending_row, dict):
                # key_refused: a refused key is not a wedge, so the undispatched detector skips this row.
                _pending_row.update(op=method, outcome=hang_restart.UNDISPATCHED_OUTCOME, key_refused=True)
            _write_and_release(response)
            return

    try:
        from coordinator_core.ipc import resolve_request_repo

        origin_repo = resolve_request_repo(msg)
    except Exception:  # noqa: BLE001 -- recording the served repo must never fail a caller
        origin_repo = None
    if origin_repo is not None:
        try:
            record_served_repo(origin_repo)
        except Exception:  # noqa: BLE001 -- see above
            pass

    try:
        # UNKEYED FRAMES CALL `dispatch` EXACTLY AS BEFORE THIS CONTRACT
        # EXISTED (contract § 1) -- no `dispatch_key=` kwarg at all when
        # none was sent, so a caller-injected `dispatch=` fake predating
        # this contract (`test_server_loop.py` et al, none of which accept
        # a `dispatch_key` kwarg) keeps working unchanged.
        if dispatch_key is not None:
            response = dispatch(msg, caller=caller, dispatch_key=dispatch_key)
        else:
            response = dispatch(msg, caller=caller)
    except Exception as exc:  # noqa: BLE001 -- never fail the caller, see module docstring
        response = {
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {
                "code": INTERNAL_ERROR,
                "message": f"internal error: {exc!r}",
                "data": _internal_error_data(exc, method),
            },
        }
        _log_internal_error(exc, request_id, method, engine_root)
    if (
        in_swap_window
        and isinstance(response, dict)
        and (response.get("error") or {}).get("code") == INTERNAL_ERROR
    ):
        # An evaluation that failed over a partly copied tree is refused so the caller goes cold.
        response = skew.build_skew_response(request_id, server_sha, client_token)
    elif (
        engine_root is not None
        and isinstance(response, dict)
        and (response.get("error") or {}).get("code") == INTERNAL_ERROR
        and _engine_landing.tree_moved_since_import(engine_root)
    ):
        # trap: the broad except above turns a raised EngineMoved into INTERNAL_ERROR; detect by the stat, not the type.
        record_exit(telemetry.EXIT_REASON_SKEW, "engine_moved")
        skew.evict_on_skew(
            respond=_write_and_release,
            close_listener=close_listener,
            drain=drain,
            request_id=request_id,
            server_sha=server_sha,
            client_token=client_token,
        )
        return
    record_invocation(True)
    _write_and_release(response)
    if method == "ping" and isinstance(response, dict) and "error" not in response:
        hang_restart.note_health_answered()
    if origin_repo is not None:
        try:
            rearm_spool_drain(origin_repo)
        except Exception:  # noqa: BLE001 -- see above
            pass


_INTERNAL_ERROR_FRAME_LIMIT = 8


def _traceback_label(frame: Any) -> str:
    """'repo-relative-file:function:line' for one traceback frame summary."""
    name = frame.filename
    try:
        name = Path(name).resolve().relative_to(_engine_clone_root()).as_posix()
    except Exception:  # noqa: BLE001 -- a path outside the repo keeps its own spelling
        name = str(name).replace("\\", "/")
    return f"{name}:{frame.name}:{frame.lineno}"


def _internal_error_data(exc: BaseException, method: Any) -> dict:
    """The INTERNAL_ERROR `error.data` payload: type, errno, filename, filename2, op and the
    innermost frames of the traceback. Never raises."""
    try:
        import traceback as _traceback

        frames = [_traceback_label(f) for f in _traceback.extract_tb(exc.__traceback__)[-_INTERNAL_ERROR_FRAME_LIMIT:]]
        filename = getattr(exc, "filename", None)
        filename2 = getattr(exc, "filename2", None)
        return {
            "type": type(exc).__name__,
            "errno": getattr(exc, "errno", None) if isinstance(getattr(exc, "errno", None), int) else None,
            "filename": None if filename is None else os.fsdecode(filename) if isinstance(filename, (str, bytes, os.PathLike)) else repr(filename),
            "filename2": None if filename2 is None else os.fsdecode(filename2) if isinstance(filename2, (str, bytes, os.PathLike)) else repr(filename2),
            "op": method if isinstance(method, str) else None,
            "frames": frames,
        }
    except Exception:  # noqa: BLE001 -- building diagnostics must never fail the caller
        return {"type": type(exc).__name__, "frames": []}


def _log_internal_error(exc: BaseException, request_id: Any, method: Any, engine_root: Optional[Path]) -> None:
    """Append the full traceback, keyed by request id, to the warm internal-error log. Never raises."""
    if engine_root is None:
        return
    try:
        import traceback as _traceback

        telemetry.record_internal_error(
            engine_root=engine_root,
            request_id=request_id,
            op=method if isinstance(method, str) else None,
            error_type=type(exc).__name__,
            traceback_text="".join(_traceback.format_exception(type(exc), exc, exc.__traceback__)),
        )
    except Exception:  # noqa: BLE001 -- logging must never fail the caller
        return


def _swap_window_open(engine_root: Path) -> bool:
    """True while a hand-land holds the landing marker or a publish round holds the publish marker
    for `engine_root`. A miss costs two stats; an unresolvable svc dir reads False."""
    if _engine_landing.swap_in_progress(engine_root):
        return True
    try:
        return breadcrumb.publish_marker_held(breadcrumb.svc_dir(engine_root))
    except OSError:
        return False


def _handle_connection(
    io: Any,
    *,
    version_state: "skew.ServerVersionState",
    server_sha: Optional[str],
    close_listener: Callable[[], None],
    drain: Callable[[], None],
    in_flight: InFlightCounter,
    dispatch: Callable[..., dict] = _run_dispatch,
    mark_invocation: Callable[[], None] = idle.mark_invocation,
    record_invocation: Callable[[bool], None] = lambda warm: None,
    record_exit: Callable[..., None] = lambda reason, detail=None: None,
    record_served_repo: Callable[[Any], None] = lambda repo_root: None,
    rearm_spool_drain: Callable[[Any], None] = lambda repo_root: None,
    already_entered: bool = False,
    engine_root: Optional[Path] = None,
    legacy_token: Optional[str] = None,
    server_token: Optional[str] = None,
    outstanding: Optional[Callable[[], int]] = None,
) -> None:
    """One connection's request/response lifecycle, run on its own thread.

    Exactly one request per connection, matching `warm.client.
    _try_warm_dispatch_inner`'s own shape (one write, one read, close) --
    there is no live client that keeps a connection open past its single
    request, so this does not loop reading further lines.

    `already_entered`, when True, skips this function's own `in_flight.
    enter()` call because the caller already claimed this request's slot at
    a point that must count as in-flight earlier than this function runs --
    the bounded worker pool's enqueue point (`_ServerContext.
    _enqueue_connection`), per the module docstring's DRAIN SEMANTICS.
    Default False preserves this function's original one-call-does-both
    contract for every direct caller (tests, and any future single-shot
    caller that has not itself already entered).
    """
    if not already_entered:
        in_flight.enter()
    exited = False

    def _exit_once() -> None:
        nonlocal exited
        if not exited:
            exited = True
            in_flight.exit()

    def _write_flushed(data: bytes) -> None:
        io.write(data)
        io.flush()

    def _answer_undelivered_read(reason: str) -> None:
        """Best-effort ANSWER for a connection this process itself
        accepted and enqueued (`already_entered` -- it already holds an
        `in_flight` slot, so a live client is presumed still waiting on
        the far end, unlike the direct-call default-False callers this
        function also serves).

        THE GAP THIS CLOSES: a bare `return` here leaves the accepted
        socket to be reclaimed by this function's own `finally: io.close()`
        with NOT ONE BYTE written back -- indistinguishable, from the
        door/client's own read loop, from the server having vanished
        mid-dispatch (`door_posix.c`'s "connection closed or read failed
        after delivery"). That message is literally true from the door's
        vantage point, but it need not be: this process is alive, holds
        the fd, and can say so. A write attempt here can itself fail (the
        peer may really be gone) -- guarded and swallowed, matching every
        other best-effort write in this module, so a doubly-dead socket
        degrades to today's silent close rather than raising.

        Only ever reached for an ALREADY-ENTERED connection: a direct
        (non-pooled) caller passes `already_entered=False` and is
        unaffected, matching this function's pre-existing contract for
        that path."""
        if not already_entered:
            return
        try:
            _write_flushed(
                _encode(
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {
                            "code": INTERNAL_ERROR,
                            "message": f"warm server accepted this request but could not read it: {reason}",
                        },
                    }
                )
            )
        except OSError:
            pass

    try:
        try:
            line = io.readline()
        except OSError as exc:
            _answer_undelivered_read(f"{exc!r}")
            return
        if not line:
            _answer_undelivered_read("connection closed before a request line arrived")
            return
        _serve_line(
            line,
            write=_write_flushed,
            version_state=version_state,
            server_sha=server_sha,
            close_listener=close_listener,
            drain=drain,
            release_in_flight=_exit_once,
            dispatch=dispatch,
            mark_invocation=mark_invocation,
            record_invocation=record_invocation,
            record_exit=record_exit,
            record_served_repo=record_served_repo,
            rearm_spool_drain=rearm_spool_drain,
            engine_root=engine_root,
            transport_stream=io,
            legacy_token=legacy_token,
            server_token=server_token,
            outstanding=outstanding,
        )
    finally:
        _exit_once()
        try:
            io.close()
        except OSError:
            pass


def _create_pipe_instance(name: str, sid: str) -> int:
    """Create one FOLLOW-ON pipe instance (never the first -- that is
    election's own job) carrying the same restricted ACL as the elected
    first instance. See module docstring's negative-spec for why this
    reaches into `election._build_security_attributes` rather than
    duplicating the SDDL descriptor.
    """
    import ctypes
    import _winapi

    # `_PIPE_READMODE_BYTE` is imported, never redefined: `election` carries
    # the argument and the 8192-byte `-32004` defect it closes, and this site
    # and `election.elect`'s first-instance creation must not drift. Imported
    # inside the function for the same reason `_build_security_attributes` is
    # -- this module is on the resident server's path, not on a caller's.
    from coordinator_core.warm.election import (
        _PIPE_READMODE_BYTE,
        _build_security_attributes,
    )

    security_attributes = _build_security_attributes(sid)
    return _winapi.CreateNamedPipe(
        name,
        _winapi.PIPE_ACCESS_DUPLEX,
        _winapi.PIPE_TYPE_MESSAGE | _PIPE_READMODE_BYTE | _winapi.PIPE_WAIT,
        _winapi.PIPE_UNLIMITED_INSTANCES,
        _PIPE_BUFFER_BYTES,
        _PIPE_BUFFER_BYTES,
        0,
        ctypes.addressof(security_attributes),
    )


def _connect_pipe(handle: int) -> None:
    """Block until a client connects to `handle`. `ERROR_PIPE_CONNECTED`
    (a client already connected before this call was posted) is a win, not
    a failure -- see `_ERROR_PIPE_CONNECTED`'s own comment."""
    import _winapi

    try:
        _winapi.ConnectNamedPipe(handle, _winapi.NULL)
    except OSError as exc:
        if getattr(exc, "winerror", None) != _ERROR_PIPE_CONNECTED:
            raise


def _close_handle(handle: int) -> None:
    import _winapi

    try:
        _winapi.CloseHandle(handle)
    except OSError:
        pass


def _cancel_pending_io(handle: int) -> None:
    """Abort a read blocked on `handle` from another thread (Windows `CancelIoEx`); never raises."""
    try:
        import ctypes

        ctypes.windll.kernel32.CancelIoEx(ctypes.c_void_p(handle), None)
    except Exception:  # noqa: BLE001
        pass


def _wrap_handle(handle: int) -> Any:
    import msvcrt

    fd = msvcrt.open_osfhandle(handle, os.O_RDWR | os.O_BINARY)
    io = os.fdopen(fd, "r+b")
    io._pipe_handle = handle  # the guard lane peeks this handle for readiness
    return io


def _wrap_socket(conn: Any) -> Any:
    io = conn.makefile("rwb")
    io._select_fd = conn.fileno()  # BufferedRWPair has no fileno(); the guard lane selects on this
    conn.close()
    return io


_DRAIN_REFUSAL_READ_SECS = 2.0


def _refuse_while_draining(conn: Any, *, server_sha: Optional[str]) -> None:
    """Answer one connection accepted after `close_listener` with a
    determinate ENGINE_SKEW, without dispatching or counting it in flight.

    ENGINE_SKEW is the one answer `warm.client` treats as "provably not
    executed", so a mutation goes cold safely instead of being reported
    indeterminate.

    NEGATIVE SPEC: never enqueue these, and never count them in
    `in_flight`. Traffic arriving during a drain must not extend the drain
    (`warm.skew`'s module docstring: more traffic SHORTENS a stale server's
    life). Never raises -- this runs on an acceptor thread.
    """
    io = None
    try:
        conn.settimeout(_DRAIN_REFUSAL_READ_SECS)
        io = _wrap_socket(conn)
        _refuse_over_io(io, server_sha)
    except Exception:  # noqa: BLE001 -- a late caller must never cost an acceptor thread
        pass
    finally:
        target = io if io is not None else conn
        try:
            target.close()
        except OSError:
            pass


def _refuse_over_io(
    io: Any,
    server_sha: Optional[str],
    *,
    token_skew: Optional[Callable[[Any, str], dict]] = None,
) -> None:
    """Read one request line from `io` and write the determinate ENGINE_SKEW answer (or the frame
    error / untrusted-caller answer) back, without dispatching. `token_skew`, when given,
    builds the answer for a tokened frame in place of ENGINE_SKEW."""
    line = io.readline()
    if not line:
        return
    try:
        msg = _parse_frame(line)
    except _FrameError as exc:
        response = exc.response
    else:
        request_id = msg.get("id")
        client_token = msg.get("_engine_token")
        if client_token is None:
            response = _untrusted_caller_response(request_id)
        elif token_skew is not None:
            response = token_skew(request_id, client_token)
        else:
            response = skew.build_skew_response(request_id, server_sha, client_token)
    io.write(_encode(response))
    io.flush()


def _refuse_pipe_while_draining(
    handle: int,
    *,
    server_sha: Optional[str],
    token_skew: Optional[Callable[[Any, str], dict]] = None,
) -> None:
    """Windows counterpart of `_refuse_while_draining`: a client that connected to a pipe instance
    after `close_listener` is answered ENGINE_SKEW, never closed with zero bytes.

    A zero-byte close after the client delivered its frame reads as 'connection closed or read
    failed after delivery' at the native door, which fails a hook open; ENGINE_SKEW is the answer
    the door and `warm.client` treat as provably not executed. Runs on its own thread: the pipe read
    is synchronous, so a client that never writes must not hold the accept chain. Never raises."""

    def _run() -> None:
        io = None
        gate = threading.Lock()
        closed = [False]

        def _cancel_read() -> None:
            with gate:
                if closed[0]:
                    return
                _cancel_pending_io(handle)
            # A cancel that lands before the read is issued cancels nothing; re-arm until closed.
            retry = threading.Timer(_DRAIN_REFUSAL_READ_SECS, _cancel_read)
            retry.daemon = True
            retry.start()

        timer = threading.Timer(_DRAIN_REFUSAL_READ_SECS, _cancel_read)
        timer.daemon = True
        try:
            io = _wrap_handle(handle)
            timer.start()
            _refuse_over_io(io, server_sha, token_skew=token_skew)
        except Exception:  # noqa: BLE001 -- a late caller must never cost a thread
            pass
        finally:
            timer.cancel()
            with gate:
                closed[0] = True
            if io is not None:
                try:
                    io.close()
                except OSError:
                    pass
            else:
                _close_handle(handle)

    threading.Thread(target=_run, daemon=True, name="warm-pipe-drain-refusal").start()


_NOT_READY_POLL_SECS = 0.05


class _NotReadyAnswerer:
    """Answers connections that reach a bound listen socket before the real
    acceptors exist, with the determinate ENGINE_SKEW `_refuse_while_draining`
    sends, so `warm.client` treats them as provably not executed and goes cold
    at once instead of waiting out `_preload_op_registry`.

    Accept and `stop()` share one lock: after `stop()` returns, this thread
    never takes another connection, so the real acceptors inherit every later
    arrival. Never raises; each refusal runs on its own short thread so a slow
    reader cannot hold up the next caller.
    """

    def __init__(self, listen_socket: Any, *, server_sha: Optional[str]) -> None:
        self._sock = listen_socket
        self._server_sha = server_sha
        self._lock = threading.Lock()
        self._stopped = False
        self._thread = threading.Thread(
            target=self._loop, daemon=True, name="warm-not-ready-answerer"
        )

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        with self._lock:
            self._stopped = True
        self._thread.join(timeout=1.0)

    def _loop(self) -> None:
        import select

        while True:
            with self._lock:
                if self._stopped:
                    return
                try:
                    readable, _, _ = select.select([self._sock], [], [], _NOT_READY_POLL_SECS)
                    conn = self._sock.accept()[0] if readable else None
                except (OSError, ValueError):
                    return
            if conn is not None:
                threading.Thread(
                    target=_refuse_while_draining,
                    args=(conn,),
                    kwargs={"server_sha": self._server_sha},
                    daemon=True,
                ).start()


def _spawn_background(fn: Callable[..., Any], *args: Any) -> None:
    threading.Thread(target=fn, args=args, name="ask-spool-drain", daemon=True).start()


def _idle_workable(root: Any, *, exclusion_checked: bool = False) -> bool:
    """True when ``root`` is a git checkout without a recovery-hold marker; only such a root receives idle-tick work.
    ``exclusion_checked`` skips the scratch/build test for a caller that already ran it."""
    from coordinator_core.ops.dispatch_emit.automatic_recovery_hold import (
        automatic_recovery_held,
        repo_root_is_checkout,
    )
    from coordinator_core.warm.recovery_roots import served_root_excluded

    path = Path(root)
    if not repo_root_is_checkout(path) or automatic_recovery_held(path):
        return False
    return exclusion_checked or not served_root_excluded(path)


def _idle_work_repos(roots: Any) -> list:
    """``roots`` without held, scratch/build or non-checkout roots."""
    return [root for root in roots if _idle_workable(root)]


def _run_ask_spool_drain(repo_root: Any) -> None:
    from coordinator_core.ops.dispatch_emit.automatic_recovery_hold import automatic_recovery_held

    if automatic_recovery_held(repo_root):
        return
    try:
        from coordinator_core.ask_spool import drain

        drain.run(str(repo_root))
    except Exception as exc:  # noqa: BLE001 -- a drain failure leaves entries pending for the next boot
        print("ask_spool drain failed: %s: %s" % (type(exc).__name__, exc), file=sys.stderr)
    _prepare_fire_owners(repo_root)


def _prepare_fire_owners(repo_root: Any) -> None:
    try:
        from coordinator_core.ops.workflow_fire import fire, fire_owner_index

        registry = fire._registry_dir(str(repo_root))
        if os.name == "nt":
            from coordinator_core.ops.workflow_fire import ntfs_receipt_owners

            ntfs_receipt_owners.prepare(registry)
        else:
            fire_owner_index.ensure_bootstrapped(registry)
    except (OSError, RuntimeError):
        pass


def _fire_owner_gate_key(repo_root: Any) -> tuple:
    return ("fire-owners", str(repo_root))


def _fire_owner_gate_skips(repo_root: Any, now: float) -> bool:
    """True when the idle watch says `_prepare_fire_owners` has nothing to do for `repo_root`. Never on Windows,
    whose NTFS receipt inventory is not visible to a stat."""
    if os.name == "nt":
        return False
    from coordinator_core.warm import idle_watch

    try:
        return idle_watch.GATE.would_skip(_fire_owner_gate_key(repo_root), now)
    except Exception:  # noqa: BLE001 -- an unreadable watch runs the leg
        return False


def _prepare_fire_owners_gated(repo_root: Any, now: float) -> None:
    """`_prepare_fire_owners` through the idle watch: the registry folder, each fire record and the owner index's
    marker and generation are noted before they are read, so an unchanged registry costs stats only. On Windows
    `ntfs_receipt_owners.prepare` is a no-op once prepared and its inventory has no stat signal: ungated. An
    index that is still incomplete, or a registry that is missing, runs again next tick. Runs on the thread that
    reads."""
    if os.name == "nt":
        _prepare_fire_owners(repo_root)
        return
    from coordinator_core.warm import idle_watch

    def _body() -> None:
        registry = None
        try:
            from coordinator_core.ops.workflow_fire import fire, fire_owner_index

            registry = Path(fire._registry_dir(str(repo_root)))
            idle_watch.note_path(registry)
            idle_watch.note_path(registry / fire_owner_index.GENERATION_FILE)
            idle_watch.note_path(fire_owner_index._marker_path(registry))
            try:
                with os.scandir(registry) as entries:
                    for entry in entries:
                        if entry.name.endswith(".json"):
                            idle_watch.note_path(entry.path)
            except OSError:
                idle_watch.note_unknown()
        except (OSError, RuntimeError):
            idle_watch.note_unknown()
        _prepare_fire_owners(repo_root)
        try:
            if registry is None or not registry.is_dir() or not fire_owner_index.is_complete(registry):
                idle_watch.note_unknown()
        except Exception:  # noqa: BLE001
            idle_watch.note_unknown()

    idle_watch.GATE.run(_fire_owner_gate_key(repo_root), _body, now)


# A replacement drain must start after the hung one's claims go stale, or it finds them claimed and mints nothing.
_DRAIN_STUCK_BOUND_S = _ask_spool_drain.STALE_CLAIM_S
CONTINUATION_SWEEP_INTERVAL_S = 300.0


class _DrainTrigger:
    """Starts a background ask-spool drain per served repo on its first request, and again
    whenever a pending spool entry is newer than that repo's last drain start. One drain per
    repo at a time, except that a drain running past `_DRAIN_STUCK_BOUND_S` is replaced, at most
    once per bound period; the re-arm check is a directory scan, no spawn."""

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._last_start: "dict[str, float]" = {}
        self._last_end: "dict[str, float]" = {}
        self._last_forced_key: "dict[str, tuple]" = {}
        self._unstarted_due: "dict[str, Optional[float]]" = {}
        self._handoff_scan = None
        self._handoff_running = False
        self._last_continuation_check: "dict[str, float]" = {}
        self._running: "set[str]" = set()
        self._owner_maintenance_running = False

    @staticmethod
    def _newest_pending(repo_root: Any) -> float:
        from coordinator_core.ask_spool import record

        newest = 0.0
        try:
            with os.scandir(record.spool_dir(str(repo_root))) as it:
                for entry in it:
                    if not entry.name.endswith(record.PENDING_SUFFIX):
                        continue
                    try:
                        newest = max(newest, entry.stat().st_mtime)
                    except OSError:
                        continue
        except OSError:
            return 0.0
        return newest

    _PENDING_SETTLE_NS = 2_000_000_000
    #: spool dir -> (its stat signature, `_newest_pending` at that signature), kept only for a dir unchanged for 2 s.
    _PENDING_MEMO: "dict[str, tuple]" = {}

    @staticmethod
    def _newest_pending_settled(repo_root: Any) -> float:
        """`_newest_pending`, but a spool dir whose stat is unchanged since a scan and was last modified over 2 s ago
        is not listed again: pending entries are added and removed by atomic rename, which moves the dir mtime."""
        from coordinator_core.ask_spool import record

        directory = record.spool_dir(str(repo_root))
        try:
            st = os.stat(directory)
        except OSError:
            _DrainTrigger._PENDING_MEMO.pop(str(directory), None)
            return 0.0
        sig = (st.st_mtime_ns, st.st_ctime_ns, st.st_size, st.st_ino)
        held = _DrainTrigger._PENDING_MEMO.get(str(directory))
        if held is not None and held[0] == sig:
            return held[1]
        newest = _DrainTrigger._newest_pending(repo_root)
        if time.time_ns() - st.st_mtime_ns >= _DrainTrigger._PENDING_SETTLE_NS:
            _DrainTrigger._PENDING_MEMO[str(directory)] = (sig, newest)
        else:
            _DrainTrigger._PENDING_MEMO.pop(str(directory), None)
        return newest

    @staticmethod
    def _forced_key(repo_root: Any, now: float) -> "Optional[tuple]":
        """What a forced drain acts on: the spool dir's mtime, its newest pending mtime, the earliest owed-fire due time and
        the queued entries whose retry time has passed. None when it cannot be read (the drain then runs). Stat and small reads, no spawn."""
        try:
            from coordinator_core.ask_spool import held, record

            root = str(repo_root)
            owed = _ask_spool_drain._owed_fires(root)
            # invariant: due means what held_tick fires on (READY or legacy, retry time passed); a WAITING chained ask
            # counted as due would pin the key, and its later turn to READY would never change it.
            due_held = frozenset(
                sid
                for sid, header in held.held_entries(root)
                if not _ask_spool_drain._foreign_header(root, header)
                and float(header.get("next_attempt_at") or 0.0) <= now
                and (
                    _ask_spool_drain._legacy_held_entry(root, sid, header)
                    or held.evaluate(root, {**header, "spool_id": sid}) == held.READY
                )
            )
            try:
                spool_mtime = os.stat(record.spool_dir(root)).st_mtime_ns
            except FileNotFoundError:
                spool_mtime = 0
            return (
                spool_mtime,
                _DrainTrigger._newest_pending(repo_root),
                min(owed.values()) if owed else None,
                due_held,
            )
        except Exception:  # noqa: BLE001 -- an unreadable key never withholds a drain
            return None

    def maybe_drain(
        self, repo_root: Any, *, spooled_after_last_drain: bool = False, force: bool = False
    ) -> None:
        """Start a drain when one is due. `spooled_after_last_drain` (a request's completion) compares against when the
        last drain ended, so an entry a drain failed and rewrote never re-arms it; a request's start compares against
        when it began, retrying such entries. `force` (the idle tick: a held entry released, or a fire retry due) skips
        the mtime re-arm test, which sees pending entries and never a `.minted` retry."""
        from coordinator_core.ops.dispatch_emit.automatic_recovery_hold import automatic_recovery_held

        if automatic_recovery_held(repo_root):
            return
        if force:
            from coordinator_core.warm.recovery_roots import idle_eligible

            if not idle_eligible(Path(repo_root)):
                return
        key = str(repo_root)
        forced_key = self._forced_key(repo_root, self._clock()) if force else None
        with self._lock:
            now = self._clock()
            if key in self._running:
                started = self._last_start.get(key)
                if started is None or now - started < _DRAIN_STUCK_BOUND_S:
                    return
                if not force and self._newest_pending(repo_root) <= 0.0:
                    return
            elif force:
                if forced_key is not None and forced_key == self._last_forced_key.get(key):
                    owed_at = forced_key[2]
                    if owed_at is None or owed_at > now:
                        return
            else:
                last = self._last_end.get(key) if spooled_after_last_drain else self._last_start.get(key)
                if last is None and spooled_after_last_drain:
                    return
                if (
                    last is not None
                    and self._newest_pending(repo_root) <= last
                    and not (not spooled_after_last_drain and self._continuation_due(key, repo_root, now))
                ):
                    return
            self._running.add(key)
            self._last_start[key] = now
            self._last_continuation_check[key] = now
        _spawn_background(self._drain, key, repo_root, now, force)

    def kick_pending(self, repo_roots: Any) -> None:
        """Warm-up kick: force a drain for each repo of `repo_roots` that holds a pending spool entry.
        `maybe_drain(force=True)` still refuses a held or recovery-ineligible repo. Never raises."""
        for repo in repo_roots:
            try:
                if self._newest_pending(repo) > 0.0:
                    self.maybe_drain(repo, force=True)
            except Exception:  # noqa: BLE001 -- one repo's failure leaves the others their kick
                import logging

                logging.getLogger(__name__).warning("warm-up spool drain kick failed", exc_info=True)

    def _pending_handoff(self) -> bool:
        from coordinator_core.ask_spool import handoff_watch

        now = self._clock()
        with self._lock:
            if self._handoff_running:
                return False
            if self._handoff_scan is None:
                self._handoff_scan = handoff_watch.Pending()
            if not self._handoff_scan.due(now):
                return False
            self._handoff_running = True

        def visit():
            try:
                self._handoff_scan.visit(now)
            finally:
                with self._lock:
                    self._handoff_running = False

        try:
            _spawn_background(visit)
        except Exception:
            with self._lock:
                self._handoff_running = False
            raise
        return True

    def pending_tick(self, repo_roots: Any) -> bool:
        """Idle-tick arm: force a drain for each repo of `repo_roots` holding a pending spool entry newer than that
        repo's last drain end and no running drain, or a run made and never started (`_unstarted_owed`). Compares to the drain END, so an entry a drain failed and rewrote
        never re-kicks. One scandir per repo, no spawn here. True when a drain started. Never raises."""
        try:
            started = self._pending_handoff()
        except (OSError, RuntimeError, ValueError):
            started = False
        for repo in repo_roots:
            try:
                key = str(repo)
                with self._lock:
                    if key in self._running:
                        continue
                    last_end = self._last_end.get(key, 0.0)
                    before = self._last_start.get(key)
                if self._newest_pending_settled(repo) <= last_end:
                    if not self._unstarted_owed(repo, before or 0.0):
                        continue
                    with self._lock:
                        self._last_forced_key.pop(key, None)  # the key does not see a run coming due
                self.maybe_drain(repo, force=True)
                with self._lock:
                    started = started or self._last_start.get(key) != before
            except Exception:  # noqa: BLE001 -- one repo's failure leaves the others their kick
                import logging

                logging.getLogger(__name__).warning("pending spool drain kick failed", exc_info=True)
        return started

    #: Seconds until a drain is asked again for an unstarted run the last one left alone (held, no memory free).
    _UNSTARTED_REASK_S = 3600.0

    def _unstarted_owed(self, repo_root: Any, last_start: float) -> bool:
        """True when a run made in this repo and never started came due after the last drain began. Without this a repo
        no request reaches keeps such a run unstarted and its owner untold."""
        from coordinator_core.warm import idle_watch

        key = str(repo_root)
        now = self._clock()

        def read() -> bool:
            due = _ask_spool_drain.unstarted_due_at(key, now)
            self._unstarted_due[key] = due
            if due is not None:
                idle_watch.note_due(now + self._UNSTARTED_REASK_S)
            return False

        idle_watch.GATE.run(("unstarted", key), read, now)
        due = self._unstarted_due.get(key)
        return due is not None and (due > last_start or now - last_start >= self._UNSTARTED_REASK_S)

    def maintain_fire_owners(self, repo_roots: Any) -> None:
        with self._lock:
            if self._owner_maintenance_running:
                return
            ready = [repo for repo in repo_roots if str(repo) not in self._running]
            if not ready:
                return
            now = time.time()
            ready = [repo for repo in ready if not _fire_owner_gate_skips(repo, now)]
            if not ready:
                return
            self._owner_maintenance_running = True
        _spawn_background(self._maintain_fire_owners, ready)

    def _maintain_fire_owners(self, repo_roots: Any) -> None:
        try:
            for repo in repo_roots:
                _prepare_fire_owners_gated(repo, time.time())
        finally:
            with self._lock:
                self._owner_maintenance_running = False

    def _continuation_due(self, key: str, repo_root: Any, now: float) -> bool:
        """True when a bug-blitz continuation record awaits its fire. Reads the clock before the disk: one scandir at
        most per `CONTINUATION_SWEEP_INTERVAL_S` per repo, no spawn."""
        checked = self._last_continuation_check.get(key)
        if checked is not None and now - checked < CONTINUATION_SWEEP_INTERVAL_S:
            return False
        self._last_continuation_check[key] = now
        from coordinator_core.bug_blitz import continuation_fire

        return continuation_fire.has_owed(repo_root, now)

    def _drain(self, key: str, repo_root: Any, started: float, force: bool = False) -> None:
        try:
            if force:
                from coordinator_core.warm.recovery_roots import idle_eligible

                if not idle_eligible(Path(repo_root)):
                    return
            _run_ask_spool_drain(repo_root)
            if force:
                after = self._forced_key(repo_root, self._clock())
                with self._lock:
                    if after is None:
                        self._last_forced_key.pop(key, None)
                    else:
                        self._last_forced_key[key] = after
        finally:
            with self._lock:
                if self._last_start.get(key) == started:
                    self._running.discard(key)
                    self._last_end[key] = self._clock()


def _token_skew_reply_for(server_token: str) -> Callable[[Any, str], dict]:
    """The typed token-skew answer builder for a client whose token derives from `_engine_stamp`."""

    def _reply(request_id: Any, client_token: str) -> dict:
        return skew.build_token_skew_response(
            request_id,
            client_token=client_token,
            server_token=server_token,
            client_derivation=skew.TOKEN_DERIVATION_LEGACY_STAMP,
            server_derivation=skew.TOKEN_DERIVATION_SOURCE_HEAD,
        )

    return _reply


def _refuse_token_skew(conn: Any, reply: Callable[[Any, str], dict]) -> None:
    """Answer one alias-endpoint connection with the typed token-skew reply. Never raises."""
    io = None
    try:
        conn.settimeout(_DRAIN_REFUSAL_READ_SECS)
        io = _wrap_socket(conn)
        _refuse_over_io(io, None, token_skew=reply)
    except Exception:  # noqa: BLE001 -- an old bridge must never cost the alias thread
        pass
    finally:
        try:
            (io if io is not None else conn).close()
        except OSError:
            pass


class _TokenSkewAlias:
    """The legacy-derivation endpoint, bound beside the real one and serving typed refusals only.

    An old bridge dials `<legacy token>.sock` / the legacy pipe name; without this it finds
    nothing and reads as a timeout. This never dispatches, never counts in flight and never
    triggers eviction. `close()` is idempotent and never raises."""

    def __init__(self, *, listen_socket: Any = None, path: Optional[Path] = None) -> None:
        self._sock = listen_socket
        self._path = path
        self._identity = election.socket_identity(path) if path is not None else None
        self._closed = threading.Event()

    def closed(self) -> bool:
        return self._closed.is_set()

    def close(self) -> None:
        self._closed.set()
        if self._sock is not None:
            try:
                self._sock.close()
            except Exception:  # noqa: BLE001
                pass
        if self._path is not None:
            election.unlink_if_owned(self._path, self._identity)


def _bind_token_skew_alias_unix(
    repo_root: Path, legacy_token: str, server_token: str
) -> Optional[_TokenSkewAlias]:
    import errno as _errno
    import socket as _socket

    path = election.socket_path(legacy_token, engine_clone=repo_root)
    election.ensure_private_dir(path.parent, base=breadcrumb.runtime_base())
    sock = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
    bound = False
    try:
        try:
            sock.bind(str(path))
        except OSError as exc:
            if exc.errno != _errno.EADDRINUSE:
                raise
            if not election.reclaim_stale_socket(path):
                print(
                    f"[warm-server] token-skew alias {path.name} is owned by another server; skipping",
                    file=sys.stderr,
                )
                sock.close()
                return None
            sock.bind(str(path))
        bound = True
        os.chmod(path, 0o600)
        sock.listen(election.UNIX_LISTEN_BACKLOG)
    except OSError as exc:
        print(f"[warm-server] token-skew alias not bound: {exc!r}", file=sys.stderr)
        try:
            sock.close()
        except OSError:
            pass
        if bound:
            try:
                os.unlink(path)
            except OSError:
                pass
        return None
    alias = _TokenSkewAlias(listen_socket=sock, path=path)
    reply = _token_skew_reply_for(server_token)

    def _accept_loop() -> None:
        while True:
            try:
                conn, _ = sock.accept()
            except OSError:
                return
            threading.Thread(
                target=_refuse_token_skew,
                args=(conn, reply),
                daemon=True,
                name="warm-token-skew-refusal",
            ).start()

    threading.Thread(target=_accept_loop, daemon=True, name="warm-token-skew-alias").start()
    return alias


def _bind_token_skew_alias_pipe(
    repo_root: Path, legacy_token: str, server_token: str, sid: str
) -> Optional[_TokenSkewAlias]:
    import ctypes
    import _winapi

    from coordinator_core.warm.election import _PIPE_READMODE_BYTE, _build_security_attributes

    name = election.pipe_name(legacy_token, engine_clone=repo_root)
    security_attributes = _build_security_attributes(sid)
    try:
        first = _winapi.CreateNamedPipe(
            name,
            _winapi.PIPE_ACCESS_DUPLEX | _winapi.FILE_FLAG_FIRST_PIPE_INSTANCE,
            _winapi.PIPE_TYPE_MESSAGE | _PIPE_READMODE_BYTE | _winapi.PIPE_WAIT,
            _winapi.PIPE_UNLIMITED_INSTANCES,
            _PIPE_BUFFER_BYTES,
            _PIPE_BUFFER_BYTES,
            0,
            ctypes.addressof(security_attributes),
        )
    except OSError as exc:
        if getattr(exc, "winerror", None) == election.ERROR_ACCESS_DENIED:
            print(
                f"[warm-server] token-skew alias pipe {name} is owned by another server; skipping",
                file=sys.stderr,
            )
        else:
            print(f"[warm-server] token-skew alias not bound: {exc!r}", file=sys.stderr)
        return None
    alias = _TokenSkewAlias()
    reply = _token_skew_reply_for(server_token)

    def _accept_loop() -> None:
        handle = first
        while not alias.closed():
            try:
                _connect_pipe(handle)
            except OSError:
                _close_handle(handle)
                return
            try:
                nxt: Optional[int] = _create_pipe_instance(name, sid)
            except OSError:
                nxt = None
            _refuse_pipe_while_draining(handle, server_sha=None, token_skew=reply)
            if nxt is None:
                return
            handle = nxt

    threading.Thread(target=_accept_loop, daemon=True, name="warm-token-skew-alias").start()
    return alias


def _bind_token_skew_alias(
    repo_root: Path, legacy_token: Optional[str], server_token: str, sid: str
) -> Optional[_TokenSkewAlias]:
    """Bind the legacy-derivation endpoint and serve typed token-skew refusals on it.

    None when there is no distinguishable legacy token, a live server already owns the
    endpoint, or the bind fails -- the alias is best-effort and never costs the server."""
    if not legacy_token or legacy_token == server_token:
        return None
    try:
        if sys.platform == "win32":
            return _bind_token_skew_alias_pipe(repo_root, legacy_token, server_token, sid)
        return _bind_token_skew_alias_unix(repo_root, legacy_token, server_token)
    except Exception as exc:  # noqa: BLE001 -- best-effort, see docstring
        print(f"[warm-server] token-skew alias not bound: {exc!r}", file=sys.stderr)
        return None


def _boot_legacy_token(repo_root: Path) -> Optional[str]:
    try:
        return skew.legacy_stamp_token(repo_root)
    except Exception:  # noqa: BLE001 -- no legacy token just means no typed pre-check
        return None


class _ServerContext:

    def __init__(
        self,
        *,
        name: str,
        sid: str,
        version_state: "skew.ServerVersionState",
        engine_root: Optional[Path] = None,
        boot_token: Optional[str] = None,
        listen_socket: Any = None,
        endpoint_path: Optional[Path] = None,
        spawn_epoch: Optional[float] = None,
        listener_at: Optional[float] = None,
        legacy_token: Optional[str] = None,
    ) -> None:
        self.legacy_token = legacy_token
        self.token_skew_alias: Optional[_TokenSkewAlias] = None
        self.name = name
        self.sid = sid
        self.listen_socket = listen_socket
        self.endpoint_path = endpoint_path
        self._endpoint_identity = (
            election.socket_identity(endpoint_path) if endpoint_path is not None else None
        )
        self.version_state = version_state
        self.engine_root = engine_root
        # The generation token this server's pipe name was built from
        # (`main()` computes it once and passes it here rather than having
        # this class re-derive it, so the retirement predicate compares
        # against the token actually EMBEDDED in `self.name` and cannot
        # drift from it). `None` disables the superseded arm entirely --
        # the shape every test that constructs a context directly gets,
        # keeping the idle watchdog's behaviour unchanged for them.
        self.boot_token = boot_token
        self._ladder_gone = (
            idle.make_ladder_gone(Path(engine_root)) if engine_root is not None else None
        )
        self.spawn_epoch = spawn_epoch
        self.listener_at = listener_at
        self.in_flight = InFlightCounter()
        # Pool tasks submitted and not yet settled, counted by the future's
        # own done-callback rather than by the connection thread. The two
        # diverge exactly when it matters: a connection thread gives up at
        # `_POOL_RESULT_DEADLINE_SECS` and releases its `in_flight` slot while
        # the worker process is still running the op. See `drain_outstanding`.
        self._pool_outstanding = InFlightCounter()
        self.telemetry = telemetry.ServerTelemetry()
        self._queue: "queue.Queue[Any]" = queue.Queue()
        self._enqueue_stamps: "dict[int, tuple]" = {}
        self._busy_workers = InFlightCounter()
        self._listening_lock = threading.Lock()
        self._listener_slots_lock = threading.Lock()
        self._listener_slots = 0
        self._listening = True
        self._stopped = threading.Event()
        self._idle_watchdog_stop = threading.Event()
        self._served_repos_lock = threading.Lock()
        self._served_repos: "dict[Path, None]" = {}
        self._drain_trigger = _DrainTrigger()
        self._dispatch_pool: Optional["concurrent.futures.ProcessPoolExecutor"] = None
        self._dispatch_pool_lock = threading.Lock()
        self._guard_pool: Optional["concurrent.futures.ProcessPoolExecutor"] = None
        self._guard_pool_lock = threading.Lock()
        self._long_op_pool: Optional["concurrent.futures.ProcessPoolExecutor"] = None
        self._long_op_pool_lock = threading.Lock()
        self._worker_threads: "list[threading.Thread]" = []
        self._pool_size = WORKER_POOL_SIZE
        self._guard_queue: "queue.Queue[Any]" = queue.Queue()
        self._guard_threads: "list[threading.Thread]" = []

    def close_listener(self) -> None:
        """STOPS ACCEPTING; DOES NOT CLOSE THE ENDPOINT. Flips one
        in-process flag, which the accept-loop guards read to stop
        replenishing pipe instances / accepting new connections. The
        OS-level close and unlink are `_ctx_shutdown`'s step 3, AFTER the
        drain, up to `lifecycle._drain_ceiling_secs` (35s).

        The name is why this docstring exists. Callers -- `skew.
        evict_on_skew`, `lifecycle.begin_shutdown` -- run it first
        precisely to release the endpoint early, and both said so in their
        own docstrings until 2026-08-26. It does not: while the drain runs,
        the endpoint stays bound, a caller is answered ENGINE_SKEW without
        dispatch on both transports (`_refuse_while_draining` on POSIX,
        `_refuse_pipe_while_draining` on Windows; non-spawning per
        `warm/client.py`'s table), and a
        SAME-TOKEN successor cannot bind at all. Different-token successors
        are unaffected -- they bind a different endpoint. See
        `docs/research/2026-08-26-repo-warm-succession.md` § 2; moving the
        release here is advisory item 3 and is a plan, not an edit.
        """
        with self._listening_lock:
            self._listening = False

    def _is_listening(self) -> bool:
        with self._listening_lock:
            return self._listening

    def record_invocation(self, warm: bool) -> None:
        self.telemetry.record_invocation(warm=warm)

    def record_served_repo(self, repo_root: Any) -> None:
        from coordinator_core.warm.recovery_roots import served_root_excluded

        if served_root_excluded(Path(repo_root)):
            return
        key = Path(repo_root)
        with self._served_repos_lock:
            first = key not in self._served_repos
            self._served_repos[key] = None
        if first:
            self._sweep_dead_owner_ref_locks(key)
        self._drain_trigger.maybe_drain(Path(repo_root))

    def rearm_spool_drain(self, repo_root: Any) -> None:
        """Called once a request's response is written: drains an ask spooled while that request was in flight."""
        self._drain_trigger.maybe_drain(Path(repo_root), spooled_after_last_drain=True)

    @staticmethod
    def _sweep_dead_owner_ref_locks(repo_root: Path) -> None:
        """Once per repo key per process: finish or move aside ref locks whose owner died. Never raises."""
        try:
            from coordinator_core.git import ref_lock
            from coordinator_core.git.git_dir import resolve_git_common_dir

            ref_lock.sweep_dead_owner_locks(resolve_git_common_dir(repo_root))
        except Exception:
            import logging

            logging.getLogger(__name__).warning("dead-owner ref-lock sweep failed", exc_info=True)

    def served_repos(self) -> list:
        with self._served_repos_lock:
            return list(self._served_repos.keys())

    def record_exit(self, reason: str, detail: Optional[str] = None) -> None:
        self.telemetry.record_exit(reason, detail)

    def _ensure_dispatch_pool(self) -> "concurrent.futures.ProcessPoolExecutor":
        """Build the `DISPATCH_PROCESS_POOL_SIZE`-worker-process pool on
        first use, double-checked-locking style, so concurrent worker
        THREADS racing to dispatch their first request each see the SAME
        pool rather than each starting their own.
        """
        if self._dispatch_pool is None:
            with self._dispatch_pool_lock:
                if self._dispatch_pool is None:
                    # Directory setup touches the disk: once per engine, so a pool rebuilt after a
                    # recycle on a dispatching thread does none.
                    if not self.__dict__.get("_dispatch_dirs_ready"):
                        self._worker_stderr_dir = breadcrumb.svc_dir(self.engine_root) / _WORKER_STDERR_DIRNAME
                        self._stall_dir = breadcrumb.svc_dir(self.engine_root) / _STALL_DUMPS_DIRNAME
                        _prune_worker_stderr_logs(self._worker_stderr_dir)
                        self._claim_dir = breadcrumb.svc_dir(self.engine_root) / _CLAIMS_DIRNAME
                        _prune_dispatch_claims(self._claim_dir)
                        if _ack_store._journal_dir is None:
                            _ack_store._journal_dir = dispatch_ack.journal_dir_beside(self._claim_dir)
                        self._dispatch_dirs_ready = True
                        if self.__dict__.get("publishes_stall_dir"):
                            _offload_fs(_publish_stall_dir_pointer_logged, self._stall_dir)
                    else:
                        _offload_fs(_prune_worker_stderr_logs, self._worker_stderr_dir)
                        _offload_fs(_prune_dispatch_claims, self._claim_dir)
                    stderr_dir = self._worker_stderr_dir
                    old_stop = self.__dict__.get("_telemetry_drain_stop")
                    if old_stop is not None:
                        old_stop.set()
                    mp_context = multiprocessing.get_context(_POOL_START_METHOD)
                    forward_queue = mp_context.Queue(maxsize=_FORWARD_QUEUE_MAX)
                    self._telemetry_drain_stop = _start_telemetry_drain(forward_queue)
                    self._dispatch_pool = concurrent.futures.ProcessPoolExecutor(
                        max_workers=_dispatch_pool_ceiling() + _LIGHT_RESERVE_WORKERS,
                        mp_context=mp_context,
                        initializer=_worker_process_init,
                        initargs=(str(stderr_dir), str(self._stall_dir), forward_queue, True),
                    )
                    _register_stack_pool(self._dispatch_pool)
        return self._dispatch_pool

    def _ensure_guard_pool(self) -> "concurrent.futures.ProcessPoolExecutor":
        """The pool hook-class and light ops run in. A heavy op's overdue-worker kill or stalled-pool
        recycle swaps out `_dispatch_pool` only, so it never takes an in-flight guard verdict with it;
        sized to the slots the admission gate leaves those classes."""
        if self._guard_pool is None:
            with self._guard_pool_lock:
                if self._guard_pool is None:
                    self._guard_pool = self._build_guard_pool()
        return self._guard_pool

    def _build_guard_pool(self, standby: bool = False) -> "concurrent.futures.ProcessPoolExecutor":
        """A fresh, unstarted guard pool (no worker exists until the first submit). `standby`: the live
        pool keeps its telemetry drain until the swap (`_recycle_wedged_guard_pool`)."""
        self._ensure_dispatch_pool()
        stderr_dir = self._worker_stderr_dir
        mp_context = multiprocessing.get_context(_POOL_START_METHOD)
        live_stop = self.__dict__.get("_guard_telemetry_drain_stop")
        live_queue = self.__dict__.get("_guard_forward_queue")
        if standby and live_queue is not None and live_stop is not None and not live_stop.is_set():
            forward_queue = live_queue
        else:
            forward_queue = mp_context.Queue(maxsize=_FORWARD_QUEUE_MAX)
            if standby:
                self._standby_drain_stop = _start_telemetry_drain(forward_queue)
                self._guard_standby_queue = forward_queue
            else:
                if live_stop is not None:
                    live_stop.set()
                self._guard_telemetry_drain_stop = _start_telemetry_drain(forward_queue)
                self._guard_forward_queue = forward_queue
        pool = concurrent.futures.ProcessPoolExecutor(
            max_workers=_guard_pool_workers(),
            mp_context=mp_context,
            initializer=_worker_process_init,
            initargs=(
                str(stderr_dir), str(self._stall_dir), forward_queue, False, True, self._guard_start_marks().shared,
            ),
        )
        _register_stack_pool(pool)
        return pool

    def _guard_start_marks(self) -> _StartMarks:
        """One set for every guard pool of this server, so a question keeps its place when it moves to a new pool."""
        return self.__dict__.get("_start_marks") or self.__dict__.setdefault("_start_marks", _StartMarks())

    def _ensure_long_op_pool(self) -> "concurrent.futures.ProcessPoolExecutor":
        """The pool `_LONG_OP_OPS` run in, built on the first long op: a pytest-running op holds its
        worker for minutes, so it never takes a dispatch-pool slot, and its overdue kill or rebuild
        swaps out this pool only."""
        pool = self._long_op_pool
        if pool is not None and not (
            isinstance(pool, concurrent.futures.ProcessPoolExecutor) and forkserver_health.forkserver_dead()
        ):
            return pool
        with self._long_op_pool_lock:
            pool = self._long_op_pool
            if pool is None:
                if forkserver_health.forkserver_dead():
                    forkserver_health.reset_forkserver()
                self._long_op_pool = self._build_long_op_pool()
            elif isinstance(pool, concurrent.futures.ProcessPoolExecutor) and forkserver_health.forkserver_dead():
                return self._rebuild_long_op_pool_locked(pool)
        return self._long_op_pool

    def _rebuild_long_op_pool(self, old: Any) -> "concurrent.futures.ProcessPoolExecutor":
        with self._long_op_pool_lock:
            return self._rebuild_long_op_pool_locked(old)

    def _rebuild_long_op_pool_locked(self, old: Any) -> "concurrent.futures.ProcessPoolExecutor":
        # invariant: caller holds `_long_op_pool_lock`.
        # trap: cancel_futures stops a double run, and also cancels other callers' queued items on `old`.
        current = self._long_op_pool
        if current is not None and current is not old:
            return current
        path = forkserver_health.forkserver_socket_path()
        forkserver_health.reset_forkserver()
        if old is not None:
            try:
                old.shutdown(wait=False, cancel_futures=True)
            except Exception:  # noqa: BLE001 -- a pool already torn down has nothing left to cancel
                pass
        self._long_op_pool = None
        self._long_op_pool = self._build_long_op_pool()
        print(f"[warm-server] forkserver socket {path} missing; long-op pool rebuilt", file=sys.stderr)
        return self._long_op_pool

    def _build_long_op_pool(self) -> "concurrent.futures.ProcessPoolExecutor":
        """A fresh, unstarted long-op pool (no worker exists until the first submit)."""
        # Seeds `_worker_stderr_dir`/`_stall_dir`/`_claim_dir`, which only the dispatch-pool build sets; it
        # builds the dispatch pool but never holds one of its slots.
        self._ensure_dispatch_pool()
        mp_context = multiprocessing.get_context(_POOL_START_METHOD)
        forward_queue = mp_context.Queue(maxsize=_FORWARD_QUEUE_MAX)
        live_stop = self.__dict__.get("_long_op_telemetry_drain_stop")
        if live_stop is not None:
            live_stop.set()
        self._long_op_telemetry_drain_stop = _start_telemetry_drain(forward_queue)
        pool = concurrent.futures.ProcessPoolExecutor(
            max_workers=_long_op_pool_workers(),
            mp_context=mp_context,
            initializer=_worker_process_init,
            initargs=(str(self._worker_stderr_dir), str(self._stall_dir), forward_queue, False, False),
        )
        _register_stack_pool(pool)
        return pool

    def _start_guard_standby(self) -> None:
        """Build and boot the next guard pool off the request path once every guard worker is overdue,
        so a recycle swaps to workers that have finished `_worker_process_init` instead of a cold pool
        whose first hooks outrun `_HOOK_LANE_BUDGET_SECS`. One standby at a time; only for a real
        process pool."""
        with self._guard_pool_lock:
            if not isinstance(self._guard_pool, concurrent.futures.ProcessPoolExecutor):
                return
            if self.__dict__.get("_guard_standby_ready") is not None:
                return
            ready = self._guard_standby_ready = threading.Event()
        threading.Thread(target=self._boot_guard_standby, args=(ready,), name="warm-guard-standby", daemon=True).start()

    def _boot_guard_standby(self, ready: threading.Event) -> None:
        """Body of `warm-guard-standby`: build the standby and wait for its workers to boot."""
        pool = None
        try:
            pool = self._build_guard_pool(standby=True)
            futures = [pool.submit(_prewarm_noop) for _ in range(_BOOT_PREWARM_GUARD_WORKERS)]
            _done, pending = concurrent.futures.wait(futures, timeout=_HEAL_PREWARM_WAIT_SECS)
            if pending or any(f.exception() is not None for f in futures):
                raise RuntimeError("guard standby did not boot")
            self._guard_standby = pool
            self._guard_boot_failed = False
            ready.set()
        except Exception as exc:  # noqa: BLE001 -- the next overdue op starts another standby
            print(f"[warm-server] guard standby failed to boot: {exc!r}", file=sys.stderr)
            self._guard_boot_failed = True
            with self._guard_pool_lock:
                self._guard_standby_ready = None
            if pool is not None:
                pool.shutdown(wait=False, cancel_futures=True)
            stop = self.__dict__.pop("_standby_drain_stop", None)
            if stop is not None:
                stop.set()

    def _drop_pool(self, pool: Any) -> bool:
        """Identity-checked: forget `pool` if it is still the live dispatch or guard pool."""
        with self._dispatch_pool_lock:
            if self._dispatch_pool is pool:
                self._dispatch_pool = None
                return True
        if "_guard_pool_lock" in self.__dict__:
            with self._guard_pool_lock:
                if self._guard_pool is pool:
                    self._guard_pool = None
                    return True
        if "_long_op_pool_lock" in self.__dict__:
            with self._long_op_pool_lock:
                if self._long_op_pool is pool:
                    self._long_op_pool = None
                    return True
        return False

    def _heal_lost_pool(self, broken: Any, lane: Any) -> Optional[threading.Event]:
        """After a worker death dropped `broken`, rebuild and prewarm its replacement off the request
        path. `lane` is `_LANE_DISPATCH`, `_LANE_GUARD` or `_LANE_LONG_OP`. Returns the event set when
        the replacement is ready; None when `broken` is not a real process pool. One heal per lane
        runs at a time: a concurrent loss gets the running event."""
        if not isinstance(broken, concurrent.futures.ProcessPoolExecutor):
            return None
        healing = self.__dict__.setdefault("_pool_healing", {})
        with self._dispatch_pool_lock:
            running = healing.get(lane)
            if running is not None and not running.is_set():
                return running
            done = threading.Event()
            healing[lane] = done
        threading.Thread(
            target=self._heal_run, args=(lane, done), name="warm-pool-heal", daemon=True
        ).start()
        return done

    def _guard_pool_healing(self) -> bool:
        healing = self.__dict__.get("_pool_healing", {}).get(_LANE_GUARD)
        return healing is not None and not healing.is_set()

    def _answer_for_held_pool(
        self, msg: dict, caller: Optional[CallerContext], dispatch_key: Optional[str], asked_again: bool,
        holders: list, *, caller_left: bool = False, secs: Optional[float] = None, **held: Any,
    ) -> dict:
        """The reply for a hook op no guard worker can take. A PreToolUse question is answered in this
        process, unless it already cost a worker. Without that answer only an irreversible command goes
        cold: a process per question on a full pool would add to the load that filled it. Everything else,
        and a caller that left, gets the verdict that says the guard did not run. `secs` is what is left of the
        caller's budget, where that is less than a full in-process answer may take."""
        broken = ""
        if not caller_left and _is_reaskable_guard(msg, _effective_method(msg), False):
            if not asked_again:
                answer = self._answer_question_here(msg, caller, dispatch_key, secs)
                if (answer.get("error") or {}).get("code") != _ENTRYPOINT_NOT_WARM_LOADABLE_ERROR:
                    return answer
                broken = answer.get(_NO_VERDICT_KEY) or "broken: this process cannot ask it"
            if _names_irreversible_command(msg):
                return _ask_cold(msg, "no guard worker could take an irreversible command", dispatch_key)
        if dispatch_key is not None:
            _ack_store.stamp(dispatch_key, dispatch_ack.OUTCOME_NOT_DISPATCHED)
        session = caller.session_id if caller is not None else None
        verdict = _guard_held_verdict(msg, holders, session=session, caller_left=caller_left, **held)
        if broken not in ("", "late") and _NO_VERDICT_KEY in verdict:
            verdict[_NO_VERDICT_KEY] = broken
        return verdict

    def _answer_question_here(
        self, msg: dict, caller: Optional[CallerContext], dispatch_key: Optional[str], secs: Optional[float] = None
    ) -> dict:
        """Answer a PreToolUse question in this process within `secs` (default `_ANSWER_HERE_SECS`) and stamp
        its key with that answer. Several may run at once, so nothing here may touch process-wide state."""
        question = _question_as_hook_op(msg, caller)
        answer = None
        unjudged = "late" if question is not None else ""
        asked = time.monotonic()
        secs = _ANSWER_HERE_SECS if secs is None else secs
        deadline = time.monotonic() + secs
        if question is not None and _ANSWERS_HERE.acquire(timeout=secs):
            replies: queue.Queue = queue.Queue()

            def _ask() -> None:
                try:
                    with request_cwd.bind(_question_cwd(msg)):
                        replies.put(_run_dispatch(question, caller=caller, isolated=False, capture_prints=False))
                except Exception as exc:  # noqa: BLE001 -- broken, not late: the cold run decides
                    replies.put({"error": {"message": f"{type(exc).__name__}: {exc}"}})
                finally:
                    _ANSWERS_HERE.release()

            try:
                threading.Thread(target=_ask, name="warm-guard-answer", daemon=True).start()
            except RuntimeError:  # no thread to be had: the cold run decides
                _ANSWERS_HERE.release()
            else:
                try:
                    answer = replies.get(timeout=max(0.0, deadline - time.monotonic()))
                    unjudged = f"broken: {answer['error'].get('message')}" if "error" in answer else ""
                except queue.Empty:
                    pass
        if answer is None or ("error" in answer and answer["error"].get("code") != SETTINGS_HOME_MISMATCH_ERROR):
            self._note_question_unanswered(asked)
            return _ask_cold(msg, "no guard worker could take it and this process could not answer", dispatch_key, unjudged)
        self._answered_here_at = time.monotonic()
        if "error" not in answer and question["method"] != msg.get("method"):
            stdout = json.dumps(answer.get("result", {})) + "\n"
            answer = {**answer, "result": {"stdout": stdout, "stderr": "", "exit_code": 0}}
        if dispatch_key is not None:
            _stamp_dispatch_outcome(dispatch_key, answer)
        return answer

    def _note_question_unanswered(self, asked: float) -> None:
        """Count a question this process could not answer toward the hang restart when no other was answered here
        since `asked` and the held guard workers cannot be replaced: then only a restart brings the guards back.
        Never raises."""
        try:
            stuck = self.__dict__.get("_guard_boot_failed") or (
                len(self.__dict__.get("_guard_overdue") or ()) >= _guard_pool_workers()
                and self._retired_workers_alive() >= _max_retired_workers()
            )
            if stuck and self.__dict__.get("_answered_here_at", 0.0) < asked and getattr(self, "_stall_dir", None):
                _note_stall_in_memory(self._stall_dir)
        except Exception:  # noqa: BLE001 -- the count never costs a reply
            pass

    def _prewarm_pool(self, lane: Any, guard_workers: int = _HEAL_PREWARM_WORKERS) -> "list[concurrent.futures.Future]":
        """Build the lane's pool if absent and start its first workers; the futures resolve once each
        worker has finished `_worker_process_init`."""
        if lane == _LANE_LONG_OP:
            return [self._ensure_long_op_pool().submit(_prewarm_noop)]
        pool = self._ensure_guard_pool() if lane == _LANE_GUARD else self._ensure_dispatch_pool()
        return [pool.submit(_prewarm_noop) for _ in range(guard_workers if lane == _LANE_GUARD else 1)]

    def _heal_run(self, lane: Any, done: threading.Event) -> None:
        booted = False
        try:
            futures = self._prewarm_pool(lane)
            done_futs, _pending = concurrent.futures.wait(futures, timeout=_HEAL_PREWARM_WAIT_SECS)
            booted = any(f.exception() is None for f in done_futs)
        except Exception:  # noqa: BLE001 -- the next request rebuilds the pool lazily
            pass
        finally:
            if lane == _LANE_GUARD:
                self._guard_boot_failed = not booted
            done.set()

    def start_boot_prewarm(self) -> threading.Thread:
        """Warm the guard and dispatch pools on a daemon thread so the first hook request after boot
        meets booted workers instead of paying `_ensure_*_pool` plus a cold worker spawn on its own
        connection thread. Returns at once; the accept loop never waits on it."""
        thread = threading.Thread(target=self._boot_prewarm_run, name="warm-pool-boot-prewarm", daemon=True)
        thread.start()
        threading.Thread(target=self._boot_warm_test_index, name="warm-test-index", daemon=True).start()
        if self.__dict__.get("engine_root") is not None:
            threading.Thread(
                target=_reconcile_open_intents, args=(self.engine_root,), name="warm-intent-reconcile", daemon=True
            ).start()
        return thread

    def _boot_warm_test_index(self) -> None:
        """Build or refresh the persisted reverify test index off the op path, so a review.reverify
        list call finds it hot; one that arrives mid-build waits on this build instead of starting its own."""
        from coordinator_core import quiet_window

        if quiet_window.held("boot test-index warm") is not None:
            self.__dict__["_boot_warm_owed"] = True
            return
        try:
            from coordinator_core.ops.review_tripwires import warm_recent_indexes

            warm_recent_indexes(self.engine_root)
        except Exception:  # noqa: BLE001 -- the op builds the index itself when this fails
            pass

    def _boot_prewarm_run(self) -> None:
        pending = []
        # Mutating submission hooks use the dispatch pool. Start its first worker before
        # waiting on guard preload, so the first submit can reuse a compositor.
        for guard in (False, True):
            try:
                pending.extend(self._prewarm_pool(guard, _BOOT_PREWARM_GUARD_WORKERS))
            except Exception:  # noqa: BLE001 -- a failed pool rebuilds on its next request
                continue
        # A guard question no worker has started runs in this process, first of all while the workers boot;
        # its imports must not be paid then.
        _import_hook_chain()
        concurrent.futures.wait(pending, timeout=_HEAL_PREWARM_WAIT_SECS)
        self._kick_spool_drain_at_warm()

    def _kick_spool_drain_at_warm(self) -> None:
        """Once, when the worker pools finish warming: drain the ask spool of each recoverable repo, so an ask
        spooled while the engine was cold fires now and not on an unrelated later request. Never raises."""
        if self.__dict__.get("_warm_drain_kicked"):
            return
        self._warm_drain_kicked = True
        try:
            from coordinator_core.warm import recovery_roots

            repos = list(self.served_repos())
            if self.__dict__.get("engine_root") is not None and Path(self.engine_root) not in repos:
                repos.append(Path(self.engine_root))
            registered = recovery_roots.registered_roots()
            self._drain_trigger.kick_pending(
                [r for r in repos if recovery_roots.eligible(r, registered) and _idle_workable(r, exclusion_checked=True)]
            )
        except Exception:  # noqa: BLE001 -- warm-up never fails on the kick; the idle tick still drains
            import logging

            logging.getLogger(__name__).warning("warm-up spool drain kick failed", exc_info=True)

    def _admission_gate(self) -> "_AdmissionGate":
        """Per-context heavy slot gate, resized to `_dispatch_pool_size()` on every call."""
        size = _dispatch_pool_size()
        gate = self.__dict__.get("_pool_gate")
        if gate is None:
            gate = self.__dict__.setdefault("_pool_gate", _AdmissionGate(size, _LIGHT_RESERVE_WORKERS))
            _live_heavy_gates.add(gate)
        gate.resize(size)
        return gate

    def _guard_gate(self) -> "_AdmissionGate":
        """Slot gate of the guard pool, sized to its workers with every slot open to hook-class ops.

        TRAP: hooks once queued on the heavy `_admission_gate` under its `size - 1` hook cap, so
        three hooks parked in cold guard workers took the whole cap and 24 more waited out their
        deadline. Raising the pool size or accept-thread count only moves that cliff; bounding the
        hook lane by its own workers, and freeing a slot at the op deadline, removes it."""
        gate = self.__dict__.get("_guard_pool_gate")
        if gate is None:
            workers = _guard_pool_workers()
            gate = self.__dict__.setdefault("_guard_pool_gate", _AdmissionGate(workers, hook_cap=workers))
        return gate

    def _long_op_gate(self) -> "_AdmissionGate":
        """Slot gate of the long-op pool, sized to its workers. A long op waits here when the lane is
        full and never spills into the dispatch pool; it is never paced by a dispatch-pool recycle."""
        gate = self.__dict__.get("_long_op_pool_gate")
        if gate is None:
            gate = self.__dict__.setdefault("_long_op_pool_gate", _AdmissionGate(_long_op_pool_workers()))
        return gate

    def _note_guard_overdue(self, future: "concurrent.futures.Future") -> None:
        """Record a guard future whose caller gave up on it while a worker still holds it."""
        overdue = self.__dict__.setdefault("_guard_overdue", set())
        overdue.add(future)
        future.add_done_callback(overdue.discard)
        if len(overdue) >= _guard_pool_workers():
            try:
                self._start_guard_standby()
            except Exception:  # noqa: BLE001 -- the recycle falls back to a lazily built pool
                pass

    def _guard_overdue_holders(self) -> list:
        """`(op, age_secs)` of every guard future a worker still holds past its caller's deadline."""
        now = time.monotonic()
        tasks = self.__dict__.get("_pool_tasks", {})
        rows = []
        for fut in list(self.__dict__.get("_guard_overdue") or ()):
            entry = tasks.get(fut)
            if entry is not None:
                rows.append((entry[0], max(0.0, now - entry[1])))
        return rows

    def _guard_current_holders(self) -> list:
        """`(op, age_secs)` of every unresolved guard future (running or queued, overdue or not)."""
        now = time.monotonic()
        tasks = self.__dict__.get("_pool_tasks", {})
        rows = []
        for fut in list(self.__dict__.get("_guard_futs") or ()):
            entry = tasks.get(fut)
            if entry is not None and not fut.done():
                rows.append((entry[0], max(0.0, now - entry[1])))
        return rows

    def _guard_idle_cond(self) -> threading.Condition:
        """Guards `_guard_reserved`; notified whenever a guard worker or a reservation is freed."""
        return self.__dict__.setdefault("_guard_idle_condition", threading.Condition())

    def _reserve_idle_guard_worker(self, until: float, lease_secs: float) -> Optional[object]:
        """Reserve one idle guard worker, waiting for it until monotonic `until`; None when that passes first.

        invariant: running ops plus reservations never exceed the workers, so one freed worker goes to one waiter.
        The reservation ends in `_drop_guard_reservation`, or after `lease_secs` when its thread never gets there."""
        cond = self._guard_idle_cond()
        with cond:
            while True:
                now = time.monotonic()
                reserved = {token: end for token, end in self.__dict__.get("_guard_reserved", {}).items() if end > now}
                self._guard_reserved = reserved
                if len(self._guard_current_holders()) + len(reserved) < _guard_pool_workers():
                    token = object()
                    reserved[token] = now + lease_secs
                    return token
                if now >= until:
                    return None
                cond.wait(until - now)

    def _drop_guard_reservation(self, token: Optional[object]) -> None:
        cond = self._guard_idle_cond()
        with cond:
            self.__dict__.get("_guard_reserved", {}).pop(token, None)
            cond.notify_all()

    def _recycle_wedged_guard_pool(self, pool: Any) -> bool:
        """Swap out and terminate `pool` once every guard worker holds an overdue op, so a wedged hook
        lane is replaced instead of timing out every later hook. Not a recycle while the retired
        workers of earlier recycles still live (`_max_retired_workers()`), nor while the booting
        standby (`_start_guard_standby`) is not ready: a cold replacement times out its first hooks
        and recycles again. While the standby boots (bounded by `_HEAL_PREWARM_WAIT_SECS`) a hook is
        refused at once and fails open. True when it recycled."""
        overdue = self.__dict__.get("_guard_overdue")
        if not overdue or len(overdue) < _guard_pool_workers():
            return False
        if self._retired_workers_alive() >= _max_retired_workers():
            return False
        with self._guard_pool_lock:
            if self._guard_pool is not pool:
                return False
            ready = self.__dict__.get("_guard_standby_ready")
            if ready is not None and not ready.is_set():
                return False
            if ready is not None:
                self._guard_pool = self._guard_standby
                self._guard_standby = None
                standby_stop = self.__dict__.pop("_standby_drain_stop", None)
                if standby_stop is not None:
                    old_stop = self.__dict__.get("_guard_telemetry_drain_stop")
                    if old_stop is not None:
                        old_stop.set()
                    self._guard_telemetry_drain_stop = standby_stop
                    self._guard_forward_queue = self._guard_standby_queue
                self._guard_standby_ready = None
            else:
                self._guard_pool = None
            overdue.clear()
        tasks = self.__dict__.setdefault("_pool_tasks", {})
        guard_futs = self.__dict__.get("_guard_futs", set())
        keys = []
        for fut in list(guard_futs):
            row = tasks.pop(fut, None)
            if row is not None and row[2] is not None:
                keys.append(row[2])
        _ack_store.reconcile_restarted(keys)
        stacks = ""
        try:
            if _WORKER_STALL_DIR is None and getattr(self, "_stall_dir", None) is not None:
                # Before the retire: shutdown drops the pool's process table. Bounded by
                # `WORKER_STACK_WAIT_SECS` and cut short once every worker answers.
                stacks = _collect_worker_stacks(self._stall_dir)
        except Exception:  # noqa: BLE001 -- diagnostics never stop a recycle
            pass
        pool_retire.retire_pool(
            pool, grace_secs=_RETIRE_GRACE_SECS, ledger=self.__dict__.setdefault("_retired_procs", [])
        )
        self._write_recycle_line(["guard-pool: every worker held an overdue op"], len(keys), stacks)
        return True

    def _track_pool_task(
        self,
        future: "concurrent.futures.Future",
        op: Optional[str],
        dispatch_key: Optional[str] = None,
        guard: bool = False,
        repo_root: Any = None,
        pool: Any = None,
        long_op: bool = False,
    ) -> None:
        """Record `future` (op, submit time, dispatch key, repo root) until it resolves; feeds
        `_stalled_holders` and `_recycle_stalled_pool`. A `guard` future runs in the guard pool and is
        invisible to both: a stalled heavy op neither counts it as a holder nor recycles it away.
        `pool`, when given, is the executor the future runs on: once that executor is swapped out
        the future holds no slot of the replacement (`_on_live_pool`)."""
        tasks = self.__dict__.setdefault("_pool_tasks", {})
        tasks[future] = (op, time.monotonic(), dispatch_key, repo_root)
        future.add_done_callback(lambda f: tasks.pop(f, None))
        if long_op:
            long_futs = self.__dict__.setdefault("_long_futs", set())
            long_futs.add(future)
            future.add_done_callback(long_futs.discard)
        if pool is not None and not guard and not long_op:
            homes = self.__dict__.setdefault("_task_pools", {})
            homes[future] = pool
            future.add_done_callback(lambda f: homes.pop(f, None))
        if guard:
            guard_futs = self.__dict__.setdefault("_guard_futs", set())
            guard_futs.add(future)
            future.add_done_callback(guard_futs.discard)
            future.add_done_callback(lambda _f: self._drop_guard_reservation(None))

    def _stalled_holders(self) -> list:
        """Ops of unresolved heavy-pool tasks older than `STALL_DUMP_SECS`."""
        return [row[0] for row in self._stalled_rows()]

    def _stalled_rows(self) -> list:
        """`(op, started, repo_root, dispatch_key)` of unresolved heavy-pool tasks older than `STALL_DUMP_SECS`."""
        now = time.monotonic()
        guard_futs = self.__dict__.get("_guard_futs", ())
        long_futs = self.__dict__.get("_long_futs", ())
        return [
            (op, started, root, key)
            for fut, (op, started, key, root) in list(self.__dict__.get("_pool_tasks", {}).items())
            if now - started > STALL_DUMP_SECS
            and fut not in guard_futs
            and fut not in long_futs
            and _ServerContext._on_live_pool(self, fut)
        ]

    def _dispatch_lane_long_op_occupants(self) -> list:
        """`{op, age_secs, dispatch_key, worker_pid}` of every long op holding a dispatch-pool worker
        when every dispatch worker is held; `[]` while a worker is free or no long op holds one. A long op
        reaches the dispatch pool only where no long-op pool applies; the claim table names its worker."""
        now = time.monotonic()
        guard_futs = self.__dict__.get("_guard_futs", ())
        long_futs = self.__dict__.get("_long_futs", ())
        held = [
            (fut, row)
            for fut, row in list(self.__dict__.get("_pool_tasks", {}).items())
            if not fut.done()
            and fut not in guard_futs
            and fut not in long_futs
            and _ServerContext._on_live_pool(self, fut)
        ]
        if len(held) < _dispatch_pool_size():
            return []
        claim_dir = getattr(self, "_claim_dir", None)
        wall = time.time()
        rows = []
        for _fut, (op, started, key, _root) in held:
            if not _is_long_op(op):
                continue
            pid = _claim_worker_pid(_claim_path(claim_dir, key)) if key else None
            age = round(max(0.0, now - started), 1)
            rows.append(
                {
                    "op": op,
                    "key": key,
                    "pid": pid,
                    "since": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(wall - age)),
                    "age_secs": age,
                    "dispatch_key": key,
                    "worker_pid": pid,
                }
            )
        return rows

    def _on_live_pool(self, future: Any) -> bool:
        """False when `future` ran on a heavy pool that has since been swapped out (an overdue-worker
        kill or a recycle): a task abandoned there holds no slot of the replacement, so it is neither
        a saturation holder nor a recycle victim of the live pool. A future with no recorded pool is live."""
        home = self.__dict__.get("_task_pools", {}).get(future)
        return home is None or home is self.__dict__.get("_dispatch_pool")

    def _waits_only_on_capacity(self, phase: str, future: Any, pool: Any, lane: Any) -> bool:
        """True when a request without a worker claim waits only for a free slot: parked at the
        admission gate, or submitted while every worker of its lane's pool holds another task. In
        memory; the holders' stall records are the evidence, so the accept watcher stays quiet."""
        if phase == "gate":
            return True
        if phase != "result" or future is None:
            return False
        guard_futs = self.__dict__.get("_guard_futs", ())
        long_futs = self.__dict__.get("_long_futs", ())
        if lane == _LANE_LONG_OP:
            others = sum(1 for task in list(self.__dict__.get("_pool_tasks", {})) if task is not future and task in long_futs)
            workers = getattr(pool, "_max_workers", None) or _long_op_pool_workers()
            return others >= workers
        guard = lane == _LANE_GUARD
        others = sum(
            1
            for task in list(self.__dict__.get("_pool_tasks", {}))
            if task is not future
            and task not in long_futs
            and (task in guard_futs) == guard
            and _ServerContext._on_live_pool(self, task)
        )
        workers = getattr(pool, "_max_workers", None) or (_guard_pool_workers() if guard else _dispatch_pool_size())
        return others >= workers

    def _hold_hook_for_io_wait(self, future: "concurrent.futures.Future", msg: dict, eff: Any) -> Optional[dict]:
        """A hook-lane op that outran `_HOOK_LANE_BUDGET_SECS` while its repo drive probes slow is
        io-wait, not wedged: wait up to `_HOOK_LANE_IO_HOLD_SECS` more for its own verdict. Returns the
        result, or None (not hook-lane, drive healthy, or still running) so the caller cuts as before.
        A hook op blocked with a healthy drive is never held. Never raises."""
        try:
            if not _is_hook_prefixed(eff):
                return None
            root = _op_repo_root(msg)
            if root is None:
                return None
            cache = self.__dict__.get("_holder_probe_cache")
            if cache is None:
                cache = self.__dict__.setdefault("_holder_probe_cache", _HolderProbeCache())
            if not _is_io_wait(cache.probe_ms(root), _HOOK_LANE_BUDGET_SECS):
                return None
            out = future.result(timeout=_HOOK_LANE_IO_HOLD_SECS)
            _first_pool_answer.set()
            return out
        except concurrent.futures.TimeoutError:
            return None
        except Exception:  # noqa: BLE001 -- a failed hold falls back to the cut
            return None

    def _holder_waits_on_spawn_or_io(self, key: Optional[str]) -> bool:
        """True when the claim `key` names has a `.leg` in child spawn or a `_DRIVE_IO_LEGS` leg. Read
        through a background-refreshed `_HolderProbeCache`; a claimless op or an unread leg is False."""
        claim = _claim_path(getattr(self, "_claim_dir", None), key)
        if claim is None:
            return False
        cache = self.__dict__.get("_holder_leg_cache")
        if cache is None:
            cache = self.__dict__.setdefault("_holder_leg_cache", _HolderProbeCache(_leg_wait_probe))
        return _is_io_wait(cache.probe_ms(claim), 0.0)

    def _classify_stalled_holders(self) -> tuple:
        """`(hung_ops, io_wait_ops)` over the set `_stalled_holders` returns. A holder is io-wait when
        it is younger than `_IO_WAIT_MAX_SECS` and either its repo drive probes slower than
        `_SLOW_DRIVE_PROBE_MS` or its blocked leg sits in child spawn or a drive-I/O leg
        (`_holder_waits_on_spawn_or_io`); else hung. Both reads come from `_HolderProbeCache`s refreshed
        by background threads: the dispatching thread never touches the drive."""
        now = time.monotonic()
        cache = self.__dict__.get("_holder_probe_cache")
        if cache is None:
            cache = self.__dict__.setdefault("_holder_probe_cache", _HolderProbeCache())
        probes: dict = {}
        hung: list = []
        io_wait: list = []
        for op, started, root, dispatch_key in self._stalled_rows():
            if now - started >= _IO_WAIT_MAX_SECS:
                hung.append(op)
                continue
            if _ServerContext._holder_waits_on_spawn_or_io(self, dispatch_key):
                io_wait.append(op)
                continue
            if root is None:
                hung.append(op)
                continue
            key = os.fspath(root)
            if key not in probes:
                probes[key] = cache.probe_ms(root)
            (io_wait if _is_io_wait(probes[key], now - started) else hung).append(op)
        return hung, io_wait

    def _saturation_confirmed(self, saturated: bool) -> bool:
        """True on the `_STALL_RECYCLE_CHECKS`-th consecutive saturated check; any
        unsaturated check resets the count."""
        with self._dispatch_pool_lock:
            if not saturated:
                self.__dict__["_saturated_checks"] = 0
                return False
            count = self.__dict__.get("_saturated_checks", 0) + 1
            self.__dict__["_saturated_checks"] = count
            return count >= _STALL_RECYCLE_CHECKS

    def _hung_past_own_deadline(self, hung: list) -> bool:
        """True when a hung holder has run past its own op's withdrawal deadline."""
        if not hung:
            return False
        hung_ops = set(hung)
        now = time.monotonic()
        return any(
            op in hung_ops and now - started > _withdrawal_deadline_secs(op)
            for op, started, _root, _key in self._stalled_rows()
        )

    def _recycle_stalled_pool(self, stuck_pool: Any, holders: list, spare_unless_all_stalled: bool = False) -> None:
        """Swap out `stuck_pool`, reconcile exactly the dispatch keys tracked on it
        to engine-restarted, then terminate its worker processes. The next
        `_ensure_dispatch_pool` builds the replacement. A no-op if a peer thread
        already swapped the pool. `AckStore.boot_ns` is untouched, so finished keys
        keep their outcomes."""
        with self._dispatch_pool_lock:
            if self._dispatch_pool is not stuck_pool:
                return
            tasks = self.__dict__.setdefault("_pool_tasks", {})
            guard_futs = self.__dict__.get("_guard_futs", ())
            long_futs = self.__dict__.get("_long_futs", ())
            heavy = [
                (fut, row)
                for fut, row in list(tasks.items())
                if fut not in guard_futs
                and fut not in long_futs
                and not fut.done()
                and _ServerContext._on_live_pool(self, fut)
            ]
            size = _dispatch_pool_size()
            if spare_unless_all_stalled or len(holders) >= size:
                # Retiring any worker breaks the executor and kills its neighbours' in-flight
                # (possibly mutating) ops. Spare the whole pool if its saturation sample went stale
                # or any tracked neighbour is inside its own result deadline, on a slow drive, or
                # waiting in spawn / drive I/O: a caller past that deadline abandons its own worker.
                now = time.monotonic()
                cache = self.__dict__.get("_holder_probe_cache")
                if len(heavy) < size or any(
                    now - started <= max(STALL_DUMP_SECS, _POOL_RESULT_DEADLINE_SECS)
                    or (cache is not None and root is not None and now - started < _IO_WAIT_MAX_SECS
                        and _is_io_wait(cache.probe_ms(root), now - started))
                    or (now - started < _IO_WAIT_MAX_SECS
                        and _ServerContext._holder_waits_on_spawn_or_io(self, key))
                    for _, (_, started, key, root) in heavy
                ):
                    self.__dict__["_saturated_checks"] = 0
                    return
                holders = [row[0] for _, row in heavy]
            self._dispatch_pool = None
            self.__dict__["_saturated_checks"] = 0
            keys = [row[2] for _fut, row in heavy if row[2] is not None]
            for fut, _row in heavy:
                tasks.pop(fut, None)
        self._admission_gate().note_recycle()
        _ServerContext._record_recycle_victims(self, heavy)
        _ack_store.reconcile_restarted(keys)
        pool_retire.retire_pool(
            stuck_pool, grace_secs=_RETIRE_GRACE_SECS, ledger=self.__dict__.setdefault("_retired_procs", [])
        )
        self._write_recycle_line(holders, len(keys))

    def _record_recycle_victims(self, victims: list) -> list:
        """Before a recycle or reap kills `victims` (`(future, task row)` pairs): capture each op's
        stall record, name op and record on its ack entry (`warm.request_status`), and remember it per
        future so the waiting caller is answered with a definite failure naming both. Returns the
        victim infos. Never raises; the dump wait is bounded."""
        infos: list = []
        try:
            stall_dir = getattr(self, "_stall_dir", None)
            recycled = self.__dict__.setdefault("_recycled_futs", {})
            stamps = self.__dict__.setdefault("_recycled_at", {})
            now = time.monotonic()
            for stale in [f for f, at in stamps.items() if now - at > _RECYCLED_ENTRY_TTL_SECS]:
                stamps.pop(stale, None)
                recycled.pop(stale, None)
            for fut, row in victims:
                op, _started, key, root = row
                info = {
                    "op": op,
                    "dispatch_key": key,
                    "root": root,
                    "stall_dump": None,
                    "stall_dir": str(stall_dir) if stall_dir else None,
                }
                recycled[fut] = info
                stamps[fut] = now
                infos.append(info)
                if key is not None:
                    _ack_store.note_killed(key, op, info)
            if stall_dir and infos:
                _capture_recycle_stacks(stall_dir, getattr(self, "_claim_dir", None), infos)
        except Exception:  # noqa: BLE001 -- naming the victims never blocks the kill
            pass
        return infos

    def _record_reaped_neighbours(self, futures: list) -> None:
        """`_reap_after_neighbours`'s `on_kill`: the neighbours of an overdue kill still running at reap."""
        tasks = self.__dict__.get("_pool_tasks", {})
        self._record_recycle_victims([(fut, tasks[fut]) for fut in futures if fut in tasks])

    def _take_recycled(self, future: Any) -> Optional[dict]:
        """The info a recycle recorded for `future`, consumed; None when none was recorded."""
        recycled = self.__dict__.get("_recycled_futs")
        if not recycled or future is None:
            return None
        self.__dict__.get("_recycled_at", {}).pop(future, None)
        return recycled.pop(future, None)

    def _terminate_overdue_worker(
        self,
        pool: Any,
        claim: Optional[Path],
        dispatch_key: Optional[str],
        overdue_future: Optional["concurrent.futures.Future"] = None,
    ) -> bool:
        """Terminate the worker holding an op past its result deadline. Its pid is the one
        its claim file records; `pool._processes` maps pid to process. Writes
        a kill fence beside the claim, then `stamp_killing` (the record reads `killed`
        only once the worker is observed dead), then swaps `pool` out under
        `_dispatch_pool_lock` (the executor breaks when a child dies; the next
        `_ensure_dispatch_pool` rebuilds). No join: a survivor must not block the accept
        path. Killing one process of a `ProcessPoolExecutor` fails every other unresolved
        future on it, so while neighbours of `overdue_future` are still unresolved the kill
        waits for them to drain, bounded by `_OVERDUE_REAP_GRACE_SECS`. False
        when no worker is found (nothing is killed and the caller falls back to the
        abandoned path)."""
        try:
            pid = int(claim.read_text(encoding="ascii").strip()) if claim is not None else None
        except (OSError, ValueError):
            pid = None
        proc = (getattr(pool, "_processes", None) or {}).get(pid) if pid is not None else None
        if proc is None:
            return False
        if dispatch_key is not None:
            dispatch_fence.write(claim.parent, dispatch_key)
            # Process.is_alive covers only the worker; a child may still hold the write.
            _ack_store.stamp_killing(dispatch_key, pid, proc.is_alive, writers_ended=_writers_ended_probe(pid))
        self._drop_pool(pool)
        neighbours = _pool_neighbour_futures(pool, overdue_future)
        _reap_after_neighbours(
            pool,
            proc,
            neighbours,
            self.__dict__.setdefault("_retired_procs", []),
            on_kill=self._record_reaped_neighbours,
        )
        return True

    def _park_overdue_worker(
        self,
        pool: Any,
        claim: Optional[Path],
        dispatch_key: Optional[str],
        overdue_future: Optional["concurrent.futures.Future"],
    ) -> bool:
        """Leave an overdue worker running in `pool` and keep `pool` live: its peers share no state
        with it, and a killed worker breaks the whole executor. The caller is answered by its own
        typed timeout; the op's key is withdrawn and fenced (one bounded write) so a worker that wakes
        late refuses to mutate. True only for a real process pool that still has a free worker after
        this one is set aside; a lone or last worker falls to the kill/abandon path. The parked future
        stays tracked, so every worker parked reads as a hung holder and the whole-pool recycle
        remains the last rung. Never raises."""
        try:
            procs = getattr(pool, "_processes", None)
            if overdue_future is None or not isinstance(procs, dict) or self._dispatch_pool is not pool:
                return False
            parked = self.__dict__.setdefault("_parked_futs", set())
            with self._dispatch_pool_lock:
                live = [f for f in parked if not f.done() and _ServerContext._on_live_pool(self, f)]
                if int(getattr(pool, "_max_workers", 0)) - len(live) < 2:
                    return False
                parked.add(overdue_future)
            overdue_future.add_done_callback(parked.discard)
            if dispatch_key is not None:
                if claim is not None:
                    _bounded_fs_step(
                        f"park-fence:{claim.parent}/{dispatch_key}",
                        lambda: dispatch_fence.write(claim.parent, dispatch_key),
                        False,
                    )
                _ack_store.mark_withdrawn(dispatch_key)
            self._retire_held_worker(pool, claim, overdue_future)
            return True
        except Exception:  # noqa: BLE001 -- a failed park falls back to the kill path
            return False

    @staticmethod
    def _claim_pid(claim: Optional[Path]) -> Optional[int]:
        try:
            return int(claim.read_text(encoding="ascii").strip()) if claim is not None else None
        except (OSError, ValueError):
            return None

    def _long_op_kill_target(self, pool: Any, claim: Optional[Path]) -> Optional[tuple]:
        """`(pid, process, descendant_pids)` of the long-op worker the claim names, or None. The claim
        PID alone decides: a missing PID, a claim written before any worker took it (it names this
        process), or a PID outside `pool._processes` targets nothing and logs a typed reason. The
        descendants are those of that worker only, never of a pool peer."""
        pid = _bounded_fs_step(f"long-op-claim:{claim}", lambda: self._claim_pid(claim), None)
        if pid is None:
            print("[warm-server] long-op-kill: no-target reason=claim-pid-absent", file=sys.stderr)
            return None
        if pid == os.getpid():
            print(f"[warm-server] long-op-kill: no-target reason=claim-pre-dispatch pid={pid}", file=sys.stderr)
            return None
        proc = (getattr(pool, "_processes", None) or {}).get(pid)
        if proc is None:
            print(f"[warm-server] long-op-kill: no-target reason=claim-pid-not-member pid={pid}", file=sys.stderr)
            return None
        try:
            import psutil

            children = [child.pid for child in psutil.Process(pid).children(recursive=True)]
        except Exception:  # noqa: BLE001 -- a vanished worker has no subtree to find
            children = []
        return pid, proc, children

    @staticmethod
    def _signal_long_op_tree(pids: list) -> None:
        """Kill exactly `pids` (an owning worker's descendants, and the worker itself when it is
        listed). Never raises."""
        try:
            import psutil
        except Exception:  # noqa: BLE001 -- no psutil: the pool retirement still ends the worker
            return
        for victim in pids:
            try:
                psutil.Process(victim).kill()
            except Exception:  # noqa: BLE001 -- an already-dead process is the goal state
                pass

    def _terminate_long_op_worker(
        self,
        pool: Any,
        claim: Optional[Path],
        dispatch_key: Optional[str],
        overdue_future: Optional["concurrent.futures.Future"],
    ) -> bool:
        """Kill the overdue long-op worker with its own pytest subtree and swap out `pool` (the
        long-op pool) only. Same order as `_terminate_overdue_worker`: kill fence, then
        `stamp_killing`. False, nothing signalled, when `_long_op_kill_target` finds no target."""
        target = self._long_op_kill_target(pool, claim)
        if target is None:
            return False
        pid, proc, children = target
        if dispatch_key is not None and claim is not None:
            dispatch_fence.write(claim.parent, dispatch_key)
            _ack_store.stamp_killing(dispatch_key, pid, proc.is_alive, writers_ended=_writers_ended_probe(pid))
        self._drop_pool(pool)
        neighbours = _pool_neighbour_futures(pool, overdue_future)
        # trap: a dead worker fails every neighbour future on its executor, so with neighbours still
        # running only the subtree is killed now and the pool reap ends the worker once they drain.
        self._signal_long_op_tree(children if neighbours else [*children, pid])
        _reap_after_neighbours(
            pool,
            proc,
            neighbours,
            self.__dict__.setdefault("_retired_procs", []),
            on_kill=self._record_reaped_neighbours,
        )
        return True

    def _retire_held_worker(
        self, pool: Any, claim: Optional[Path], future: Optional["concurrent.futures.Future"]
    ) -> bool:
        """Retire the one worker holding `future` (pid from its claim, read bounded) so its peers keep
        serving and the executor is not broken; its slot is free for a fresh worker. False, nothing
        touched, when the pid is unknown or not a worker of `pool`. Never raises."""
        try:
            if future is None or future.done():
                return False
            pid = _bounded_fs_step(f"retire-claim:{claim}", lambda: self._claim_pid(claim), None)
            if pid is None:
                return False
            return pool_retire.retire_worker(
                pool, pid, future=future, ledger=self.__dict__.setdefault("_retired_procs", [])
            )
        except Exception:  # noqa: BLE001 -- a failed retire leaves the worker parked
            return False

    def replace_held_workers(self) -> bool:
        """`hang_restart.set_worker_replacer`'s callback: retire each live-pool heavy-pool worker whose
        op is stalled past `STALL_DUMP_SECS`, alone. True when at least one was retired. Never raises."""
        retired = False
        try:
            pool = self._dispatch_pool
            if pool is None:
                return False
            guard_futs = self.__dict__.get("_guard_futs", ())
            long_futs = self.__dict__.get("_long_futs", ())
            now = time.monotonic()
            for fut, (_op, started, key, _root) in list(self.__dict__.get("_pool_tasks", {}).items()):
                if now - started <= STALL_DUMP_SECS or fut in guard_futs or fut in long_futs or not fut.running():
                    continue
                if not _ServerContext._on_live_pool(self, fut):
                    continue
                claim = _claim_path(getattr(self, "_claim_dir", None), key)
                retired = self._retire_held_worker(pool, claim, fut) or retired
        except Exception:  # noqa: BLE001 -- a failed replacement leaves the restart gate as it was
            pass
        return retired

    def _terminate_overdue_bounded(
        self,
        pool: Any,
        claim: Optional[Path],
        dispatch_key: Optional[str],
        overdue_future: Optional["concurrent.futures.Future"] = None,
    ) -> bool:
        """`_terminate_overdue_worker` with its claim read, fence and journal writes bounded: a
        filesystem that does not answer reads as no worker found, so the caller takes the abandoned
        path instead of holding its thread. A real process pool with a peer worker still free parks
        the overdue worker instead (`_park_overdue_worker`): its death would break the executor and
        fail every neighbour. A long-op future takes `_terminate_long_op_worker` instead."""
        if (pool is not None and pool is self.__dict__.get("_long_op_pool")) or (
            overdue_future is not None and overdue_future in self.__dict__.get("_long_futs", ())
        ):
            return bool(
                _bounded_fs_step(
                    f"long-op-kill:{claim or dispatch_key or id(overdue_future)}",
                    lambda: self._terminate_long_op_worker(pool, claim, dispatch_key, overdue_future),
                    False,
                )
            )
        if self._park_overdue_worker(pool, claim, dispatch_key, overdue_future):
            return True
        return bool(
            _bounded_fs_step(
                f"overdue-kill:{claim or dispatch_key or id(overdue_future)}",
                lambda: self._terminate_overdue_worker(pool, claim, dispatch_key, overdue_future),
                False,
            )
        )

    def _abandon_stuck_pool(self, pool: Any, overdue_future: Optional["concurrent.futures.Future"]) -> bool:
        """The overdue worker could not be found to kill: swap `pool` out so new dispatches reach a
        fresh pool and the door never blocks behind the parked worker, and retire it only after its
        other futures drain (`_reap_after_neighbours`). Never retires a pool with a live neighbour
        before `_OVERDUE_REAP_GRACE_SECS`. False when a peer already swapped `pool`. Never raises."""
        try:
            if not self._drop_pool(pool):
                return False
            _reap_after_neighbours(
                pool,
                None,
                _pool_neighbour_futures(pool, overdue_future),
                self.__dict__.setdefault("_retired_procs", []),
                on_kill=self._record_reaped_neighbours,
            )
            return True
        except Exception:  # noqa: BLE001 -- the caller's typed timeout is already decided
            return False

    def _retired_workers_alive(self) -> int:
        """Recycled-pool workers still alive. A worker blocked in a kernel call survives
        `terminate()`; recycling again on top of them grows the process count without bound."""
        retired = self.__dict__.setdefault("_retired_procs", [])
        alive = []
        for proc in list(retired):
            try:
                if proc.is_alive():
                    alive.append(proc)
            except Exception:  # noqa: BLE001 -- an unpollable handle is not counted
                pass
        retired[:] = alive
        return len(alive)

    def _write_recycle_line(self, holders: list, key_count: int, stacks: str = "") -> None:
        """One line in the stall dir naming the holders and reconciled key count (then `stacks`, a
        `_collect_worker_stacks` block, when given), queued on the stall writer so the calling thread
        does no filesystem work. Never raises."""
        try:
            stall_dir = getattr(self, "_stall_dir", None)
            if stall_dir is None:
                return
            stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
            stall_writer.submit(
                Path(stall_dir) / f"{stamp}-{os.getpid()}-recycle.txt",
                f"pool recycled: holders={holders} reconciled_keys={key_count}\n{stacks}",
            )
        except Exception:  # noqa: BLE001 -- diagnostics never stop an op
            pass

    def _pool_dispatch(
        self,
        msg: dict,
        *,
        caller: Optional[CallerContext] = None,
        dispatch_key: Optional[str] = None,
    ) -> dict:
        """`_pool_dispatch_untimed` plus one `telemetry.record_request` row
        (op, session, enqueue/start/end, busy workers). The row is recorded in
        memory only; `_idle_tick` and the accept stall watcher flush it."""
        stamp = getattr(_REQUEST_STAMP, "value", None)
        start_ts = stamp[1] if stamp is not None else time.time()
        pending = getattr(_REQUEST_ROW, "value", None)
        response: Optional[dict] = None
        row_fields: dict = {}
        try:
            response = _settle_unjudged(
                msg, self._pool_dispatch_untimed(msg, caller=caller, dispatch_key=dispatch_key), caller, dispatch_key
            )
            _name_stall_dir(response, getattr(self, "_stall_dir", None))
            if isinstance(response, dict):
                _fwd = response.pop(_ROW_FIELDS_KEY, None)
                if isinstance(_fwd, dict):
                    row_fields = _fwd
            return response
        finally:
            try:
                outcome = "error" if isinstance(response, dict) and "error" in response else "ok"
                session = caller.session_id if caller is not None else None
                resolved = _effective_method(msg)
                if pending is not None:
                    pending.update(
                        op=resolved,
                        wrapper=msg.get("method") if resolved != msg.get("method") else None,
                        session=session,
                        outcome=outcome,
                        dispatch_key=dispatch_key,
                        slow_phase=row_fields.get("slow_phase"),
                        spans=row_fields.get("spans"),
                        **({"cpu_ms": row_fields["cpu_ms"]} if "cpu_ms" in row_fields else {}),
                        **_drive_fault_row(response),
                    )
                else:
                    telemetry.record_request(
                        op=resolved,
                        session=session,
                        enqueue_ts=stamp[0] if stamp is not None else None,
                        start_ts=start_ts,
                        end_ts=time.time(),
                        busy_workers=stamp[2] if stamp is not None else None,
                        outcome=outcome,
                        pid=os.getpid(),
                        dispatch_key=dispatch_key,
                        slow_phase=row_fields.get("slow_phase"),
                        spans=row_fields.get("spans"),
                        cpu_ms=row_fields.get("cpu_ms"),
                        **_drive_fault_row(response),
                    )
            except Exception:  # noqa: BLE001 -- telemetry never fails a caller
                pass

    def _pool_dispatch_untimed(
        self,
        msg: dict,
        *,
        caller: Optional[CallerContext] = None,
        dispatch_key: Optional[str] = None,
        _healed_retry: bool = False,
        _budget_secs: Optional[float] = None,
    ) -> dict:
        """The `dispatch=` callable a real accept-loop worker thread
        (`_worker_loop`) hands to `_handle_connection` -- submits the call
        to `DISPATCH_PROCESS_POOL_SIZE` worker PROCESSES and blocks this
        connection's own thread for the result, exactly where `_run_dispatch`
        used to run dispatch in-process. See `DISPATCH_PROCESS_POOL_SIZE`'s
        own comment for why this is the fix C1's Arm A evidence names: GIL
        contention inside `dispatch_message` cannot be removed by any
        in-process threading restructure, only by moving the CPU-bound work
        off this process's interpreter lock entirely.

        `dispatch_key`, when given (a key `_serve_line` already admitted),
        gets a SECOND done-callback (`_stamp_pool_future_async`) that stamps the
        outcome once the future actually resolves -- covering completion
        this connection thread's own blocking wait may have already timed
        out on. `admit` runs in `_serve_line` before this method is ever
        called; this method only stamps.
        """
        _disarm_accept = lambda: None  # noqa: E731
        future = None
        _saturation_queue = None
        _ticket: Optional[tuple] = None
        _judging = False
        try:
            _eff = _effective_method(msg)
            _entered = time.monotonic()
            _guard_class = _guard_pool_applies(self.__dict__) and (_is_hook_lane(_eff) or _is_light_mutating(_eff))
            _long_class = not _guard_class and _long_op_pool_applies(self.__dict__) and _is_long_op(_eff)
            _lane = _LANE_GUARD if _guard_class else _LANE_LONG_OP if _long_class else _LANE_DISPATCH
            _drive_root = None if _guard_class else _op_repo_root(msg)
            _fault = _drive_verdict(_drive_root)
            if _fault is not None:
                if dispatch_key is not None:
                    _ack_store.stamp(dispatch_key, dispatch_ack.OUTCOME_NOT_DISPATCHED)
                return _drive_fault_envelope(msg, _fault, started=False)
            if _long_class:
                pool = self._ensure_long_op_pool()
            elif _guard_class:
                try:
                    pool = self._ensure_guard_pool()
                    _swapped = self._recycle_wedged_guard_pool(pool)
                    if _swapped:
                        pool = self._ensure_guard_pool()
                except Exception:  # noqa: BLE001 -- no pool to be had: the question still gets its answer
                    self._guard_boot_failed = True
                    if not _is_hook_prefixed(_eff):
                        raise
                    return self._answer_for_held_pool(msg, caller, dispatch_key, _healed_retry, [], over_cap=False)
                if _swapped:
                    pass
                elif len(self.__dict__.get("_guard_overdue") or ()) >= _guard_pool_workers():
                    # Every guard worker holds an overdue op and no recycle is allowed: a submit
                    # would only queue behind them, so answer now. A light-mutating op is no guard, so
                    # it gets the refusal.
                    if _is_hook_prefixed(_eff):
                        return self._answer_for_held_pool(
                            msg, caller, dispatch_key, _healed_retry, self._guard_overdue_holders(), over_cap=False
                        )
                    if dispatch_key is not None:
                        _ack_store.stamp(dispatch_key, dispatch_ack.OUTCOME_NOT_DISPATCHED)
                    return _pool_not_started_envelope(
                        msg, {"pool_size": _guard_pool_workers(), "outstanding": self._pool_outstanding()}
                    )
                elif _is_hook_prefixed(_eff) and (
                    sum(1 for op, _age in self._guard_overdue_holders() if op == _eff) >= _guard_held_per_op_cap()
                ):
                    return self._answer_for_held_pool(
                        msg, caller, dispatch_key, _healed_retry, self._guard_overdue_holders(), over_cap=True
                    )
            else:
                pool = self._ensure_dispatch_pool()
                if _is_commit_class(_eff):
                    _occupants = self._dispatch_lane_long_op_occupants()
                    if _occupants:
                        if dispatch_key is not None:
                            _ack_store.stamp(dispatch_key, dispatch_ack.OUTCOME_NOT_DISPATCHED)
                        return _lane_busy_envelope(msg, _occupants)
                hung, io_wait = self._classify_stalled_holders()
                holders = hung + io_wait
                _heavy_size = _dispatch_pool_size()
                saturated = len(holders) >= _heavy_size
                _overdue_only = len(hung) < max(_SATURATION_MIN_HOLDERS, _heavy_size) and self._hung_past_own_deadline(hung)
                recyclable = len(hung) >= max(_SATURATION_MIN_HOLDERS, _heavy_size) or _overdue_only
                if self._saturation_confirmed(recyclable) and self._retired_workers_alive() < _max_retired_workers():
                    if _overdue_only:
                        self._recycle_stalled_pool(pool, hung, spare_unless_all_stalled=True)
                    else:
                        self._recycle_stalled_pool(pool, hung)
                    pool = self._ensure_dispatch_pool()
                    _recycled = True
                else:
                    _recycled = False
                if saturated and not (
                    _is_hook_lane(_eff) or _is_light_mutating(_eff) or _eff in _QUEUES_ON_SATURATION_OPS
                ):
                    if not _recycled and len(holders) >= _SATURATION_MIN_HOLDERS and not _op_may_mutate(_eff):
                        return _pool_saturated_envelope(
                            msg, holders, getattr(self, "_worker_stderr_dir", None), hung=hung, io_wait=io_wait
                        )
                    _saturation_queue = (holders, hung, io_wait)
            claim = (
                None
                if _is_claimless(_eff)
                else _claim_path(getattr(self, "_claim_dir", None), dispatch_key)
            )
            _phase = ["gate"]
            _method = msg.get("method")
            _deadline = _withdrawal_deadline_secs(_method, msg)
            if _guard_class and isinstance(_eff, str) and _eff.startswith(_HOOK_LANE_PREFIXES):
                _deadline = min(_deadline, _hook_lane_budget_secs(_eff))
            _hook_secs = _hook_originated_budget_secs(msg, _eff)
            if _hook_secs is not None:
                _deadline = min(_deadline, _hook_secs)
            if _budget_secs is not None:
                _deadline = min(_deadline, _budget_secs)
            _queued_secs = _connection_queue_wait_secs(getattr(_REQUEST_STAMP, "value", None))
            _deadline = max(0.0, _deadline - _queued_secs)
            if _queued_secs > 0.0 and _deadline <= 0.0:
                # The caller's whole budget went on the connection queue: a determinate busy
                # reply now, never a fresh budget that ends after the caller gave up (-32004).
                if _guard_class and _is_hook_prefixed(_eff):
                    return self._answer_for_held_pool(
                        msg, caller, dispatch_key, _healed_retry, self._guard_overdue_holders(), over_cap=False,
                        waited_secs=_queued_secs,
                    )
                if dispatch_key is not None:
                    _ack_store.stamp(dispatch_key, dispatch_ack.OUTCOME_NOT_DISPATCHED)
                return _pool_not_started_envelope(
                    msg, {"pool_size": _dispatch_pool_size(), "outstanding": self._pool_outstanding()}
                )
            _arm_secs = _stall_arm_secs(_deadline)
            _disarm_accept = _arm_accept_stall(
                getattr(self, "_stall_dir", None),
                _arm_secs,
                claim,
                dispatch_key if _is_safe_dispatch_key(dispatch_key) else None,
                _phase,
                _op_repo_root(msg),
                getattr(self, "engine_root", None),
                capacity_wait=lambda: self._waits_only_on_capacity(_phase[0], future, pool, _lane),
                question=lambda: _is_reaskable_guard(msg, _eff, False),
            )
            gate = self._long_op_gate() if _long_class else self._guard_gate() if _guard_class else self._admission_gate()
            _resolved = _eff
            _hook = _is_hook_lane(_resolved)
            _light = _is_light_mutating(_resolved)
            _slot_lock = threading.Lock()
            _slot_held = [True]
            _slot_lease: list = [None]
            _reservation = None
            _caller_left = False

            def _release_slot() -> None:
                with _slot_lock:
                    if not _slot_held[0]:
                        return
                    _slot_held[0] = False
                if _slot_lease[0] is None:
                    gate.release(_hook, _light)
                else:
                    gate.drop_lease(_slot_lease[0])

            if dispatch_key is not None:
                _ack_store.mark_queued(dispatch_key)
            _gate_timeout = _deadline if _saturation_queue is None else min(_deadline, _SATURATION_QUEUE_SECS)
            if _guard_class and _is_hook_prefixed(_eff):
                _gate_timeout = min(_gate_timeout, max(0.0, _GUARD_HOOK_SLOT_WAIT_SECS - _queued_secs))
            _gate_began = time.monotonic()
            _gate_wait = gate.acquire(_op_may_mutate(_resolved), _gate_timeout, _hook, _light)
            if _gate_wait is not None:
                # A thread parked past its own deadline (a blocked journal write) never reaches a
                # release below; the lease lets the next waiter reclaim the slot.
                _lease_secs = max(0.0, _deadline - _gate_wait) + _SLOT_LEASE_GRACE_SECS
                _slot_lease[0] = gate.hold(_lease_secs, _hook, _light)
                if _guard_class and _is_hook_prefixed(_eff):
                    # trap: a free gate slot does not prove an idle worker; the lease frees it at the op
                    # deadline while the worker may still run the overdue op.
                    _reservation = self._reserve_idle_guard_worker(_gate_began + _gate_timeout, _lease_secs)
                    _gate_wait = time.monotonic() - _gate_began
                    _caller_left = (
                        _reservation is not None
                        and _gate_wait >= _CALLER_PROBE_MIN_WAIT_SECS
                        and _caller_gone(getattr(_REQUEST_IO, "value", None))
                    )
                    if _reservation is None or _caller_left:
                        self._drop_guard_reservation(_reservation)
                        _release_slot()
                        _gate_wait = None
            if _gate_wait is not None and dispatch_key is not None:
                _ack_store.mark_dispatched(dispatch_key)
            if _gate_wait is None:
                if _guard_class and _is_hook_prefixed(_eff):
                    return self._answer_for_held_pool(
                        msg, caller, dispatch_key, _healed_retry,
                        self._guard_current_holders() or self._guard_overdue_holders(), over_cap=False,
                        waited_secs=_queued_secs + time.monotonic() - _gate_began, caller_left=_caller_left,
                    )
                if dispatch_key is not None:
                    _ack_store.stamp(dispatch_key, dispatch_ack.OUTCOME_NOT_DISPATCHED)
                if _saturation_queue is not None:
                    _q_holders, _q_hung, _q_io = _saturation_queue
                    return _pool_saturated_envelope(
                        msg, _q_holders, getattr(self, "_worker_stderr_dir", None), hung=_q_hung, io_wait=_q_io
                    )
                return _pool_not_started_envelope(
                    msg,
                    {
                        "pool_size": _dispatch_pool_size(),
                        "outstanding": self._pool_outstanding(),
                    },
                )
            _foreign_slot = None
            if _eff == "hooks.foreign_hook":
                slots = self.__dict__.setdefault(
                    "_foreign_hook_slots", threading.BoundedSemaphore(_foreign_hook_cap())
                )
                if not slots.acquire(blocking=False):
                    self._drop_guard_reservation(_reservation)
                    _release_slot()
                    if dispatch_key is not None:
                        _ack_store.stamp(dispatch_key, dispatch_ack.OUTCOME_NOT_DISPATCHED)
                    return _guard_held_verdict(msg, [], over_cap=True)
                _foreign_slot = slots
            if claim is not None and _op_may_mutate(_eff):
                _record_pool_intent(
                    getattr(self, "_claim_dir", None), dispatch_key, _eff, _op_repo_root(msg), msg, caller
                )
            if _guard_class and self._guard_pool_healing() and _is_reaskable_guard(msg, _eff, False):
                # A replacement worker still starting can outlast the hook budget, and the timeout
                # envelope lets the command through.
                try:
                    if _healed_retry:
                        return _ask_cold(msg, "its worker was lost and so was the next pool", dispatch_key)
                    return self._answer_question_here(msg, caller, dispatch_key)
                finally:
                    self._drop_guard_reservation(_reservation)
                    _release_slot()
            _phase[0] = "submit"
            _t_submit = time.time()
            _stamp = time.monotonic()
            _wait_left = max(0.0, _deadline - _gate_wait)
            _ml_secs = _machine_local_read_deadline(msg)
            if _ml_secs is not None:
                _wait_left = min(_wait_left, _ml_secs)
            _stamped_msg = {**msg, _SUBMIT_STAMP_KEY: _stamp}
            _enqueue_mono = _enqueue_monotonic(getattr(_REQUEST_STAMP, "value", None))
            if _enqueue_mono is not None:
                _stamped_msg[_ENQUEUE_STAMP_KEY] = _enqueue_mono
            if _guard_class and _is_hook_prefixed(_eff) and _eff != "hooks.foreign_hook" and not _healed_retry:
                _ticket = _stamped_msg[_START_PLACE_KEY] = self._guard_start_marks().take_ticket()
            _submit_args: tuple = (
                (_stamped_msg, caller)
                if claim is None
                else (_stamped_msg, caller, dispatch_key, str(claim.parent), _arm_secs)
            )
            try:
                try:
                    try:
                        future = pool.submit(_pool_dispatch_worker, *_submit_args)
                    except OSError as exc:
                        if not _guard_class:
                            raise
                        raise BrokenProcessPool(f"no guard worker could start: {exc}") from exc
                    except RuntimeError as exc:
                        # A concurrent recycle shut `pool` down, or a worker of it died, before this request
                        # reached it: nothing ran, so submit once to the live replacement, for any op.
                        if isinstance(exc, BrokenProcessPool):
                            if _is_reaskable_guard(msg, _eff, False):
                                raise  # answered below in this process, not behind a cold worker start
                            if self._drop_pool(pool):
                                self._heal_lost_pool(pool, _lane)
                                _start_postmortem(self, pool)
                        try:
                            pool = (
                                self._ensure_long_op_pool()
                                if _long_class
                                else self._ensure_guard_pool() if _guard_class else self._ensure_dispatch_pool()
                            )
                            future = pool.submit(_pool_dispatch_worker, *_submit_args)
                        except BrokenProcessPool:
                            raise
                        except Exception as _replacement_exc:
                            if _long_class and isinstance(_replacement_exc, (FileNotFoundError, ConnectionRefusedError)):
                                raise  # the forkserver socket is gone: rebuilt below
                            raise exc  # no replacement could take it: answered as what the first submit met
                except (FileNotFoundError, ConnectionRefusedError) as _spawn_exc:
                    if not _long_class:
                        raise
                    # trap: submit queues its item before the worker spawn that failed; the rebuild cancels it.
                    _dead_path = forkserver_health.forkserver_socket_path() or _spawn_exc.filename
                    pool = self._rebuild_long_op_pool(pool)
                    try:
                        future = pool.submit(_pool_dispatch_worker, *_submit_args)
                    except (FileNotFoundError, ConnectionRefusedError) as _again:
                        raise forkserver_health.ForkserverSocketMissing(
                            _dead_path or getattr(_again, "filename", None) or "<unknown forkserver socket>"
                        ) from _again
                # A submit that starts the pool's processes takes as long as they take to spawn.
                _wait_left = max(0.0, _wait_left - (time.monotonic() - _stamp))
            except BaseException:
                if _ticket is not None:
                    self._guard_start_marks().release(_ticket)
                self._drop_guard_reservation(_reservation)
                _release_slot()
                if _foreign_slot is not None:
                    _foreign_slot.release()
                raise
            future.add_done_callback(lambda _f: _release_slot())
            if _foreign_slot is not None:
                future.add_done_callback(lambda _f: _foreign_slot.release())
            if _long_class:
                self._track_pool_task(
                    future, msg.get("method"), dispatch_key, repo_root=_stall_probe_root(msg)[0], pool=pool, long_op=True
                )
            elif _guard_class:
                self._track_pool_task(future, _eff, dispatch_key, guard=True, repo_root=_drive_root)
                self._drop_guard_reservation(_reservation)
            else:
                # The holder's root must match the stall record's probe root, or an op naming its
                # repo only in the envelope classifies hung on a slow drive and recycles the pool.
                self._track_pool_task(
                    future, msg.get("method"), dispatch_key, repo_root=_stall_probe_root(msg)[0], pool=pool
                )
            self._pool_outstanding.enter()
            future.add_done_callback(lambda _f: self._pool_outstanding.exit())
            if dispatch_key is not None:
                # While this thread waits, a hook frame's worker loss is its to stamp: the first terminal
                # stamp wins, so a `worker-lost` from the callback would drop the second ask's result.
                future._loss_held = _is_hook_prefixed(_eff)
                future.add_done_callback(lambda _f: _stamp_pool_future_async(dispatch_key, _f))
                if claim is not None:
                    _ack_store.bind_worker(dispatch_key, _worker_locator(claim, pool))
            _phase[0] = "result"
            if _ticket is not None:
                _began = time.monotonic()
                concurrent.futures.wait([future], timeout=min(_UNSTARTED_SECS, _wait_left / 4))
                _marks = self._guard_start_marks()
                _withdrawn = not future.done() and _is_reaskable_guard(msg, _eff, True) and _marks.withdraw(_ticket)
                _judging = _marks.started(_ticket)
                _marks.release(_ticket)
                if _withdrawn:
                    # Its worker is still starting, or busy with another: the timeout envelope would let the
                    # command through. The task stays tracked until a worker drops it.
                    future._answered_here = True
                    _release_slot()
                    future.cancel()
                    _left = _wait_left - (time.monotonic() - _began) - _HOOK_CHAIN_MARGIN_SECS
                    return self._answer_for_held_pool(
                        msg, caller, dispatch_key, False, self._guard_current_holders(), over_cap=False,
                        waited_secs=_queued_secs + time.monotonic() - _gate_began, secs=max(0.0, _left),
                    )
                _wait_left = max(0.0, _wait_left - (time.monotonic() - _began))
            try:
                out = _await_pool_result(future, _wait_left, _drive_root, count_progress=not (_guard_class or _long_class))
                if _guard_class:
                    self._guard_boot_failed = False  # a guard worker answered
                _offload_fs(_release_claim, claim)
                return out
            except _DriveFault as fault:
                # The worker is left parked, never terminated: killing one pool process breaks the
                # whole pool and fails every neighbour, and a process blocked on a dead drive
                # survives terminate() anyway. New ops on this drive are refused at admission.
                _release_slot()
                _release_loss_hold(future, dispatch_key)
                withdrawn = _withdraw_unstarted(future, claim)
                future.add_done_callback(lambda _f: _offload_fs(_release_claim, claim))
                if dispatch_key is not None:
                    if withdrawn:
                        _ack_store.stamp(dispatch_key, dispatch_ack.OUTCOME_NOT_DISPATCHED)
                    else:
                        _ack_store.mark_withdrawn(dispatch_key)
                _release_slot()
                return _with_reconcile_route(
                    _drive_fault_envelope(msg, fault.verdict, started=not withdrawn), dispatch_key
                )
            except concurrent.futures.TimeoutError:
                if _guard_class:
                    _held = self._hold_hook_for_io_wait(future, msg, _eff)
                    if _held is not None:
                        _release_slot()
                        return _held
                # The caller's budget is spent: the slot frees before any filesystem step below, so
                # a blocked claim create or kill write never holds it.
                _release_slot()
                _release_loss_hold(future, dispatch_key)
                if _guard_class:
                    # A guard op is claimless, so nothing below kills its worker; the worker is
                    # tracked as overdue.
                    if not future.cancel():
                        self._note_guard_overdue(future)
                # NEGATIVE SPEC: CANCEL FIRST. `Future.cancel()` succeeds only
                # on a task no worker has picked up, so a successful cancel
                # proves the op never ran. It cannot be trusted alone:
                # CPython marks a call-queue item running before any worker
                # takes it, so a queued request fails cancel(). The claim
                # file decides: winning the O_EXCL create here withdraws the
                # request, and the worker that later dequeues it finds the
                # claim taken and runs nothing.
                # The claim is released only AFTER this decision (never from the
                # stamp callback): a file unlinked by an op that just finished
                # would let this create succeed and misreport a landed op as
                # never run.
                withdrawn = _withdraw_unstarted(future, claim)
                future.add_done_callback(lambda _f: _offload_fs(_release_claim, claim))
                if withdrawn:
                    if dispatch_key is not None:
                        _ack_store.stamp(dispatch_key, dispatch_ack.OUTCOME_NOT_DISPATCHED)
                    if _guard_class and _is_hook_prefixed(_eff):
                        # A -32603 refusal would read to the door as an engine failure.
                        return self._answer_for_held_pool(
                            msg, caller, dispatch_key, _healed_retry,
                            self._guard_current_holders() or self._guard_overdue_holders(), over_cap=False,
                            waited_secs=_queued_secs + time.monotonic() - _gate_began,
                        )
                    return _pool_not_started_envelope(
                        msg,
                        {
                            "pool_size": _dispatch_pool_size(),
                            "outstanding": self._pool_outstanding(),
                        },
                    )
                if _ml_secs is not None:
                    # A started machine-local read never mutates: the typed timeout is a
                    # RESULT the door relays, never the -32004 that surfaces as exit 1.
                    if not self._terminate_overdue_bounded(pool, claim, dispatch_key, future):
                        if dispatch_key is not None:
                            _ack_store.mark_withdrawn(dispatch_key)
                        if not _guard_class and not _long_class:
                            self._abandon_stuck_pool(pool, future)
                    _release_slot()
                    self._take_recycled(future)
                    return _machine_local_timeout_response(msg, _ml_secs)
                if _hook_secs is not None and not _op_may_mutate(_eff):
                    # A started read-only hook op never mutates: only the overdue worker is
                    # replaced, and the typed result is a verdict the door relays, never -32004.
                    if not self._terminate_overdue_bounded(pool, claim, dispatch_key, future):
                        if dispatch_key is not None:
                            _ack_store.mark_withdrawn(dispatch_key)
                        if not _guard_class and not _long_class:
                            self._abandon_stuck_pool(pool, future)
                    _release_slot()
                    self._take_recycled(future)
                    return _hook_timeout_response(msg, _hook_secs)
                # The task STARTED and is still running: genuinely
                # indeterminate. `ipc._timeout_error_envelope` classifies via
                # the same fail-closed `_op_may_mutate` the BrokenProcessPool
                # branch below uses, so this does not duplicate that predicate.
                #
                # The worker is TERMINATED (`_terminate_overdue_worker`) once the
                # diagnosis below is read: an abandoned worker keeps scanning the
                # shared drive and piles up (2026-11-04 11:24Z). The op may have
                # half-applied, which is why the reply stays indeterminate and the
                # stamp reads `killed`: reconcile against real state.
                envelope = _timeout_error_envelope(
                    msg.get("method"),
                    _hook_secs if _hook_secs is not None else _POOL_RESULT_DEADLINE_SECS,
                    msg.get("id"),
                    dispatch_key=dispatch_key,
                )
                data = (envelope.get("error") or {}).get("data")
                if isinstance(data, dict) and dispatch_ack.abandon_import_phase(
                    dispatch_ack.journal_dir_beside(getattr(self, "_claim_dir", None)), dispatch_key
                ):
                    data["retry_safe"] = True
                    data["import_phase"] = True
                if isinstance(data, dict) and isinstance(data.get("diagnosis"), dict):
                    data["diagnosis"].update(
                        _running_phase_diagnosis(
                            claim,
                            getattr(self, "_worker_stderr_dir", None),
                            getattr(self, "_stall_dir", None),
                        )
                    )
                    _record_pool_timeout(msg, _t_submit, data["diagnosis"])
                    dump_note = _ensure_overdue_stall_dump(
                        data["diagnosis"],
                        getattr(self, "_stall_dir", None),
                        dispatch_key,
                        time.time() - _t_submit,
                        _op_repo_root(msg),
                        hang_restart.GUARD_QUESTION_CLASS if _is_reaskable_guard(msg, _eff, False) else None,
                    )
                else:
                    dump_note = "No stall dump written: no diagnosis block."
                if not self._terminate_overdue_bounded(pool, claim, dispatch_key, future):
                    if dispatch_key is not None:
                        _ack_store.mark_withdrawn(dispatch_key)
                    if not _guard_class and not _long_class:
                        self._abandon_stuck_pool(pool, future)
                # The caller has its answer: the slot frees now, not when a worker blocked in the
                # kernel (a create or read that survives terminate) finally returns.
                _release_slot()
                # The caller is answered here, so a victim record the kill just made for this
                # future has no waiter left to consume it.
                self._take_recycled(future)
                error = envelope.get("error")
                if isinstance(error, dict):
                    if isinstance(data, dict) and isinstance(data.get("diagnosis"), dict):
                        error["message"] = f"{error.get('message', '')} {dump_note}".strip()
                    if not isinstance(error.get("data"), dict):
                        error["data"] = {}
                    _name_stall_dump(error["data"], dump_note)
                return _with_reconcile_route(envelope, dispatch_key)
        except concurrent.futures.CancelledError:
            # Shutdown cancelled this still-queued future (`_ctx_shutdown`): no worker ran it, so the
            # determinate not-started reply is the truthful answer, never a transport cut.
            _offload_fs(_release_claim, claim)
            if dispatch_key is not None:
                _ack_store.stamp(dispatch_key, dispatch_ack.OUTCOME_NOT_DISPATCHED)
            return _pool_not_started_envelope(
                msg,
                {
                    "pool_size": _dispatch_pool_size(),
                    "outstanding": self._pool_outstanding(),
                },
            )
        except BrokenProcessPool:
            # A ProcessPoolExecutor whose worker died is broken PERMANENTLY --
            # every later submit() on that instance raises, so without this
            # the first dead worker fails every request the server ever
            # receives for its whole idle life. Drop the corpse so the next
            # request rebuilds a fresh pool.
            # Identity-checked: a straggler of a pool already replaced (an
            # overdue-worker kill) must not drop the successor.
            recycled = self._take_recycled(future)
            if recycled is not None:
                _release_loss_hold(future, dispatch_key)
                return {
                    **_with_reconcile_route(
                        _pool_recycled_envelope(msg, recycled, getattr(self, "_stall_dir", None)), dispatch_key
                    ),
                    _NO_VERDICT_KEY: "worker-lost",
                }
            broken = pool
            healed = self._heal_lost_pool(broken, _lane) if self._drop_pool(pool) else None

            # The door lets a command through on the indeterminate envelope, so a PreToolUse question
            # never gets it, whatever its op's class.
            if _is_reaskable_guard(msg, _eff, future is not None):
                _lost_at = time.monotonic()
                _postmortem = _start_postmortem(self, broken)
                if future is None and not _healed_retry:
                    return self._answer_question_here(msg, caller, dispatch_key)
                # It may be what ended the worker; run in this process it would end the engine. A fresh
                # worker gets it once, because the cold run seldom fits the door's limit on a busy box.
                if not _healed_retry:
                    healed = healed or self._heal_lost_pool(broken, _lane)
                    _left = _hook_lane_budget_secs(_eff) - _queued_secs - (time.monotonic() - _entered)
                    if healed is not None and healed.wait(max(0.0, _left - _FRESH_WORKER_RUN_SECS)):
                        _again = self._pool_dispatch_untimed(
                            msg, caller=caller, dispatch_key=dispatch_key, _healed_retry=True,
                            _budget_secs=max(_FRESH_WORKER_RUN_SECS, _left - (time.monotonic() - _lost_at)),
                        )
                        if _judging and isinstance(_again, dict) and _again.get(_NO_VERDICT_KEY) == "late":
                            _ends = _entered + _hook_lane_budget_secs(_eff) - _queued_secs
                            _again[_NO_VERDICT_KEY] = _why_worker_was_lost(
                                _postmortem, _lost_cause_wait_secs(msg, _ends)
                            )
                        return _again
                return _ask_cold(msg, "the worker died answering it", dispatch_key)
            _release_loss_hold(future, dispatch_key)
            diagnosis = _postmortem_lost_pool(self, broken)

            # A dead worker's `future.result()` raises BrokenProcessPool for
            # its OWN future too, not only for later submissions -- a worker
            # that crashed mid-dispatch may have already PERFORMED the op
            # (mutation included) before dying with the result unsent. For a
            # COMPUTE_ONLY op that ambiguity is free to resolve by re-running:
            # degrading to the pre-C6 GIL-bound path costs latency under
            # concurrency and nothing else (C1's measurement is why the pool
            # exists, not a reason to prefer a failed dispatch over a slow
            # one). For a MUTATING op it is not free -- re-running here would
            # be the server unilaterally re-executing a possibly-already-done
            # mutation, the exact double-execution class this module's own
            # per-request-state docstring and `warm.client`'s delivered-then-
            # ambiguous ladder both exist to prevent (a `git commit` that ran
            # twice under two Commit-Tokens, 2026-08-19). Return the honest
            # refusal instead; `warm.client`'s pass-through surfaces it to the
            # caller unchanged, same as a client-detected indeterminate case.
            if _op_may_mutate(_eff):
                if dispatch_key is not None:
                    _ack_store.stamp(dispatch_key, dispatch_ack.OUTCOME_WORKER_LOST)
                return _with_reconcile_route(
                    _pool_broken_indeterminate_envelope(msg, diagnosis), dispatch_key
                )
            # A worker death with no side effect to double (COMPUTE_ONLY, no dispatch key) retries
            # once on the prewarmed replacement before the GIL-bound in-process run below, which
            # under a burst of queued frames stalls every door past its read deadline.
            if healed is None:
                healed = self._heal_lost_pool(broken, _lane)  # another request already dropped `broken`
            if (
                healed is not None
                and dispatch_key is None
                and not _healed_retry
                and healed.wait(_HEAL_RETRY_WAIT_SECS)
            ):
                return self._pool_dispatch_untimed(msg, caller=caller, _healed_retry=True)
            if _long_class:
                # trap: the in-process fallback below would run the pytest subprocess on the accept thread.
                return _with_reconcile_route(_pool_broken_indeterminate_envelope(msg, diagnosis), dispatch_key)
            if healed is not None:
                # Nothing it did needs undoing, and in this process it would overlap guard answers.
                return _ask_cold(msg, "its worker was lost and no replacement was ready", dispatch_key)
            # `isolated=False`, explicitly: this fallback runs the op IN
            # THIS process, on this connection's own accept-thread -- the
            # exact threaded, unisolated shape the spike measured 8/8
            # contaminated (C3's own body) -- so it must take no `os.environ`
            # borrow, only the thread-safe ContextVar bind. `dispatch_key` is
            # never non-None here in practice: only a MUTATING method is ever
            # admitted (§ below), and this branch runs only for a
            # COMPUTE_ONLY one -- passed through anyway so this fallback's
            # own behaviour matches `_run_dispatch`'s general contract, and
            # existing callers of `_run_dispatch` predating this contract
            # never expect the kwarg at all.
            if dispatch_key is not None:
                return _run_dispatch(msg, caller=caller, isolated=False, dispatch_key=dispatch_key)
            return _run_dispatch(msg, caller=caller, isolated=False)
        finally:
            _disarm_accept()

    def _ctx_shutdown(self) -> None:
        self._idle_watchdog_stop.set()
        self.telemetry.flush(engine_root=self.engine_root)
        # Ownership-checked: a superseded generation reaching this point
        # is exiting while its SUCCESSOR owns the clone's single
        # breadcrumb, and an unconditional unlink would delete the live
        # successor's entry. See `breadcrumb.unlink_breadcrumb`.
        breadcrumb.unlink_breadcrumb(self.engine_root, owner_pid=os.getpid())
        # POSIX only. `os._exit(0)` closes the listening socket at the OS
        # level either way, but it does NOT remove the socket FILE, and a
        # file left behind is the corpse every future `bind()` fails
        # against (`warm.election`'s module docstring). Removing it here
        # is what keeps the successor's election a plain bind rather than
        # a probe-and-reclaim.
        #
        # Ownership-checked for exactly the reason the breadcrumb unlink
        # above is: a superseded generation reaching this point may be
        # exiting while a SUCCESSOR already owns this path, and an
        # unconditional unlink would delete the live successor's endpoint
        # -- leaving a healthy server bound to an unlinked inode that no
        # client can reach. `unlink_if_owned` compares (st_dev, st_ino)
        # against what this server bound.
        if self.listen_socket is not None:
            try:
                self.listen_socket.close()
            except Exception:  # noqa: BLE001 -- never raises, per this method's contract
                pass
        if self.endpoint_path is not None:
            election.unlink_if_owned(self.endpoint_path, self._endpoint_identity)
        if self.token_skew_alias is not None:
            self.token_skew_alias.close()
        queued = list(self.__dict__.get("_pool_tasks", {}))
        connections = self.in_flight()
        if self._dispatch_pool is not None:
            try:
                self._dispatch_pool.shutdown(wait=False, cancel_futures=True)
            except Exception:  # noqa: BLE001
                pass
        for name in ("_guard_pool", "_guard_standby", "_long_op_pool"):
            if self.__dict__.get(name) is not None:
                try:
                    self.__dict__[name].shutdown(wait=False, cancel_futures=True)
                except Exception:  # noqa: BLE001
                    pass
        # `os._exit` follows: let each connection whose queued future was just cancelled write its
        # not-started reply first. Bounded; a running leg never holds this up.
        cancelled = sum(1 for f in queued if f.cancelled())
        settle_until = time.monotonic() + _CANCELLED_REPLY_SETTLE_SECS
        while cancelled and self.in_flight() > connections - cancelled and time.monotonic() < settle_until:
            time.sleep(0.02)
        return None

    def drain_outstanding(self) -> int:
        """What a drain must wait out: live connections PLUS unsettled pool
        tasks. The `in_flight_count` every shutdown trigger binds.

        `in_flight` alone reaches zero while a pool worker is still running
        an op whose connection thread already returned the timeout
        envelope. `_ctx_shutdown` then ends in `os._exit(0)`, and each
        worker's `_exit_with_parent` watchdog follows it within a second --
        killing that op mid-run, which is the half-applied mutation
        `_pool_dispatch`'s own NEVER-KILL-THE-WORKER spec forbids.
        """
        return self.in_flight() + self._pool_outstanding()

    def _admitted_bound_secs(self) -> float:
        """Longest any admitted pool task may still legitimately run: the max
        `_executing_bound_secs` over its op. 0.0 when nothing is admitted."""
        return max(
            (_executing_bound_secs(row[0]) for row in list(self.__dict__.get("_pool_tasks", {}).values())),
            default=0.0,
        )

    def _drain(self) -> None:
        """The superseded generation's drain: its successor already answers, so it waits out
        its own admitted ops (never cut mid-run) rather than only the idle-demotion ceiling."""
        lifecycle.drain_and_exit(
            in_flight_count=self.drain_outstanding,
            ctx_shutdown=self._ctx_shutdown,
            drain_ceiling_secs=max(lifecycle._drain_ceiling_secs(), self._admitted_bound_secs()),
        )

    def _skew_journal_dir(self) -> Optional[str]:
        """The outcome journal a skew-cut request is recorded in: the pool's own once it is built, else the one under this engine's svc dir."""
        journal = _ack_store._journal_dir
        if journal is None and self.engine_root is not None:
            journal = dispatch_ack.journal_dir_under(breadcrumb.svc_dir(self.engine_root))
        return journal

    def _journal_cut_by_skew(self) -> int:
        """Journal every pool task still admitted as `cut_by_skew` (an error outcome, readable by `warm.request_status` from a successor); returns how many tasks were still unfinished."""
        journal = self._skew_journal_dir()
        cut = 0
        for fut, row in list(self.__dict__.get("_pool_tasks", {}).items()):
            if fut.done():
                continue
            cut += 1
            if row[2] is not None and journal is not None:
                dispatch_ack.record_outcome(
                    journal, row[2], dispatch_ack.OUTCOME_ERROR, error_message=_SKEW_CUT_MESSAGE
                )
        return cut

    def _skew_drain(self) -> None:
        """The skew exit's drain: `_drain`'s ceiling and wait, with the outcome recorded. Whatever is still
        admitted at the ceiling is journaled `cut_by_skew` and counted before `_ctx_shutdown` flushes the exit line."""
        started = time.monotonic()
        entered = max(self.in_flight(), len(self.__dict__.get("_pool_tasks", {})))

        def _record_then_shutdown() -> None:
            try:
                cut = self._journal_cut_by_skew()
                cut = max(cut, self.in_flight())
                self.telemetry.record_skew_drain(max(0, entered - cut), cut, time.monotonic() - started)
            except Exception:  # noqa: BLE001 -- recording the drain never blocks the exit
                pass
            self._ctx_shutdown()

        lifecycle.drain_and_exit(
            in_flight_count=self.drain_outstanding,
            ctx_shutdown=_record_then_shutdown,
            drain_ceiling_secs=max(lifecycle._drain_ceiling_secs(), self._admitted_bound_secs()),
        )

    def _token_is_stale(self) -> bool:
        """`warm.idle.TokenStaleFn`: has a newer engine generation
        superseded this one?

        Compares this server's boot token -- the one embedded in the pipe
        name it owns -- against a live `skew.compute_client_token` read.
        A mismatch means every client now computes a different pipe name,
        so this process is unreachable and `skew.evict_on_skew` can never
        fire for it (see `warm.idle`'s SUPERSEDED-GENERATION PREDICATE).

        Never raises: this runs on the idle watchdog thread every poll,
        and a transient stat failure while the publish round is mid-write
        must not kill the watchdog. An unreadable token reads as NOT
        stale, so the failure mode is "waits out the ordinary idle
        deadline," which is exactly today's behaviour -- never a false
        retirement of a healthy server.

        NEGATIVE SPEC -- unstamped (live working tree) `engine_root` is
        deliberately IN SCOPE, not a bug, but it never reaches the
        mismatch comparison above: `skew.compute_client_token` raises
        `UnstampedEngineRootError` for an unstamped root (no
        `.git/HEAD`-based fallback -- that path was removed), which this
        method's bare `except` catches and turns into `False` per the
        "Never raises" note above. So an unstamped server's `token_stale`
        verdict is always False, and its SUPERSEDED arm can never fire --
        it can only retire via ordinary idle demotion, never early
        retirement on a rotated token.
        """
        if self.boot_token is None:
            return False
        try:
            return skew.compute_client_token(self.engine_root) != self.boot_token
        except Exception:  # noqa: BLE001 -- see docstring; a read failure is not a verdict
            return False

    def _quiet_window_tick(self) -> Optional[str]:
        """The open quiet window's hold line, read once per idle tick; logged once per window, not per tick. Starts the
        boot test-index warm that a window left owed, from the first tick after the window ends."""
        from coordinator_core import quiet_window

        line = quiet_window.held("idle-tick background work")
        if line != self.__dict__.get("_quiet_window_logged"):
            self.__dict__["_quiet_window_logged"] = line
            if line:
                import logging

                logging.getLogger(__name__).info("%s", line)
        if line is None and self.__dict__.pop("_boot_warm_owed", False):
            threading.Thread(target=self._boot_warm_test_index, name="warm-test-index", daemon=True).start()
        return line

    def _idle_tick(self) -> None:
        """One watchdog poll: record why (if this poll is the one that
        demotes) before handing off to `idle.demote_if_idle`, which owns
        the actual predicate and the `begin_shutdown` call.

        `_token_is_stale()` is read ONCE here and threaded through to both
        `should_demote` and `demote_if_idle` as a captured constant, rather
        than each call re-reading live state: `_token_is_stale` swallows
        stat failures as False, so a transient failure (e.g. a stamp file
        mid-rewrite) landing between separate reads could make one read
        True and another False, misattributing the recorded exit reason
        (EXIT_REASON_SUPERSEDED vs EXIT_REASON_IDLE_DEMOTION) for a server
        that only actually saw one verdict. One tick must observe one
        consistent verdict.

        Axis 1 only (one stat, no spawn). Axis 2 is request-driven
        (`skew.ServerVersionState.is_skewed`, DR-315 section 4: "never
        timer-adjudicated"): a bare source edit with no request arriving
        retires nothing here; the next request does, and idle demotion
        retires the server otherwise.
        """
        from coordinator_core.ops.workflow_fire import completion
        from coordinator_core.session import host_session_registry
        from coordinator_core.warm import recovery_roots

        tick_cpu = self.__dict__.get("_tick_cpu")
        lap = tick_cpu.lap if tick_cpu is not None else (lambda _name: None)
        push_cadence = _push_cadence()
        registered = recovery_roots.registered_roots()
        served = self.served_repos()
        swept_repos = push_cadence.registry_sweep_repos(served)
        registry_work_repos = _idle_work_repos(swept_repos)
        recoverable_repos = [
            root
            for root in served
            if recovery_roots.eligible(root, registered) and _idle_workable(root, exclusion_checked=True)
        ]
        idle_work_repos = _idle_work_repos(served)
        quiet = self._quiet_window_tick()
        lap("roots")
        from coordinator_core.git.call_io_scope import call_io_scope

        from coordinator_core.warm import idle_watch

        kept_owner_keys = {_fire_owner_gate_key(root) for root in recoverable_repos}
        idle_watch.GATE.retain(lambda key: not (isinstance(key, tuple) and key[:1] == ("fire-owners",)) or key in kept_owner_keys)
        with host_session_registry.tick_scope(), call_io_scope():
            self._drain_trigger.maintain_fire_owners(recoverable_repos)
            lap("fire_owners")
            if completion.on_idle_tick(registry_work_repos):
                # Completion delivery is engine work, even when no caller invokes an op.
                # Supersession and vanished-ladder retirement remain independent arms.
                idle.mark_invocation()
            lap("completion")
            try:
                import importlib

                catchup = importlib.import_module("coordinator_core.cartography.atlas_catchup")
                if quiet is None and catchup.on_idle_tick(idle_work_repos):
                    idle.mark_invocation()
            except Exception:  # noqa: BLE001 -- no atlas catch-up failure may escape the tick
                import logging

                logging.getLogger(__name__).warning("atlas catch-up tick failed", exc_info=True)
            lap("atlas_catchup")
            try:
                if quiet is None and self._land_resume_tick():
                    idle.mark_invocation()
            except Exception:  # noqa: BLE001 -- no land-resume failure may escape the tick
                if not self.__dict__.get("_land_resume_tick_logged"):
                    self.__dict__["_land_resume_tick_logged"] = True
                    import logging

                    logging.getLogger(__name__).warning("land-resume tick failed", exc_info=True)
            lap("land_resume")
            try:
                import importlib

                staged_stall = importlib.import_module("coordinator_core.ops.dispatch_emit.staged_stall")
                if staged_stall.on_idle_tick(recoverable_repos):
                    idle.mark_invocation()
            except Exception:  # noqa: BLE001 -- no staged-stall failure may escape the tick
                import logging

                logging.getLogger(__name__).warning("staged-stall tick failed", exc_info=True)
            lap("staged_stall")
            try:
                import importlib

                stranded_wait = importlib.import_module("coordinator_core.ops.dispatch_emit.stranded_wait")
                if stranded_wait.on_idle_tick(recoverable_repos, after_sweep=lambda: lap("stranded_wait")):
                    idle.mark_invocation()
            except Exception:  # noqa: BLE001 -- no stranded-wait failure may escape the tick
                import logging

                logging.getLogger(__name__).warning("stranded-wait tick failed", exc_info=True)
            lap("unlanded_ask")
            drained_repos = recoverable_repos
            try:
                from coordinator_core.ops.dispatch_emit.stranded_wait import swept_repos as resumed_repos

                drained_repos = [Path(root) for root in resumed_repos(recoverable_repos, registered)]
            except Exception:  # noqa: BLE001 -- without the recorded repos the served ones are still drained
                import logging

                logging.getLogger(__name__).warning("recorded-repo listing failed", exc_info=True)
            try:
                from coordinator_core.ask_spool import drain as ask_drain

                if ask_drain.held_tick(
                    drained_repos, lambda repo: self._drain_trigger.maybe_drain(repo, force=True)
                ):
                    idle.mark_invocation()
            except Exception:  # noqa: BLE001 -- no held-ask failure may escape the tick
                import logging

                logging.getLogger(__name__).warning("held-ask tick failed", exc_info=True)
            lap("held_asks")
            try:
                if self._drain_trigger.pending_tick(drained_repos):
                    idle.mark_invocation()
            except Exception:  # noqa: BLE001 -- no pending-spool failure may escape the tick
                import logging

                logging.getLogger(__name__).warning("pending-spool tick failed", exc_info=True)
            lap("pending_spool")
            try:
                import importlib

                pending_oracle = importlib.import_module("coordinator_core.ops.dispatch_emit.pending_oracle")
                if pending_oracle.on_idle_tick(recoverable_repos):
                    idle.mark_invocation()
            except Exception:  # noqa: BLE001 -- no pending-oracle failure may escape the tick
                import logging

                logging.getLogger(__name__).warning("pending-oracle tick failed", exc_info=True)
            lap("pending_oracle")
            try:
                import importlib

                maintenance_tick = importlib.import_module("coordinator_core.git.maintenance_tick")
                if quiet is None and maintenance_tick.on_idle_tick(idle_work_repos):
                    idle.mark_invocation()
            except Exception:  # noqa: BLE001 -- no git-maintenance failure may escape the tick
                import logging

                logging.getLogger(__name__).warning("git-maintenance tick failed", exc_info=True)
            lap("git_maintenance")
            from coordinator_core.session_ceremonies import retry_pending_notifications

            if retry_pending_notifications():
                idle.mark_invocation()
            lap("notifications")
        stale = self._token_is_stale()
        gone = self._ladder_gone is not None and self._ladder_gone()
        if gone:
            idle.write_ladder_gone_tombstone(Path(self.engine_root))
        if idle.should_demote(
            served_count=self.telemetry.served_count,
            token_stale=lambda: stale,
            ladder_gone=lambda: gone,
        ):
            # Which arm fired decides the recorded reason, and the two are
            # not interchangeable in the telemetry record -- see
            # `warm.telemetry`'s EXIT_REASON_SUPERSEDED note. Use the
            # captured verdict rather than inferring from `should_demote`:
            # a superseded server is usually ALSO past some deadline, so
            # the arms overlap and only the specific read distinguishes them.
            self.record_exit(
                telemetry.EXIT_REASON_SUPERSEDED
                if stale
                else telemetry.EXIT_REASON_IDLE_DEMOTION
            )
        idle.demote_if_idle(
            served_count=self.telemetry.served_count,
            token_stale=lambda: stale,
            ladder_gone=lambda: gone,
            close_listener=self.close_listener,
            in_flight_count=self.drain_outstanding,
            ctx_shutdown=self._ctx_shutdown,
        )
        lap("demotion")
        # After demotion: a demoting tick exits there, and must not claim an alert it cannot send.
        try:
            import importlib

            importlib.import_module("coordinator_core.group_em.low_disk").on_idle_tick()
        except Exception:  # noqa: BLE001 -- no low-disk failure may escape the tick
            import logging

            logging.getLogger(__name__).warning("low-disk tick failed", exc_info=True)
        lap("low_disk")
        if quiet is None:
            push_cadence.on_idle_tick(served_repos=lambda: registry_work_repos, swept_repos=swept_repos)
        lap("push_cadence")
        try:
            _pool_view = {
                "size": _dispatch_pool_size(),
                "ceiling": _dispatch_pool_ceiling(),
                "holders": self._stalled_holders(),
            }
        except Exception:  # noqa: BLE001 -- the depth row never depends on the pool view
            _pool_view = {}
        telemetry.record_worker_pool_depth(
            depth=self.worker_pool_depth(), pid=os.getpid(), engine_root=self.engine_root, **_pool_view
        )
        telemetry.flush_requests(self.engine_root)
        lap("telemetry")

    def _land_resume_tick(self) -> bool:
        """Claim at most one due land-resume entry and land it on a background thread; True when
        one was claimed. The landing goes through `_pool_dispatch` as a `dispatch.land_run` call
        (pool worker, byte gate, `LAND_BUDGET_SECS` unchanged), so a stall costs what a caller's
        land would and the tick and accept loop stay free. One attempt in flight at a time; an
        empty queue is one failed `listdir` and no spawn."""
        thread = self.__dict__.get("_land_resume_thread")
        if thread is not None and thread.is_alive():
            return False
        import importlib

        land_resume = importlib.import_module("coordinator_core.ops.dispatch_emit.land_resume")
        claimed = land_resume.next_due(None, time.time())
        if claimed is None:
            return False
        entry = land_resume.read_entry(claimed)
        if entry is None:
            land_resume.finish(None, claimed.stem, "failed")
            return True
        thread = threading.Thread(
            target=self._land_resume_attempt, args=(land_resume, entry), name="land-resume", daemon=True
        )
        self.__dict__["_land_resume_thread"] = thread
        thread.start()
        return True

    def _land_resume_repo(self, entry: dict) -> Optional[Path]:
        """The repo a resumed landing runs in: the entry's recorded root, else the one served repo
        holding the run's `land-legs.json` halt record."""
        return self._land_resume_repo_parked(entry)[0]

    def _land_resume_repo_parked(self, entry: dict) -> tuple:
        """`(repo, fallback_parked)`: `fallback_parked` is True when a served repo held the halt
        record but its recovery root is parked."""
        from coordinator_core.ops.dispatch_emit import land_resume

        recorded = entry.get("repo_root")
        if isinstance(recorded, str) and recorded:
            return (None if land_resume.parked_reason(entry) else Path(recorded)), False
        run_id = entry.get("run_id")
        from coordinator_core.ops.dispatch_emit import land_leg_record
        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

        fallback_parked = False
        for repo in self.served_repos():
            try:
                if (record_dir(Path(repo), run_id) / land_leg_record.FILE_NAME).is_file():
                    if land_resume.parked_reason({"repo_root": str(repo), "run_id": run_id}):
                        fallback_parked = True
                        continue
                    return Path(repo), False
            except (OSError, ValueError):
                continue
        return None, fallback_parked

    def _land_resume_attempt(self, land_resume: Any, entry: dict) -> None:
        """Land one claimed entry and close it: committed (a repeat of an already-landed call
        answers `already_landed`, which is HEAD reconciliation) finishes `landed`; a reply that
        `land_run` already re-enqueued finishes `requeued`; a transient failure re-enqueues
        (attempts bumped, backed off by `land_resume.enqueue`) and finishes `requeued`; any other
        answer is final. Never raises."""
        run_id = entry.get("run_id")
        params = entry.get("params")
        outcome = "failed"
        try:
            idle.mark_invocation()
            repo, fallback_parked = self._land_resume_repo_parked(entry) if isinstance(params, dict) else (None, False)
            response: Any = None
            parked = repo is None and isinstance(params, dict) and (
                land_resume.parked_reason(entry) or fallback_parked
            )
            if repo is not None:
                response = self._pool_dispatch(
                    {
                        "jsonrpc": "2.0",
                        "id": "land-resume-%s" % run_id,
                        "method": "dispatch.land_run",
                        "params": params,
                        "_origin_worktree": str(repo),
                    }
                )
            outcome = _land_resume_outcome(response)
            if parked:
                land_resume.enqueue(None, run_id, params, "land-resume.parked", delay_secs=LAND_RESUME_RETRY_DELAY_SECS)
                outcome = "requeued"
            elif outcome == "retry":
                # Not dispatched (pool saturated, gate queue, no reply) is a wait, not a failed landing:
                # counted as an attempt, five 5s ticks during one busy spell expired the run unlanded.
                land_resume.enqueue(
                    None, run_id, params, _land_resume_leg(response), delay_secs=LAND_RESUME_RETRY_DELAY_SECS
                )
                outcome = "requeued"
        except Exception:  # noqa: BLE001 -- a failed attempt returns the entry to the queue
            if not self.__dict__.get("_land_resume_attempt_logged"):
                self.__dict__["_land_resume_attempt_logged"] = True
                import logging

                logging.getLogger(__name__).warning("land-resume attempt failed", exc_info=True)
            try:
                land_resume.enqueue(None, run_id, params if isinstance(params, dict) else {}, "land-resume.error")
                outcome = "requeued"
            except Exception:  # noqa: BLE001
                pass
        try:
            land_resume.finish(None, run_id, outcome)
        except Exception:  # noqa: BLE001 -- a stale claim is reclaimed by `next_due`
            pass

    def _final_sweep(self) -> None:
        """The mandatory final sweep (`warm.push_cadence` module docstring,
        `warm.lifecycle._run_tail`'s own docstring) -- registered once, at
        boot, as `lifecycle`'s final-sweep hook, so it runs on EVERY exit
        path through `_run_tail` (idle demotion, skew eviction, operator
        request, degraded self-stop) regardless of which entry point fired.
        Bounded by `push_cadence.EXIT_SWEEP_CEILING_SECS`, tighter than the
        idle-tick sweep's own ceiling -- see that constant's docstring for
        why an unbounded exit sweep is worse than an unbounded idle-tick one.
        """
        push_cadence = _push_cadence()
        push_cadence.sweep_repos(
            _idle_work_repos(push_cadence.registry_sweep_repos(self.served_repos())),
            total_ceiling_secs=push_cadence.EXIT_SWEEP_CEILING_SECS,
        )

    def _idle_watchdog_loop(self) -> None:
        wait = _IDLE_WATCHDOG_POLL_SECS
        from coordinator_core.warm import idle_tick_cpu

        cpu = idle_tick_cpu.TickCpu()
        self.__dict__["_tick_cpu"] = cpu
        cpu_path = telemetry.svc_dir(self.engine_root) / idle_tick_cpu.FILENAME
        while not self._idle_watchdog_stop.wait(wait):
            started = time.monotonic()
            cpu.start_tick()
            try:
                self._idle_tick()
            except Exception:  # noqa: BLE001 -- invariant: one failed tick never ends the watchdog thread
                import logging

                logging.getLogger(__name__).warning("idle tick failed", exc_info=True)
            cpu.end_tick(cpu_path)
            wait = _idle_watchdog_wait(time.monotonic() - started)

    def _record_accept_ready(self) -> None:
        _note_boot_served(self.engine_root)
        if self.spawn_epoch is None:
            return
        try:
            now = time.time()
            telemetry.record_server_boot(
                listener_secs=(
                    (self.listener_at - self.spawn_epoch)
                    if self.listener_at is not None
                    else 0.0
                ),
                ready_secs=now - self.spawn_epoch,
                pid=os.getpid(),
                engine_root=self.engine_root,
            )
        except Exception:
            return

    def serve_forever(self, first_handle: int) -> None:
        """Kick off `WORKER_POOL_SIZE` bounded dispatch workers,
        `PENDING_LISTENER_POOL_SIZE` independent self-replenishing accept
        chains -- `first_handle` (election's own instance) plus
        `PENDING_LISTENER_POOL_SIZE - 1` further instances created here --
        and the idle watchdog, each on its own thread, then block for the
        life of the process.

        Workers are started FIRST so the queue has consumers the instant
        the first connection is accepted -- an accept chain never blocks on
        a full queue either way (`queue.Queue()` here is unbounded, per
        `_enqueue_connection`'s own docstring), but starting workers first
        avoids an avoidable warm-up gap between "accepted" and "a worker is
        available to notice."

        Each chain already replenishes itself one-for-one on every accept
        (`_accept_and_replenish`'s own docstring); the only change this row
        makes is starting with N chains instead of one, which is what turns
        "exactly one pending listener, always" into "exactly
        `PENDING_LISTENER_POOL_SIZE` pending listeners, always" (problem 3).
        Boot-time pool creation is best-effort: a `_create_pipe_instance`
        failure here shrinks the pool by one and is logged, never raised --
        a smaller-than-intended pool degrades toward today's one-listener
        behaviour rather than killing a server that can otherwise serve.

        A drain triggered from any connection thread OR the idle watchdog
        ends the whole process via `os._exit(0)` (`warm.lifecycle`), which
        is the only thing that ever wakes this wait -- no separate
        interrupt mechanism is needed (module docstring's "TRANSPORT
        MODEL"). Pool instances still blocked in `_connect_pipe` at that
        point are never joined or cancelled -- same as the single pending
        instance today -- `os._exit(0)` reclaims every open handle at the
        OS level regardless (`_ctx_shutdown`'s own docstring), and none of
        them are counted in `InFlightCounter`, so a pool of unconnected
        listeners can never stall the drain wait.
        """
        lifecycle.set_final_sweep_hook(self._final_sweep)
        self._start_worker_pool()
        self._start_pending_listener_pool(first_handle)
        threading.Thread(target=self._idle_watchdog_loop, daemon=True).start()
        self._record_accept_ready()
        self._stopped.wait()

    def serve_forever_unix(self, listen_socket: Any) -> None:
        """POSIX counterpart of `serve_forever`. Same three layers, same
        order, same blocking tail -- only the accept layer differs.

        THE ACCEPT LAYER IS SIMPLER ON POSIX, AND THAT IS NOT AN OVERSIGHT.
        Windows needs `PENDING_LISTENER_POOL_SIZE` pre-created pipe
        INSTANCES, each with a `ConnectNamedPipe` posted on it and each
        replenishing itself one-for-one, because a named pipe with no free
        instance rejects a connecting client outright. A listening unix
        socket has no such shape: one socket accepts every connection, and
        the kernel's `listen()` backlog (`election.UNIX_LISTEN_BACKLOG`) is
        what holds arrivals between accepts -- so there is nothing to
        pre-create and nothing to replenish. What is preserved is the
        property the Windows pool exists FOR: `ACCEPTOR_POOL_SIZE`
        independent threads are simultaneously able to take a connection
        off the kernel and enqueue it, so no single slow enqueue serializes
        arrivals.

        Everything downstream of the enqueue is literally the same code on
        both platforms -- one `queue.Queue`, one `WORKER_POOL_SIZE` pool of
        `_worker_loop` threads, one `InFlightCounter`, one idle watchdog --
        which is the point: the accept-and-queue split the module
        docstring's DRAIN SEMANTICS names is transport-independent, and
        this method changes only what sits on its far side.
        """
        lifecycle.set_final_sweep_hook(self._final_sweep)
        self._start_worker_pool()
        self._start_acceptor_pool(listen_socket)
        threading.Thread(target=self._idle_watchdog_loop, daemon=True).start()
        self._record_accept_ready()
        self._stopped.wait()

    def _start_acceptor_pool(
        self, listen_socket: Any, *, pool_size: int = ACCEPTOR_POOL_SIZE
    ) -> None:
        for _ in range(pool_size):
            threading.Thread(
                target=self._acceptor_loop, args=(listen_socket,), daemon=True
            ).start()

    def _acceptor_loop(self, listen_socket: Any) -> None:
        """One acceptor thread's whole life: accept, wrap, enqueue, repeat.

        This thread's job ends at enqueue, exactly as
        `_accept_and_replenish`'s does -- dispatch happens on a bounded
        `_worker_loop` worker, never here, so acceptance can never spawn an
        unbounded number of dispatching threads (AC7).

        A connection accepted after `close_listener` is answered ENGINE_SKEW
        by `_refuse_while_draining` and never dispatched, and this thread
        keeps accepting. It used to close that connection and RETURN, so
        after `ACCEPTOR_POOL_SIZE` late callers no thread accepted at all.
        The socket stays bound through the drain (`close_listener`'s own
        docstring), so every later caller sat in the kernel backlog until
        `_ctx_shutdown` closed it: up to the 35s drain ceiling for a
        compute-only op, and a false "may have COMPLETED" indeterminate for a
        delivered mutation that never ran. Observed 2026-09-20 18:49:04Z: 9
        clients went cold at the instant a skew-evicted server exited.

        An `OSError` from `accept()` ends this thread rather than looping.
        The one way it happens is the listening socket being closed --
        `_ctx_shutdown`, immediately before `os._exit(0)` -- so retrying
        would spin a doomed thread against a dead fd for the microseconds
        the process has left. A wrap-or-enqueue failure for ONE connection
        is not that: it drops that connection and keeps accepting, on the
        same reasoning `_worker_loop`'s own guard is load-bearing for --
        an acceptor that dies on one bad connection is a permanent capacity
        loss, not a single lost response.
        """
        while True:
            try:
                conn, _ = listen_socket.accept()
            except OSError:
                return

            if not self._admit():
                _refuse_while_draining(conn, server_sha=self.version_state.server_sha)
                continue

            try:
                io = _wrap_socket(conn)
            except Exception as exc:  # noqa: BLE001 -- see docstring
                self.in_flight.exit()
                print(
                    f"[warm-server] failed to wrap an accepted connection; "
                    f"dropping it and continuing to accept: {exc!r}",
                    file=sys.stderr,
                )
                try:
                    conn.close()
                except OSError:
                    pass
                continue

            self._enqueue_connection(io, admitted=True)

    def _start_worker_pool(self, *, pool_size: int = WORKER_POOL_SIZE) -> None:
        for _ in range(pool_size):
            thread = threading.Thread(target=self._worker_loop, daemon=True)
            thread.start()
            self._worker_threads.append(thread)
        self._pool_size = pool_size
        threading.Thread(
            target=_with_cached_plugin_root, args=(None,), daemon=True, name="warm-plugin-root-prime"
        ).start()
        for _ in range(_GUARD_LANE_THREADS):
            thread = threading.Thread(target=self._guard_lane_loop, daemon=True)
            thread.start()
            self._guard_threads.append(thread)

    def worker_pool_depth(self) -> int:
        """Live `_worker_loop` thread count for this running server -- AC1's
        instrument (T1). Counts only threads still alive right now
        (`Thread.is_alive()`), so a worker that died past `_worker_loop`'s
        own `except Exception` guard (a `BaseException`/`SystemExit` escape,
        or any death route that bypasses that guard) is reflected here as a
        drop, without this method ever touching the guard itself. A freshly
        booted pool reads `WORKER_POOL_SIZE` (30); this method returns 0,
        never an error, on a context whose pool was never started (`self.
        _worker_threads` empty), matching every other best-effort read in
        this module.
        """
        return sum(1 for thread in self._worker_threads if thread.is_alive())

    def _worker_loop(self) -> None:
        """One bounded dispatch worker's whole life: block on the shared
        queue, hand the next `io` off to `_handle_connection`, repeat.
        `already_entered=True` because `_enqueue_connection` already
        claimed this request's `in_flight` slot -- see that method's and
        `_handle_connection`'s own docstrings for why a second `enter()`
        here would double-count the slot. A wedged dispatch stalls only
        this one worker thread (module docstring's TRANSPORT MODEL note);
        the other `pool_size - 1` workers keep draining the queue.

        THE `except Exception` BELOW IS LOAD-BEARING, NOT DEFENSIVE
        BOILERPLATE. `_handle_connection` catches `OSError` around its own
        `io.readline()`, and `_serve_line` catches `Exception` around its
        own `dispatch(...)` call -- but neither wraps `_write_and_release`'s
        `write(_encode(response))`, which is `io.write(data)` under the
        module docstring's TRANSPORT MODEL. A client that hit its own
        `READ_DEADLINE_SECS` (2s) and went cold already closed its pipe
        handle -- `warm.client`'s own comment calls this "the common case on
        this box, not a corner" under the stated load norm -- so by the time
        a busy worker finally reaches `_write_flushed`, that write raises an
        unhandled `OSError` (a broken/closed pipe). Before this guard, that
        exception propagated straight out of this `while True:` loop and
        killed the thread -- silently and permanently, since nothing
        restarts a dead worker. Live evidence, this server (pid unchanged
        across the observation): `WORKER_POOL_SIZE` is 30, but a
        `py-spy dump` found only 6 of the original 30 numbered worker
        threads still alive, the rest having died the same way one at a
        time. Each death shrinks real dispatch concurrency further below
        the pool's own bound, which lengthens the shared queue's wait under
        the SAME load, which makes MORE clients hit their own 2s deadline
        and abandon -- a self-reinforcing die-off, not a one-time fluke,
        and the direct cause of the intermittent
        `warm dispatch unavailable` (-32603) rc=1 this guard closes.
        Logged and continued, never re-raised: the module's own "NEVER FAIL
        A CALLER" contract already accepts that one connection can be lost
        to a broken pipe (the client is gone; there is no caller left to
        answer) -- what this closes is the OTHER cost, this worker thread's
        own survival for the NEXT connection in the queue.
        """
        while True:
            self._serve_queued(self._queue.get(), lane="worker")

    def _guard_lane_loop(self) -> None:
        """Reserved lane for a saturated pool: `_enqueue_connection` routes here only when every
        `_worker_loop` thread is busy or the shared queue already holds a pool's worth. Reads the
        request line, serves a hook-class or light op on this thread, and hands any other op back
        to the shared queue behind the held workers. Never runs a heavy op itself."""
        while True:
            io = self._guard_queue.get()
            stamp = self._enqueue_stamps.pop(id(io), (None, None))
            if not _line_ready_within(io, _GUARD_LANE_READ_WAIT_SECS):
                self._enqueue_stamps[id(io)] = stamp
                self._queue.put(io)
                continue
            try:
                line = io.readline()
            except Exception:  # noqa: BLE001 -- unreadable: the shared path reads it again and answers
                self._enqueue_stamps[id(io)] = stamp
                self._queue.put(io)
                continue
            try:
                method = _effective_method(json.loads(line)) if line else None
            except Exception:  # noqa: BLE001 -- non-JSON: the shared path answers it
                method = None
            replay = _ReplayIO(io, line)
            if method == _REQUEST_STATUS_METHOD:
                _POLL_WAIT_CAP.secs = _GUARD_POLL_WAIT_CAP_SECS
                try:
                    self._serve_queued(replay, stamp, lane="guard")
                finally:
                    _POLL_WAIT_CAP.secs = None
            elif method is not None and (_is_hook_lane(method) or _is_light_mutating(method)):
                self._serve_queued(replay, stamp, lane="guard")
            else:
                self._enqueue_stamps[id(replay)] = stamp
                self._queue.put(replay)

    def _serve_queued(self, io: Any, stamp: Optional[tuple] = None, lane: str = "pool") -> None:
        """One queued connection's lifecycle on the calling worker thread: stamp, busy-count, hand to `_handle_connection`.
        Records one telemetry row at exit (`lane` guard, worker or pool) once `_pool_dispatch` named the op;
        a row past `telemetry.SLOW_REQUEST_SECS` hands the ring flush to a daemon thread."""
        if stamp is None:
            stamp = self._enqueue_stamps.pop(id(io), (None, None))
        enqueue_ts, busy_at_enqueue = stamp
        start_ts = time.time()
        _REQUEST_STAMP.value = (enqueue_ts, start_ts, busy_at_enqueue)
        _REQUEST_ROW.value = row = {}
        _REQUEST_IO.value = io
        self._busy_workers.enter()
        try:
            _handle_connection(
                io,
                version_state=self.version_state,
                server_sha=self.version_state.server_sha,
                close_listener=self.close_listener,
                drain=self._skew_drain,
                in_flight=self.in_flight,
                dispatch=self._pool_dispatch,
                record_invocation=self.record_invocation,
                record_exit=self.record_exit,
                record_served_repo=self.record_served_repo,
                rearm_spool_drain=self.rearm_spool_drain,
                already_entered=True,
                engine_root=self.engine_root,
                legacy_token=self.legacy_token,
                server_token=self.boot_token,
                outstanding=self.drain_outstanding,
            )
        except Exception as exc:  # noqa: BLE001 -- see docstring: a dead worker is a permanent capacity loss, not a single lost response
            print(
                f"[warm-server] worker thread survived an unhandled exception "
                f"from _handle_connection (likely a write to an abandoned "
                f"connection); continuing to drain the queue: {exc!r}",
                file=sys.stderr,
            )
        finally:
            self._busy_workers.exit()
            _REQUEST_STAMP.value = None
            _REQUEST_ROW.value = None
            _REQUEST_IO.value = None
            self._record_served_row(row, lane, enqueue_ts, start_ts, busy_at_enqueue)

    def _record_served_row(
        self, row: dict, lane: str, enqueue_ts: Optional[float], start_ts: float, busy_at_enqueue: Optional[int]
    ) -> None:
        """Ring-only row for one served request; never raises, never writes disk on this thread."""
        try:
            end_ts = time.time()
            telemetry.record_request(
                op=row.get("op"),
                session=row.get("session"),
                enqueue_ts=enqueue_ts,
                start_ts=start_ts,
                end_ts=end_ts,
                busy_workers=busy_at_enqueue,
                outcome=row.get("outcome") or "undispatched",
                pid=os.getpid(),
                lane=lane,
                dispatch_key=row.get("dispatch_key"),
                slow_phase=row.get("slow_phase"),
                spans=row.get("spans"),
                cpu_ms=row.get("cpu_ms"),
            )
            if row.get("wrapper"):
                _tag_wrapper(row["wrapper"], row.get("op"), start_ts, end_ts)
            if end_ts - (enqueue_ts if enqueue_ts is not None else start_ts) > telemetry.SLOW_REQUEST_SECS:
                threading.Thread(
                    target=telemetry.flush_requests, args=(self.engine_root,), daemon=True
                ).start()
        except Exception:  # noqa: BLE001 -- telemetry never fails a caller
            pass
        try:
            if row.get("op") and busy_at_enqueue is not None and not row.get("key_refused"):
                hang_restart.note_undispatched(
                    breadcrumb.svc_dir(self.engine_root),
                    busy_workers=busy_at_enqueue,
                    outcome=row.get("outcome"),
                )
        except Exception:  # noqa: BLE001 -- the wedge detector never fails a caller
            pass

    def _admit(self) -> bool:
        """Atomically test `_listening` and claim an `in_flight` slot.
        `close_listener` takes the same lock, so a connection is either
        counted before the drain starts or refused -- never accepted
        uncounted after the drain has seen zero and exited."""
        with self._listening_lock:
            if not self._listening:
                return False
            self.in_flight.enter()
            return True

    def _enqueue_connection(self, io: Any, *, admitted: bool) -> None:
        """Claim this connection's `in_flight` slot and hand its `io` off
        to the shared queue -- the accept-and-queue boundary's ENQUEUE
        point the module docstring's DRAIN SEMANTICS names. Called from an
        accept-chain thread (`_accept_and_replenish`), never from a worker
        thread. `queue.Queue()` is unbounded here, so this never blocks the
        accept chain -- acceptance stays bounded by
        `PENDING_LISTENER_POOL_SIZE` alone, dispatch by `WORKER_POOL_SIZE`
        alone, and neither bound can starve the other.
        """
        if not admitted:
            self.in_flight.enter()
        self._enqueue_stamps[id(io)] = (time.time(), self._busy_workers())
        saturated = self._busy_workers() + self._queue.qsize() >= self._pool_size
        if saturated and any(t.is_alive() for t in self._guard_threads):
            self._guard_queue.put(io)
        else:
            self._queue.put(io)

    def _start_pending_listener_pool(
        self, first_handle: int, *, pool_size: int = PENDING_LISTENER_POOL_SIZE
    ) -> None:
        threading.Thread(target=self._accept_and_replenish, args=(first_handle,), daemon=True).start()
        for _ in range(pool_size - 1):
            try:
                extra_handle = _create_pipe_instance(self.name, self.sid)
            except OSError as exc:
                print(f"[warm-server] failed to create pool instance at boot: {exc!r}", file=sys.stderr)
                continue
            threading.Thread(
                target=self._accept_and_replenish, args=(extra_handle,), daemon=True
            ).start()

    def _take_listener_slot(self) -> bool:
        """Claim one of `PENDING_LISTENER_POOL_SIZE` connect-wait slots;
        False when the pool is full, so the caller retires its thread."""
        with self._listener_slots_lock:
            if self._listener_slots >= PENDING_LISTENER_POOL_SIZE:
                return False
            self._listener_slots += 1
            return True

    def _release_listener_slot(self) -> None:
        with self._listener_slots_lock:
            self._listener_slots -= 1

    def _accept_and_replenish(self, handle: int) -> None:
        """Block for a connection on `handle`, then -- BEFORE handling that
        connection -- post a fresh instance's connect-wait on ITS OWN
        thread, and only then hand `handle` off to `_handle_connection` on
        THIS thread.

        Ordering is the whole point: posting the replacement first is what
        keeps a pending instance listening continuously rather than only
        after a connection has already been wrapped and enqueued. A
        fully-serial create -> connect -> enqueue -> repeat loop leaves a
        real (if narrow -- CreateNamedPipe is a single syscall) window
        between one instance being claimed and the next being posted,
        during which a simultaneous client sees FileNotFoundError instead
        of ERROR_PIPE_BUSY -- still a handled outcome on the client's own
        anti-storm table (`warm.client`'s own docstring: FileNotFoundError
        is "THE ONLY SPAWN TRIGGER, then cold"), but narrowing it costs
        nothing here since replenishment is a single fast syscall dispatched
        to its own thread rather than serialized after this connection's
        full enqueue step.

        This thread's own job ends at enqueue (`_enqueue_connection`) --
        dispatch happens on one of the `WORKER_POOL_SIZE` bounded worker
        threads instead, per the accept-and-queue split the module
        docstring's DRAIN SEMANTICS section names. Before this row, this
        thread called `_handle_connection` directly, which is exactly the
        "one handler thread per accepted connection, unbounded" shape AC7
        forbids -- accepting fast under load meant spawning dispatch
        threads without limit; `WORKER_POOL_SIZE`'s own constant docstring
        has the full accounting.
        """
        if not self._take_listener_slot():
            _close_handle(handle)
            return
        try:
            _connect_pipe(handle)
        except OSError as exc:
            print(f"[warm-server] connect failed on pipe instance: {exc!r}", file=sys.stderr)
            _close_handle(handle)
            return
        finally:
            self._release_listener_slot()

        if not self._admit():
            _refuse_pipe_while_draining(handle, server_sha=self.version_state.server_sha)
            return

        if self._is_listening():
            try:
                next_handle = _create_pipe_instance(self.name, self.sid)
            except OSError as exc:
                print(f"[warm-server] failed to create pipe instance: {exc!r}", file=sys.stderr)
            else:
                try:
                    threading.Thread(
                        target=self._accept_and_replenish, args=(next_handle,), daemon=True
                    ).start()
                except Exception as exc:
                    # Thread exhaustion: the admitted slot must still be released.
                    print(f"[warm-server] failed to start replenish thread: {exc!r}", file=sys.stderr)
                    _close_handle(next_handle)
                    _close_handle(handle)
                    self.in_flight.exit()
                    return

        try:
            io = _wrap_handle(handle)
        except Exception:
            self.in_flight.exit()
            raise
        self._enqueue_connection(io, admitted=True)


def _self_stable_pid_start_epoch() -> Optional[int]:
    from coordinator_core.session.core import _win_create_time_epoch

    try:
        return _win_create_time_epoch(os.getpid())
    except Exception:
        return None


def _warn_box_sidecar_drift(repo_root) -> bool:
    """Boot-time read-side warning: this engine is what a drifted box door sidecar named."""
    from coordinator_core.warm.door.sidecar_guard import warn_if_resolved_via_drifted_sidecar

    return warn_if_resolved_via_drifted_sidecar(repo_root, sys.stderr)


def main() -> int:
    """`SERVER_ENTRY_SCRIPT`'s process entrypoint. Boot sequence:

    1. Resolve this engine clone's endpoint -- a pipe name on Windows, a
       unix socket path on POSIX -- using the SAME primary skew token the
       client computes (`skew.compute_client_token`) as the endpoint's
       generation stamp; a successor bound to a new commit computes a
       different token, hence a different endpoint, and binds immediately
       without contesting the predecessor's still-draining one
       (election.py's own docstring).
    2. Elect it (`election.elect` / `election.elect_unix_socket`).
       `ElectionLost` means another process already won this exact
       generation's endpoint -- not an error, just nothing for this
       process to do; exits 0.
    3. Construct `skew.ServerVersionState` ONCE (boot identity).
    4. Write the breadcrumb (`warm.breadcrumb.write_breadcrumb`) -- only
       reachable past step 2, so a process that lost the election never
       clobbers the winner's breadcrumb.
    5. Declare this process's execution route
       (`_declare_execution_route`), so its op-latency rows -- and its
       dispatch pool workers', which inherit the environment -- stamp
       `warm_server` instead of the `in_process` default.
    6. Run the accept loop until a drain-triggered `os._exit(0)` ends the
       process.

    STEP 0, ADDED 2026-08-21 (state/subagent-share silent-failure audit):
    everything from the repo-root resolution below through `serve_forever`'s
    own setup is wrapped in `_run_guarded` and reports any crash via
    `ops.ceremony.detached_spawn.record_child_failure` before re-raising.
    Before this, a crash here (a bad token, an `election.elect` failure
    other than `ElectionLost`, a `_ServerContext` construction error) wrote
    an uncaught traceback to `sys.stderr` -- which `detached_spawn.
    spawn_detached` opens as `subprocess.DEVNULL` for every detached child,
    this one included -- and reached no log, no telemetry, nothing: the
    parent's own `spawn_detached` call had already returned `True` (Popen
    itself didn't raise) and never reads this process's exit code. See that
    module's own "CHILD FAILED" contract, which this was the one spawn site
    never wired into it. Deliberately NOT swallowed: the re-raise below
    propagates straight out of `sys.exit(main())` at module scope -- the
    interpreter's own unhandled-exception path, exit code 1, exactly as it
    would have before this guard existed -- per PM ruling, this must die
    audibly, not survive as a degraded no-op.
    """
    global _boot_stage
    from coordinator_core.warm import starter_watch

    starter_watch.end_with_starter()
    _boot_stage = "engine-root-resolution"
    divergence = engine_root_divergence_message(_engine_clone_root())
    if divergence is not None:
        print(f"[warm-server] {divergence}", file=sys.stderr)
        _note_boot_death("engine-root-divergence", divergence, 2)
        try:
            from coordinator_core.ops.ceremony.detached_spawn import record_child_failure

            record_child_failure(
                str(_engine_clone_root()), __file__, exc=RuntimeError(divergence)
            )
        except Exception:  # noqa: BLE001 -- the failure record must not mask the refusal
            pass
        return 2
    _boot_stage = "run-guarded"
    from coordinator_core import keep_console_private

    keep_console_private()
    from coordinator_core.warm import final_path

    final_path.install()
    try:
        return _run_guarded()
    except Exception as exc:  # noqa: BLE001 -- log, then re-raise; see docstring's STEP 0
        try:
            from coordinator_core.ops.ceremony.detached_spawn import record_child_failure

            record_child_failure(str(_engine_clone_root()), __file__, exc=exc)
        except Exception:  # noqa: BLE001 -- the failure record must not hide the original crash
            pass
        raise


class _Elected(NamedTuple):

    endpoint: str
    identity: str
    first_handle: Optional[int]
    listen_socket: Any
    endpoint_path: Optional[Path]


def _elect_windows_pipe(repo_root: Path, token: str) -> _Elected:
    """Windows arm of the boot election: resolve the SID, build the pipe
    name, take the first instance. `first_handle` always an int here, the
    two POSIX slots always None.

    Invariant: `sid` is the current user's and builds the DACL; the pipe NAME
    carries `election.engine_owner_sid`, which `pipe_name` resolves itself.
    Raises `election.NotEngineOwner` before any pipe exists.

    Lifted VERBATIM out of `_run_guarded` when the POSIX arm landed
    (2026-08-21) -- same calls, same order, same messages. The extraction
    exists so the shared tail below (version state, breadcrumb, route
    declaration, preload, context, serve) is written once instead of twice
    and cannot drift between platforms.
    """
    election.require_engine_owner(repo_root)
    sid = election.current_user_sid()
    name = election.pipe_name(token, engine_clone=repo_root)
    first_handle = election.elect(name, user_sid=sid)
    return _Elected(name, sid, first_handle, None, None)



def _elect_unix_socket_endpoint(repo_root: Path, token: str) -> _Elected:
    uid = election.current_user_id()
    path = election.socket_path(token, engine_clone=repo_root)
    listen_socket = election.elect_unix_socket(path)
    return _Elected(str(path), uid, None, listen_socket, path)


def _run_guarded() -> int:
    """`main()`'s actual boot sequence -- factored out so `main()` can wrap the
    whole thing in one guard (see `main`'s STEP 0) without the guard itself
    needing to duplicate the platform branch or the crash-reporting glue.

    ONE SEQUENCE, TWO TRANSPORTS. Only the election step differs by
    platform (`_elect_windows_pipe` / `_elect_unix_socket_endpoint`) --
    every later step, including which generation token is computed, what
    the breadcrumb records, when the route is declared, and the whole
    accept/queue/worker shape, is the same code on both. A POSIX server is
    therefore not a second server that happens to resemble this one; it is
    this one with a different endpoint under it.
    """
    _log_priority_boost("accept", _raise_engine_priority())
    hang_restart.apply_service_affinity()
    repo_root = _engine_clone_root()
    if idle.ladder_gone_tombstoned(Path(repo_root)):
        print(f"[warm-server] ladder gone for {repo_root}; not starting", file=sys.stderr)
        return 0
    if breadcrumb.publish_marker_blocks_boot(breadcrumb.svc_dir(repo_root)):
        print(
            f"[warm-server] publish in progress for {repo_root}; not starting",
            file=sys.stderr,
        )
        return 0
    spawn_epoch = _spawn_epoch_from_env()
    on_windows = sys.platform == "win32"

    try:
        if on_windows:
            # Ahead of the token, which needs a stamped build: a stranger is told why on any tree.
            election.require_engine_owner(repo_root)
        token = skew.compute_client_token(repo_root)
        elected = (
            _elect_windows_pipe(repo_root, token)
            if on_windows
            else _elect_unix_socket_endpoint(repo_root, token)
        )
    except election.NotEngineOwner as refused:
        print(f"[warm-server] {refused}; not starting", file=sys.stderr)
        telemetry.record_owner_refusal(refused.reason, str(refused), repo_root)
        return 0
    except election.ElectionLost as lost:
        endpoint_word = "pipe" if on_windows else "socket"
        print(
            f"[warm-server] election lost for {lost.endpoint!r}; another server already "
            f"owns this generation's {endpoint_word}, exiting",
            file=sys.stderr,
        )
        telemetry.record_election_lost(
            endpoint=lost.endpoint,
            token=token,
            pid=os.getpid(),
            lost_secs=(time.time() - spawn_epoch) if spawn_epoch is not None else None,
            engine_root=repo_root,
        )
        return 0

    # ELECTION IS THE FIRST INSTANT A CLIENT CAN CONNECT: the endpoint exists
    # from here on, so this is where "spawn -> connectable" stops running.
    listener_at = time.time()

    version_state = _BootVersionState(repo_root)
    _warn_box_sidecar_drift(repo_root)

    try:
        from coordinator_core.bounded_io import run_bounded

        # Bounded: a frozen C: must not hold the boot ahead of the first answer.
        run_bounded(
            f"boot-breadcrumb:{repo_root}",
            lambda: breadcrumb.write_breadcrumb(
                pipe=elected.endpoint,
                pid=os.getpid(),
                stable_pid_start_epoch=_self_stable_pid_start_epoch() or 0,
                engine_sha=version_state.server_sha,
                engine_root=repo_root,
                transport=breadcrumb.TRANSPORT_PIPE if on_windows else breadcrumb.TRANSPORT_UNIX,
            ),
            deadline=_BOOT_BREADCRUMB_DEADLINE_SECS,
            default=None,
        )
    except Exception as exc:  # noqa: BLE001 -- a HINT writer failing must not stop the server
        print(f"[warm-server] failed to write breadcrumb: {exc!r}", file=sys.stderr)

    _declare_execution_route()
    _scrub_test_harness_env()
    _pin_cwd(repo_root)

    _stack_dump_remedy = _register_stack_dump_signal(repo_root)
    print(
        ("[warm-server] stack dump: " + _stack_dump_remedy)
        if _stack_dump_remedy
        else "[warm-server] stack dump: unavailable -- no SIGUSR1 on this platform; "
             "attach a debugger to inspect a slow server here",
        file=sys.stderr,
    )

    _start_dump_request_poll(repo_root)

    _suppress_pool_worker_consoles()
    _select_darwin_worker_executable(breadcrumb.svc_dir(repo_root))
    from coordinator_core.win_portability import install_console_less_spawn_default

    install_console_less_spawn_default()
    _seed_worker_environment()

    # No op registry import here: this process runs no op. Dispatch happens in
    # pool workers, which import each op on first use; the one in-process
    # fallback (`_run_dispatch` after a broken pool) does the same.
    # Preloading here put ~0.6-2.8s of CPU ahead of the first answer.

    not_ready = (
        _NotReadyAnswerer(elected.listen_socket, server_sha=version_state.server_sha)
        if elected.listen_socket is not None
        else None
    )
    if not_ready is not None:
        not_ready.start()

    # ...and this is the first instant a connection gets a PROMPT answer, so
    # `ready_secs` is stamped here. Both instants are recorded because a client
    # that reaches the first still waits for the second.
    #
    # RECORDED BEFORE `ensure_listener`, MOVED 2026-08-26. This call used to sit
    # below that block, so every `ready_secs` on disk silently included up to
    # `supervisor.HEALTH_CHECK_TIMEOUT_SECS` of somebody else's health probe --
    # a cost that has nothing to do with whether THIS server can answer, in the
    # one row that exists to say when it can. The succession investigation
    # reasoned from `ready_secs` throughout and never saw it, because its
    # sandbox had no stale discovery record to make the probe wait.
    _record_own_boot(spawn_epoch, listener_at, repo_root)

    # C2 (docs/plans/2026-08-25-the-http-listener-gets-something-keeping-it-up.md):
    # this pipe server is the one resident, per-machine, elected process the box
    # runs, so its own boot -- past its OWN election, never before -- is what gives
    # the http listener a supervisor that is itself supervised. Lazy-imported: a
    # module-level `from coordinator_core.warm import supervisor` would be
    # circular, since `supervisor.py` itself imports `InFlightCounter`/`_serve_line`
    # from this module.
    #
    # ON ITS OWN THREAD, MOVED OFF THE CRITICAL PATH 2026-08-26. `ensure_listener`
    # is documented never to wait; it waits up to `HEALTH_CHECK_TIMEOUT_SECS`
    # (2.0s) inside `check_health`, a synchronous `urlopen`, whenever a discovery
    # record names a live pid whose listener has hung (see that function's own
    # corrected docstring, and `docs/research/2026-08-26-repo-warm-succession.md`
    # § 4). Paid here, it lands on the successor's time-to-answerable during
    # exactly the window a caller is already waiting out a predecessor's drain.
    #
    # NOTHING DEPENDS ON THE ORDERING, which is what makes this safe rather than
    # merely faster: the return value is ignored by contract, and the OTHER
    # production call site (`warm/entry_seam.py :: _trigger_listener_boot`, C3)
    # exists precisely to cover the case this one does not -- neither process
    # running. The two are redundant coverage of one goal, not a chain, so the
    # worst case here is that the http listener starts a few hundred ms later
    # and the next hook fire nudges it anyway.
    #
    # The try/except stays despite the thread: a daemon thread's uncaught
    # exception would print a traceback to a stderr `spawn_detached` opens as
    # DEVNULL, and this boot sequence must not take "documented never to raise"
    # on faith -- the same reason the breadcrumb write above is wrapped.
    def _ensure_http_listener() -> None:
        try:
            from coordinator_core.warm import supervisor

            supervisor.ensure_listener(repo_root)
        except Exception as exc:  # noqa: BLE001 -- fail-open by construction
            print(f"[warm-server] http listener ensure_listener() failed: {exc!r}", file=sys.stderr)

    # Not needed to answer: runs after the first pool answer (or the wait cap).
    _after_first_pool_answer(_ensure_http_listener, "warm-http-ensure-listener")

    ctx = _ServerContext(
        name=elected.endpoint,
        sid=elected.identity,
        version_state=version_state,
        engine_root=repo_root,
        boot_token=token,
        listen_socket=elected.listen_socket,
        endpoint_path=elected.endpoint_path,
        spawn_epoch=spawn_epoch,
        listener_at=listener_at,
        legacy_token=_boot_legacy_token(repo_root),
    )
    ctx.token_skew_alias = _bind_token_skew_alias(
        repo_root, ctx.legacy_token, token, elected.identity
    )

    if not_ready is not None:
        not_ready.stop()

    hang_restart.set_worker_replacer(ctx.replace_held_workers)
    _enable_headroom_pool_sizing()
    # invariant: only the process that serves the box names the pointer; a context built elsewhere never does.
    ctx.publishes_stall_dir = _owns_stall_dir_pointer()
    from coordinator_core.telemetry import op_latency

    op_latency.defer_writes()  # a guard question can be answered in this process too
    ctx.start_boot_prewarm()

    # Dispatch on WHICH ENDPOINT WAS WON, not on the platform read again.
    # The value that decides is the value that gets passed, so the
    # not-None check IS the narrowing -- there is no path on which
    # `serve_forever` sees a POSIX `None` or `serve_forever_unix` a
    # Windows one. An election that returned neither served nothing and
    # exited 0 silently before this branch existed; it now dies audibly,
    # which is what `main`'s STEP 0 guard is for.
    if elected.first_handle is not None:
        ctx.serve_forever(elected.first_handle)
    elif elected.listen_socket is not None:
        ctx.serve_forever_unix(elected.listen_socket)
    else:
        raise election.ElectionError(
            f"election returned no endpoint to serve for {elected.endpoint!r}"
        )
    return 0


def _spawn_epoch_from_env() -> "float | None":
    raw = os.environ.get(telemetry.SPAWN_EPOCH_ENV)
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def _record_own_boot(
    spawn_epoch: "float | None", listener_at: float, repo_root: Path
) -> None:
    if spawn_epoch is None:
        return
    try:
        from coordinator_core.bounded_io import run_bounded

        now = time.time()
        # Bounded: a frozen C: must not hold the first answer behind a telemetry row.
        run_bounded(
            f"boot-timing:{repo_root}",
            lambda: telemetry.record_server_boot(
                listener_secs=listener_at - spawn_epoch,
                ready_secs=now - spawn_epoch,
                pid=os.getpid(),
                engine_root=repo_root,
            ),
            deadline=_BOOT_TIMING_DEADLINE_SECS,
            default=None,
        )
    except Exception as exc:  # noqa: BLE001 -- see docstring
        print(f"[warm-server] failed to record boot timing: {exc!r}", file=sys.stderr)


def _preload_op_registry() -> None:
    """Import the whole op registry in this process.

    NO BOOT CALLER: the pool worker's initializer does not call it, because a full registry is
    ~1.0s of CPU warm and several seconds on cold bytecode in EACH worker, against ~50-80ms for
    the op a first dispatch actually needs (`ipc.get_op_handler`'s targeted lookup). Kept for the
    callers and tests that want a fully populated registry.

    `_run_dispatch` imports `coordinator_core.ipc.dispatch_message`
    function-locally, and the registry populates through it on first
    dispatch — inside the server, cached in `sys.modules` thereafter. That
    is ~316 `coordinator_core.ops.*` modules landing on the critical path of
    whichever caller happens to arrive first. Measured on the published
    mirror, 2026-08-19: **first dispatch 703 ms, every subsequent dispatch
    ~3 ms**.

    A one-time cost per server GENERATION, not per server lifetime — and
    generations are not rare. `skew.compute_client_token` keys on the
    published engine's build stamp (`coordinator_core/_engine_stamp`), so
    the token rotates once per publish round, not per commit -- a live
    (unstamped) working tree instead raises `UnstampedEngineRootError`
    from `compute_client_token`, which `_token_is_stale`'s bare except
    turns into "not stale" (see that method's docstring). Either way each
    new generation re-presents that 703 ms to its first caller. A server
    that is evicted early can spend most of its life having served
    warm-up.

    Moving it here puts it on a process nobody is waiting for, which is the
    entire point of having a resident server. The pipe is already bound by
    `election.elect` above, so a client arriving mid-preload waits exactly
    what it would have waited inside the dispatch — no caller is made worse
    off, and every caller after the first is made better.

    NEGATIVE-SPEC:
      - Runs AFTER the election, never before: a process that lost has
        nothing to serve and must not pay 700 ms to discover that.
      - Best-effort. A failed preload is a slow first dispatch, not a dead
        server, so this never raises past the caller — the registry will
        simply populate on first dispatch exactly as it did before.
      - Does NOT dispatch anything. Importing is what populates the
        registry (registration is an import side effect); a synthetic
        warm-up request would also mutate telemetry's served counts and
        make `served_count` lie about real traffic.

    EAGER, DELIBERATELY (2026-08-22): calls `coordinator_core.ops._eager_import_all()`
    directly rather than a bare `import coordinator_core.ops`. Under the lazy-only
    package (`ops/__init__.py` no longer eager-imports anything at package-init
    time), a bare import registers NOTHING and raises nothing — the except branch
    below never fires, nothing is printed, and this preload silently becomes a
    no-op while the server reports healthy. The warm server is the ONE caller in
    this repo that legitimately wants a full eager registry: a long-lived process
    serving arbitrary ops, the precise case the lazy channel was carved AROUND
    rather than for (see `op_census/spawn_bearing_ops.py`'s census enumerators for
    the same pattern). Do not revert this to a bare import.
    """
    try:
        import coordinator_core.ops as _ops_pkg

        _ops_pkg._eager_import_all()  # noqa: SLF001 -- the one legitimate eager caller, see docstring above
        from coordinator_core.ipc import dispatch_message  # noqa: F401
    except Exception as exc:  # noqa: BLE001 -- a slow first call beats no server
        print(f"[warm-server] op-registry preload failed: {exc!r}", file=sys.stderr)


def _prewarm_emit_chain() -> None:
    """Import the engine-ask emit chain off the critical path of a pool worker's first submission.

    The registry preload stops at op modules; the emit's function-local imports (~800 modules)
    landed inside the submit hook's 9.6 s emit budget, and on a contended disk a fresh worker's
    first `{ask}` outran it with ~400 ms of CPU. A background thread, so a job never waits on
    modules it does not use; one that does blocks on the in-flight import instead of starting cold.
    """
    import importlib
    import pkgutil

    try:
        import coordinator_core.ops.dispatch_emit as emit_pkg

        for mod in pkgutil.iter_modules(emit_pkg.__path__):
            if mod.name != "tests":
                importlib.import_module(f"{emit_pkg.__name__}.{mod.name}")
        importlib.import_module("coordinator_core.hooks.submit_engine_ask")
        for name in _PREWARM_BUG_BLITZ_MODULES:
            importlib.import_module(name)
    except Exception as exc:  # noqa: BLE001 -- a cold first emit beats a dead worker
        print(f"[warm-server] emit-chain prewarm failed: {exc!r}", file=sys.stderr)
    try:
        # schedule_refresh owns a daemon rebuild thread, so this never builds on the caller's thread.
        from coordinator_core.ops.dispatch_emit import test_import_table

        test_import_table.schedule_refresh(_engine_clone_root())
    except Exception as exc:  # noqa: BLE001 -- an emit with no table widens nothing
        print(f"[warm-server] test-import-table prewarm failed: {exc!r}", file=sys.stderr)
    try:
        # Load the persisted reverify test indexes of the most recently scanned repos into this worker's memory,
        # so the worker's first review.reverify list call is a repeat call.
        from coordinator_core.ops.review_tripwires import warm_recent_indexes

        warm_recent_indexes(_engine_clone_root())
    except Exception as exc:  # noqa: BLE001 -- the op loads the index itself when this fails
        print(f"[warm-server] test-index prewarm failed: {exc!r}", file=sys.stderr)


def _process_entry() -> int:
    """Spawned-process entry: drop inherited test-only variables and spawner identity, then boot. Kept out
    of `main()` so an in-process call from a test never rewrites the test's environment."""
    global _boot_stage
    try:
        _boot_stage = "scrub-test-env"
        scrub_test_env()
        _boot_stage = "scrub-spawner-identity"
        scrub_spawner_identity()
        _boot_stage = "windowless-install"
        from coordinator_core.spawn_policy import windowless  # noqa: PLC0415 -- console-less root: every child spawns hidden

        windowless.install()
        _boot_stage = "main"
        code = main()
    except Exception as exc:  # noqa: BLE001 -- record, then die audibly
        _note_boot_death(_boot_stage, f"{type(exc).__name__}: {exc}", 1)
        raise
    if code:
        _note_boot_death(_boot_stage, f"main returned {code}", code)
    return code


if __name__ == "__main__":
    sys.exit(_process_entry())
