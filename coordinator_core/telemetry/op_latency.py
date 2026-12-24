"""
coordinator_core.telemetry.op_latency — durable per-op wall-clock record.

Purpose: the engine records per-op wall-clock nowhere, ever (2026-08-08 static
sweep of state/handoffs/2026-08-08-engine-fails-the-load-norm.md) — dispatch_message
times nothing, cc_invoke.py enforces timeout budgets without measuring elapsed, and
the only existing timing site (coordinator_core.benchmarks.timer.time_invocation)
is harness-only with a durable sink that does not exist on disk. This module is the
real-traffic measurement instrument the load-norm investigation was granted (PM
grant, not a remedy) — it records facts about every op invocation so they can later
be joined against docs/wiki/machine-load-norm.md's ambient-load claim. It performs
NO remediation: no timeout is read or changed here.

Sink path: <session hub>/logs/op-latency.jsonl — the
established untracked-log home (logs/agent-audit.jsonl already lives there; see
coordinator_core.hooks.agent_completion_log for the sibling writer this module's
append discipline was checked against, tightened to a single atomic os.write of a
pre-encoded line rather than a buffered file-object append, per this module's own
concurrency requirement below).

Negative-spec (hard-won):
    - Never breaks dispatch. record_op_latency() and record_op_started() both
      swallow every exception — unwritable dir, full disk, permission error —
      to a debug log; a telemetry defect must never fail a peer's op. Mirrors
      the import-time _warn_on_near_miss_timeout_env try/except pattern in
      coordinator_core.ipc.
    - No read-modify-write, no lock file: concurrency safety comes from a single
      os.write() of one pre-encoded ``line + "\\n"`` via
      coordinator_core.atomic_append.append_line — plain O_APPEND on POSIX
      (genuinely atomic for a single small write there), but NOT plain
      O_APPEND on Windows, where the CRT only emulates append via seek-then-
      write and two processes can silently clobber each other's line (see
      that module's docstring for the reproduced failure and the
      CreateFileW/FILE_APPEND_DATA fix it uses instead). The completion row
      is a second, independent append — never a mutation of the started row;
      there is no read-modify-write "close out" step anywhere in this module.
    - "timeout" outcome means the CALLER gave up, not that the handler stopped —
      see coordinator_core.ipc's DISPATCH_TIMEOUT_SECS negative-spec: a client-side
      timeout does not cancel a blocking-sync handler thread, which keeps running
      to completion (and can still commit) after the caller unblocks.
    - Kill switch: COORDINATOR_OP_LATENCY_DISABLE=1 hard-disables recording,
      checked first and cheaply (single os.environ.get). Default is ON — the
      point is capturing ambient traffic without asking every peer to opt in.
      Applies identically to BOTH row kinds (started and complete).
    - Cheap: no heavy imports at module import time (json/os/time are stdlib and
      already paid for elsewhere on this hot path); no corpus walk, no process
      spawn, no live-session resolution. Budget: well under 1ms. The
      correlation id (below) is built from os.getpid() + time.perf_counter_ns()
      — no uuid import, since uuid4's os.urandom call is measurably heavier
      than a monotonic counter read and this sits on the same hot path.
    - Vanished vs timed-out (the reconcile-hazard distinction this row kind
      exists for): a "started" row with no matching "complete" row means the
      invocation VANISHED — the process was killed (most likely by a
      client-side ``subprocess.run(timeout=)`` in cc_invoke) before it ever
      reached the ``finally`` block that writes the completion row. This is
      DISTINCT from a "complete" row with ``outcome: "timeout"``, which means
      the caller gave up waiting but the handler kept running and MAY STILL
      COMMIT (see the "timeout" outcome note above). Both are reconcile
      hazards an operator must treat differently: a vanished invocation left
      no completion row at all, so whether it committed is unknown from this
      sink alone; a timed-out-but-complete invocation has a recorded outcome
      and elapsed time. Only the second was visible before this row kind was
      added — pairing "started" against "complete" by ``corr_id`` is what
      makes the first population countable instead of merely inferred.
    - Row kind and backward reading: every row now carries an explicit
      ``"kind"`` field, ``"started"`` or ``"complete"``. Rows already on disk
      before this field existed have no ``"kind"`` key at all — readers MUST
      treat an absent ``"kind"`` as ``"complete"`` (every pre-existing row was
      written by the single old code path, which only ever recorded finished
      invocations). A reader must never treat a missing ``"kind"`` as
      ``"started"``.
    - Never restore an early ``return`` on a falsy ``repo_root`` in
      ``_write_entry``. A None ``repo_root`` means the JSON-RPC envelope
      carried no ``_origin_worktree`` (see ``ipc.resolve_request_repo``) — it
      does NOT mean the invocation happened outside a repo, and dropping the
      row on that condition makes the op invisible rather than making the
      instrument cheaper. Measured case: ``hooks.postuse_advisory_dispatch``
      fires on every PostToolUse ``Write|Edit|MultiEdit|NotebookEdit|Agent``
      and recorded ZERO rows in 85 hours under the old drop-on-None behavior
      — absent from every ranking built on this ledger while plausibly the
      single largest engine consumer. An instrument with a silent blind spot
      cannot support the kill disposition's budget rule
      (docs/wiki/cost-budgets-and-the-kill-disposition.md: measurement
      answers "does this fit"). ``_write_entry`` now falls back to
      ``Path.cwd()`` instead and stamps ``repo_key_source`` so the row is
      still written, just flagged as lower-confidence attribution — see
      ``repo_key_source`` below.
    - ``repo_key_source`` (``"envelope"`` or ``"cwd"``): every row carries
      this field. ``"envelope"`` means ``repo_key`` came from a repo_root the
      caller of ``_write_entry`` supplied explicitly; ``"cwd"`` means no
      repo_root was supplied at all and the sink was resolved from THIS
      process's own working directory instead — the row is real, but the
      repo attribution is inferred, not asserted by the caller. Analysis
      joining rows across repos should treat ``cwd``-sourced rows as
      lower-confidence attribution.

      As of C7 (2026-08-20-a-refusal-cannot-exit-zero), "explicit" above
      covers two upstream cases that both read as ``"envelope"`` here, by
      design: the caller's own ``_origin_worktree`` (worktree-scoped ops), OR
      ``coordinator_core.ipc.resolve_caller_cwd``'s ``_caller_cwd`` envelope
      field (a "none"-scoped op, which never carries ``_origin_worktree`` —
      see ``invoke.__main__.main``'s ``WORKTREE_SCOPED_OPS`` gate). Both are
      the CALLER's own process cwd/worktree, asserted at the point the
      request was built, never THIS (possibly warm-server) process's cwd —
      the distinction this field exists to preserve is caller-asserted vs
      locally-inferred, not which envelope field carried it. Without the
      second case, a "none"-scoped op served warm fell through to this
      module's own ``Path.cwd()`` fallback, which in a warm pool worker is
      the SERVER's cwd (the klabauter clone) — attributing every such row to
      the wrong repo while reading as ordinary ``"cwd"``-sourced telemetry,
      corrupting the very denominator the warmth sweeps measure.

    - Pairing reader staleness (C2 / AC3): ``pairing_summary``'s
      ``staleness_cutoff_secs`` default (see that function) is derived from
      ``coordinator/bin/lib/cc_invoke.py``'s own ``_op_timeout_ceiling``:
      ``max(FLOOR=10, engine_budget(op)=DISPATCH_TIMEOUT_SECS default 30 +
      MARGIN=10) == 40`` seconds — the longest a client-side
      ``subprocess.run(timeout=)`` waits before killing the child for any op
      that has not overridden its budget. A "started" row younger than that
      is simply an invocation still in flight, not a vanished one.

Spec backlink: state/handoffs/2026-08-08-engine-fails-the-load-norm.md
               docs/wiki/machine-load-norm.md
"""

from __future__ import annotations

import collections
import json
import os
import queue
import sys
import threading
import time
from pathlib import Path
from typing import Optional

from coordinator_core import atomic_append
from coordinator_core.session_hub_path import hub_for_common
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from logging import Logger

_DISABLE_ENV = "COORDINATOR_OP_LATENCY_DISABLE"

#: Execution routes a logical op can take. THE one place this set is stated
#: (AC6c, docs/plans/2026-08-19-the-fired-path-reaches-the-engine.md § C12).
#:
#: The invariant AC6c needs is MUTUAL EXCLUSION PER LOGICAL OP, not writer
#: ownership: a given op takes exactly one of these routes, never two. Writer
#: ownership alone does not hold the line -- a call that goes over `http` while
#: a shim also calls `ipc.dispatch_from_hook` emits a second
#: `record_op_started`/`record_op_latency` pair however careful each writer is,
#: and that double-count corrupts the traffic census the warm-engine win figures
#: are derived from. Cross-process is the gap: `dispatch_message` is already the
#: sole chokepoint WITHIN a process, so nothing below this line is about
#: double-counting inside one interpreter.
#:
#: Ownership rule, once exclusion holds: the process that EXECUTES the op owns
#: the record. In-process route -> the caller's own hook process; http route ->
#: the warm server.
IN_PROCESS = "in_process"
WARM_SERVER = "warm_server"
HTTP_SERVER = "http_server"
EXECUTION_ROUTES = frozenset({IN_PROCESS, WARM_SERVER, HTTP_SERVER})

ROUTE_ENV = "COORDINATOR_EXECUTION_ROUTE"


def execution_route() -> str:
    """Route the CURRENT process executes ops under.

    Defaults to ``IN_PROCESS``, which is what every caller that has not
    declared itself a server is. Never raises and never rejects: an
    unrecognised value degrades to ``IN_PROCESS`` rather than failing a peer's
    op, per this module's never-breaks-dispatch contract. A wrong route label
    costs one mislabelled census row; a raise here costs the op.
    """
    declared = os.environ.get(ROUTE_ENV)
    return declared if declared in EXECUTION_ROUTES else IN_PROCESS


#: Invocation ORIGIN — what kind of caller produced this row. Orthogonal to
#: `route` above, which records the TRANSPORT (which process served the op) and
#: says nothing about the nature of the caller. Both ship: a warm-server row and
#: a benchmark row are different facts, and neither answers the other's question.
#:
#: Why this exists (the contamination the census could not see): `ping` recorded
#: 10,832 completions in seven days, none of them production traffic — five
#: benchmark modules (`benchmarks/floor.py`, `harness.py`, `interleave.py`,
#: `concurrency_probe.py`, `op_fixtures.py`) time it as the engine's bare-invoke
#: floor. Before this field, an in-process test dispatch and a real one were
#: indistinguishable on disk, so EVERY completion count used to convict an op
#: was contaminated by an unknown amount. Measured 2026-08-25 against the live
#: sink: `route` and `source_path` both describe transport, and exactly 9 rows in
#: a 29,596-row generation carried a fixture-shaped `t_start` — so no read-time
#: heuristic could recover origin either. It has to be written down at the sink.
PRODUCTION = "production"
TEST = "test"
BENCHMARK = "benchmark"
INVOCATION_ORIGINS = frozenset({PRODUCTION, TEST, BENCHMARK})

# Readers are told "treat absent origin as
# unknown, never as production" but had nothing to spell that with, and
# `entry.get("origin", PRODUCTION)` is the tempting wrong reach given this
# module's own default direction. This is what a READER substitutes for a
# missing "origin" key on a pre-existing row -- the writer (invocation_origin
# above) never returns it and never will. Deliberately NOT added to
# INVOCATION_ORIGINS: that frozenset gates what a caller may DECLARE, and
# nobody may declare themselves unknown.
UNKNOWN = "unknown"

_NON_PRODUCTION_ORIGINS = frozenset({TEST, BENCHMARK})

#: A harness declares its own origin here; benchmark runners set it to
#: `BENCHMARK`. Same env-var-not-import discipline as ROUTE_ENV: this module is
#: on the dispatch hot path and must not import a harness to ask what it is.
ORIGIN_ENV = "COORDINATOR_INVOCATION_ORIGIN"

_PYTEST_ENV = "PYTEST_CURRENT_TEST"


def invocation_origin() -> str:
    """Origin of the invocation the CURRENT process is recording.

    Precedence: an explicit ``ORIGIN_ENV`` declaration wins; otherwise a live
    ``PYTEST_CURRENT_TEST`` (pytest genuinely running in THIS interpreter)
    means ``TEST``; otherwise ``PRODUCTION``.

    Defaults to ``PRODUCTION`` deliberately, and this is the one place the
    default direction is arguable. An unrecognised or absent declaration reads
    as production traffic, so a harness that forgets to declare itself
    CONTAMINATES rather than disappears. The alternative default hides real ops
    from their own census, which is the worse failure: an over-counted op is
    visibly wrong to anyone who reads the row, an absent one is invisible to
    everyone (see this module's `repo_key_source` fallback for the same call
    made the same way, and the 85-hour blind spot that motivated it).

    # Is inherited as
    # an env-var SNAPSHOT at spawn time, not live-linked to the parent. A
    # long-lived process (a warm server, most concretely) booted by a test
    # fixture keeps that stale env var baked in for its entire life; if it
    # later serves genuine interactive traffic -- exactly what
    # `route=warm_server` exists to describe -- every row it writes would
    # still read TEST, silently deleting real traffic from the production
    # census. That is the same invisible-to-everyone failure this function's
    # PRODUCTION default claims to avoid, just reached via a stale
    # declaration rather than an absent one. Gating on `"pytest" in
    # sys.modules` as well as the env var means only a process where pytest
    # is ACTUALLY running reads as TEST; a spawned/forked child that merely
    # inherited the env var but never imported pytest reads as PRODUCTION.

    Never raises, per the never-breaks-dispatch contract: two `os.environ.get`
    calls, one dict-membership check against `sys.modules` (no import --
    `sys` is always already loaded), well inside this module's sub-1ms budget.
    """
    declared = os.environ.get(ORIGIN_ENV)
    if declared in INVOCATION_ORIGINS:
        return declared
    if os.environ.get(_PYTEST_ENV) and "pytest" in sys.modules:
        return TEST
    return PRODUCTION


def double_routed_corr_ids(entries) -> set:
    seen: dict = {}
    doubled = set()
    for entry in entries:
        corr_id = entry.get("corr_id")
        route = entry.get("route")
        if corr_id is None or route is None:
            continue
        prior = seen.setdefault(corr_id, route)
        if prior != route:
            doubled.add(corr_id)
    return doubled


_logger = None


def _log() -> Logger:
    global _logger
    if _logger is None:
        import logging
        _logger = logging.getLogger(__name__)
    return _logger


def _sink_path(git_common_dir_path: Path) -> Path:
    return hub_for_common(Path(git_common_dir_path)) / "logs" / "op-latency.jsonl"


def tail_entries(path, *, tail_bytes: int, max_rows: int):
    window: "collections.deque" = collections.deque(maxlen=max_rows)
    try:
        size = path.stat().st_size
        with open(path, "rb") as fh:
            start = max(0, size - tail_bytes)
            if start:
                fh.seek(start)
                fh.readline()
            for raw_line in fh:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line.decode("utf-8", errors="replace"))
                except (json.JSONDecodeError, ValueError):
                    continue
                if isinstance(entry, dict):
                    window.append(entry)
    except OSError:
        return [], False
    return list(window), size > tail_bytes


def sink_generations(repo_root: Path) -> list:
    """The op-latency sink plus its rotated generations, NEWEST-FIRST.

    Promoted out of ``coordinator_core.telemetry.cost_census._sink_paths``
    (2026-08-19, plan ``2026-08-19-warm-engine-gets-an-honest-instrument``
    C1) to a supported surface beside the ``_sink_path`` it wraps.
    ``cost_census._sink_paths`` is now a thin call-through to this function
    so its existing (newest-first) output shape and every existing caller
    are unchanged.

    Walks ``log_rotation.py``'s naming convention (``X.jsonl``,
    ``X.1.jsonl``, ...) read-only — does not import or call into that
    module. Returns only generations that exist on disk (``is_file()``),
    resolved relative to ``repo_root`` via ``git_common_dir``. Returns an
    empty list rather than raising if the git common dir cannot be
    resolved — this is a reader over a sink several live processes are
    appending to, never a source of truth for repo identity.
    """
    from coordinator_core.lifecycle import git_common_dir

    try:
        common_dir = git_common_dir(repo_root)
    except (RuntimeError, OSError):
        return []

    sink = _sink_path(common_dir)
    paths = [sink]
    stem, suffix = sink.stem, sink.suffix
    generation = 1
    while True:
        candidate = sink.with_name(f"{stem}.{generation}{suffix}")
        if not candidate.is_file():
            break
        paths.append(candidate)
        generation += 1
    return [p for p in paths if p.is_file()]


_CALLER_SKIP_PREFIXES = (
    "coordinator_core.telemetry.op_latency",
    "coordinator_core.ipc",
    "asyncio",
)

_CALLER_WALK_MAX_FRAMES = 20


def caller_module() -> Optional[str]:
    """Best-effort dotted module name of the invoking module/entry point.

    SUPERSEDED AS THE PRIMARY ATTRIBUTION PATH BY C15
    (2026-08-25-reconcile-open-comes-back-under-the-bar). C1's own docstring
    (below, kept for provenance) staked attribution entirely on this walk;
    measured 2026-08-26 against the live sink it delivered 70% "carrying a
    caller" against a 95% bar while only 11% of rows actually resolved to a
    call site -- the remaining 89% of "attributed" rows read the useless
    literal ``"__main__"``. C15 restates the AC as 100% by construction: every
    KNOWN `dispatch_message` call site now declares its own identity via that
    function's `caller` parameter (the seam `dispatch_message`'s own
    docstring names), and this function is retained ONLY as the fallback for
    a caller that does not (or cannot) pass one -- an unattributed row still
    stays unattributed rather than fabricating an identity, per this
    function's own long-standing contract below.

    Caller provenance (why C1 exists): `dispatch_message` is the SOLE
    process-level dispatch chokepoint (see its own docstring), so its one
    `record_op_started`/`record_op_latency` call site cannot distinguish a
    CLI invocation (`coordinator_core.invoke.__main__`) from a direct-import
    dispatch (a non-op module calling `dispatch_message` in-process) from
    a warm-server pool worker -- 63 of 65 `handoff.reconcile_open` rows
    carried no attribution at all before this. Walking the call stack from
    inside the dispatch chokepoint is the only way to answer "who fired
    this" without threading a new parameter through every existing caller
    (out of C1's `writes:` scope) -- see `_CALLER_SKIP_PREFIXES` for which
    frames are the chokepoint's own plumbing rather than the answer.

    ``__spec__.name`` preferred over ``__name__`` (C15): a module executed as
    the process entry point (``python -m coordinator_core.invoke``) runs with
    ``__name__ == "__main__"`` in its own frame -- a correct answer to "which
    module" and a useless one to "which call site", and the single largest
    contributor to the 89% `__main__` population C15 measured. `__spec__` (set
    by the import machinery whenever a module was located via a spec -- true
    for both a normal import and a ``-m`` entry point, absent only for a
    frame with no import machinery behind it, e.g. code executed via `exec`)
    carries the REAL dotted module name in `__spec__.name` regardless of how
    that frame's own `__name__` reads. Falls back to `__name__` when `__spec__`
    is absent, not `None`, so this is a strict widening of what resolves, not
    a narrowing of any previously-working case.

    Traced shape for an event-loop-mediated caller (e.g.
    ``loop.run_until_complete(dispatch_message(msg))``): the frame that
    calls `dispatch_message` does not itself appear directly above this
    function's frame -- several `asyncio.tasks`/`asyncio.base_events` frames
    interpose while the loop schedules and resumes the coroutine. Skipping
    the `asyncio` prefix (rather than only this module's own) is what lets
    the walk reach past that scheduling machinery to the real caller.

    Returns the first frame's resolved module name that is not itself
    skipped, or ``None`` if the walk is exhausted (`_CALLER_WALK_MAX_FRAMES`)
    or the module cannot be determined -- never a free-text label, and never
    a guess: an unattributed row stays unattributed rather than fabricating
    an identity for it.

    Never raises: `sys._getframe(1)` raising ``ValueError`` (called with no
    caller on the stack -- effectively unreachable in real use, but
    defensive per this module's never-breaks-dispatch contract) is caught
    and treated as unknown. Pure frame-object attribute reads, no stat, no
    filesystem walk, no import -- well inside the module's sub-1ms budget.
    """
    try:
        frame = sys._getframe(1)
    except ValueError:
        return None
    depth = 0
    while frame is not None and depth < _CALLER_WALK_MAX_FRAMES:
        spec = frame.f_globals.get("__spec__")
        spec_name = getattr(spec, "name", None)
        name = spec_name if isinstance(spec_name, str) else frame.f_globals.get("__name__")
        if isinstance(name, str) and not any(
            name == prefix or name.startswith(prefix + ".") for prefix in _CALLER_SKIP_PREFIXES
        ):
            return name
        frame = frame.f_back
        depth += 1
    return None


def new_correlation_id() -> str:
    return f"{os.getpid()}-{time.perf_counter_ns()}"


_PROCESS_CLOCK_RESOLUTION_MS: Optional[float] = None


def process_clock_resolution_ms() -> Optional[float]:
    """Empirically discovered tick size of ``time.process_time()``, in ms.

    ``time.get_clock_info("process_time").resolution`` is NOT trustworthy on
    Windows: CPython reports the underlying API's nominal 100ns FILETIME
    unit, not `GetProcessTimes`'s own observed granularity -- which this
    module's own sink shows is 15.625 ms (1/64 s) in practice. Across the
    `kind: process_time` population, every one of ~104 distinct non-zero
    values is an exact multiple of 15.625 ms
    (docs/plans/2026-08-29-a-zero-is-under-one-tick-not-unmeasured.md
    § Problem). Trusting the reported constant would hard-code the wrong
    figure for the very platform it claims to describe -- and the fleet
    floor is a MacBook, where the real tick differs again. So this reports the
    tick empirically rather than assume either platform's number.

    OBSERVED, NEVER PROBED -- and the difference is not a style choice. An
    earlier shape busy-polled `time.process_time()` until it advanced and
    recorded that delta. It was correct and it was a defect: `process_time`
    advances only while the process BURNS CPU, so the poll must spin hot to
    make progress, and one tick of spin (~15.625 ms here) landed on the
    dispatch hot path of every cold process -- most callers are one-shot
    (`invoke/__main__`, hook shims, pool workers), so "once per process" was
    once per dispatch in the traffic shape that dominates. Project CLAUDE.md
    § Load norm forbids exactly that: never build a mechanism that occupies a
    box shared with ~50 peers. Note also why the obvious repair does not
    work -- inserting a sleep to yield the CPU stops the clock advancing at
    all, so the loop would spin to its own cap and return None every time.

    So nothing is probed. `note_observed_process_ms` is fed each row's own
    already-computed `process_ms` by `record_op_process_time`, and this
    returns the smallest non-zero value this process has seen. On a quantized
    clock that smallest non-zero observation IS the tick, reached for free
    from measurements the caller was taking anyway: no spin, no added syscall,
    no cache file, and nothing at all on the hot path beyond one comparison.

    Returns ``None`` until this process has recorded a non-zero row -- an
    unobserved resolution is honestly unmeasured, matching this module's
    `spawns`-omission convention: a null is "not counted", never "0". The
    only reader is `op_budget_breaches`' self-assessment; `process_time` rows
    carry no per-row copy. A consumer needing the tick for sink rows derives
    it from the population (every non-zero value is a multiple of it).
    """
    return _PROCESS_CLOCK_RESOLUTION_MS


def note_observed_process_ms(process_ms: Optional[float]) -> None:
    global _PROCESS_CLOCK_RESOLUTION_MS
    try:
        if process_ms is None or process_ms <= 0:
            return
        current = _PROCESS_CLOCK_RESOLUTION_MS
        if current is None or process_ms < current:
            _PROCESS_CLOCK_RESOLUTION_MS = float(process_ms)
    except Exception:
        pass


_made_parents: set = set()


def _ensure_parent(parent: Path) -> bool:
    """True once ``parent`` exists; False when the makedirs overran the append deadline.

    Steady state is a set lookup, no disk call. A miss runs makedirs under
    ``bounded_io.run_bounded`` so a wedged disk drops the line instead of holding
    the handler thread.
    """
    if parent in _made_parents:
        return True
    from coordinator_core import bounded_io

    def _make() -> bool:
        os.makedirs(parent, exist_ok=True)
        return True

    if not bounded_io.run_bounded(key=str(parent), fn=_make, default=False):
        return False
    _made_parents.add(parent)
    return True


#: Rows waiting for this process's writer thread; None where a row is written before the call returns.
_DEFERRED: "Optional[queue.Queue]" = None
_DEFERRED_MAX = 1000


def defer_writes() -> None:
    """From now on a thread of its own looks up the sink and writes this process's rows. For a resident
    process that owes a caller an answer: the lookup has no time limit, and a stalled drive held finished
    guard verdicts back until their callers gave up. Rows past `_DEFERRED_MAX`, and those left when the process
    ends, are lost: rows only wait there while the drive stalls, and a restart must not wait for that drive."""
    global _DEFERRED
    if _DEFERRED is not None:
        return
    rows: queue.Queue = queue.Queue(maxsize=_DEFERRED_MAX)

    def _write() -> None:
        while True:
            _store_entry(*rows.get())

    threading.Thread(target=_write, name="op-latency-writer", daemon=True).start()
    _DEFERRED = rows


def _write_entry(entry: dict, repo_root: Optional[Path]) -> None:
    try:
        if os.environ.get(_DISABLE_ENV) == "1":
            return

        entry["route"] = execution_route()
        entry["origin"] = invocation_origin()

        key_source = "envelope"
        if repo_root is None:
            # A None repo_root means the JSON-RPC envelope carried no
            # `_origin_worktree` (see ipc.resolve_request_repo) — it does NOT mean
            # the invocation happened outside a repo. Dropping the row here made
            # every such op invisible to this instrument: `hooks.postuse_advisory_dispatch`
            # fires on every PostToolUse Write|Edit|MultiEdit|NotebookEdit|Agent and
            # recorded ZERO rows in 85 hours, so it was absent from every ranking
            # built on this ledger while plausibly being the single largest consumer.
            # A blind instrument cannot support the kill disposition's budget rule
            # (docs/wiki/cost-budgets-and-the-kill-disposition.md: measurement answers
            # "does this fit"), so fall back to the process cwd rather than dropping.
            # Zero-spawn: git_common_dir resolves by pure-Python upward walk and is
            # lru_cached — see its docstring's "hot path may treat this as zero-spawn".
            try:
                repo_root = Path.cwd()
            except OSError:
                return
            key_source = "cwd"
        if _DEFERRED is None:
            _store_entry(entry, repo_root, key_source)
        else:
            _DEFERRED.put_nowait((entry, repo_root, key_source))
    except Exception:  # noqa: BLE001 -- a full queue drops the row
        pass


def _store_entry(entry: dict, repo_root: Path, key_source: str) -> None:
    try:
        from coordinator_core.lifecycle import git_common_dir

        try:
            common_dir = git_common_dir(repo_root)
        except (RuntimeError, OSError):
            return

        sink = _sink_path(common_dir)
        entry = dict(entry)
        entry["repo_key"] = str(common_dir)
        entry["repo_key_source"] = key_source

        line = json.dumps(entry, separators=(",", ":")) + "\n"
        encoded = line.encode("utf-8")

        try:
            if not _ensure_parent(sink.parent):
                return
        except OSError:
            return

        from coordinator_core.telemetry.log_rotation import rotate_on_cadence_detached

        rotate_on_cadence_detached(sink.parent)
        _append_line(sink, encoded)
    except Exception:
        try:
            _log().debug(
                "coordinator_core.telemetry.op_latency: _write_entry failed for op %r",
                entry.get("op") if isinstance(entry, dict) else None, exc_info=True,
            )
        except Exception:
            pass


def _append_line(sink: Path, encoded: bytes) -> None:
    # A completion row closes its started row, so a stalled sink must not strand the pair.
    # Keyed off the encoded line so the two-argument signature (test guards wrap it) stays.
    atomic_append.append_line_bounded(sink, encoded, retain=b'"kind":"complete"' in encoded)


def record_op_latency(
    *,
    op: str,
    t_start: float,
    elapsed_ms: float,
    outcome: str,
    repo_root: Optional[Path] = None,
    sid: Optional[str] = None,
    corr_id: Optional[str] = None,
    caller: Optional[str] = None,
    error_code: Optional[int] = None,
    error_kind: Optional[str] = None,
    restored: Optional[int] = None,
    adopted: Optional[int] = None,
    remint: Optional[bool] = None,
    blocked_leg: Optional[str] = None,
) -> None:
    """Append one JSON line recording a single op invocation's wall-clock cost.

    ``blocked_leg`` (`<relpath>::<func>` of the op thread's innermost
    coordinator_core frame at the stall snapshot) is written only when given:
    a pool-deadline `timeout` row names where the op was stuck.

    Record shape:
        {"op": str, "t_start": float epoch, "elapsed_ms": float,
         "outcome": "ok"|"error"|"timeout", "pid": int, "sid": str|null,
         "repo_key": str|null, "repo_key_source": "envelope"|"cwd",
         "kind": "complete", "corr_id": str|null, "caller": str|null,
         "error_code": int|null, "error_kind": str|null,
         "restored": int|null, "adopted": int|null, "remint": bool|null}

    ``restored``/``adopted``/``remint`` (2026-09-12, review:
    overengineering-reviewer F4) are additive and optional in the same way
    as ``corr_id``/``caller`` — default ``None``, existing callers
    unaffected. They exist for `p4/shelve.py::ShelveOutcome`'s own
    same-named fields, which were built for this call and previously never
    reached it (`push_outstanding.py::_p4_leg_execute`).

    ``error_code`` is the JSON-RPC ``error.code`` when the response carried
    one, and it is what makes the ``outcome == "error"`` population READABLE.
    Without it every failure class collapses into one undifferentiated bucket:
    a real handler failure, a caller dialling an op the registry does not serve
    (``-32601`` METHOD_NOT_FOUND), and a caller dialling an op that was
    deliberately KILLED all record identically. That is not hypothetical -- on
    2026-08-26 a filed P1 quoted "9.6% error" as one number across a fleet, and
    splitting it required probing a LIVE registry with `get_op_handler`,
    because the number on disk could not answer it. Two thirds of that
    population turned out to be callers dialling names that do not exist.
    → docs/research/2026-08-26-the-ceremony-budget-is-spent-on-one-git-status.md

    ``error_kind`` is the failure's IDENTITY -- an exception class name, or a
    bounded leading slice of the JSON-RPC error message -- and it is what makes
    ``error_code`` actionable rather than merely non-null. ``-32603 Internal
    error`` is the modal code and it names nothing: on 2026-08-27 the whole
    ``review_trail.write`` failure population (1974 of 3764 calls, 52.4%) and
    the whole ``queue.append`` one (150 of 918) had to be reproduced by hand
    against a live engine to learn what they were, because neither the code nor
    a message survived anywhere on disk. An op that fails thousands of times
    and records only THAT it failed is an instrument nobody can read, which is
    the same defect one layer down from an instrument nobody calls
    (``warm_health_signal``'s own docstring records the first).

    Bounded to ``_ERROR_KIND_MAX_CHARS`` and never the full message: a message
    can carry a path, a range, or a caller's parameter values, and this sink is
    a shared append-only file read by every peer on the box.

    Additive and defaulting to ``None`` for the same reason ``corr_id`` and
    ``caller`` are: a caller that predates it is unaffected, and an older row
    on disk simply lacks the key.

    ``outcome`` "timeout" means the CALLING side gave up waiting — it does NOT
    mean the op handler stopped running (see module docstring negative-spec).

    ``corr_id``, when provided, is the same id passed to the paired
    ``record_op_started`` call for this invocation — see that function and
    the module docstring's "Vanished vs timed-out" note for why the two rows
    need to be joinable. Optional and defaults to None so existing callers
    that predate the started-row instrument are unaffected; this is the ONLY
    signature change made to this function, and it is purely additive.

    ``caller``, when provided, is the invoking module/entry point (see
    `caller_module`) -- optional and additive in the same way as ``corr_id``,
    defaulting to ``None`` so pre-C1 callers are unaffected.

    Resolves the sink path via ``coordinator_core.lifecycle.git_common_dir`` from
    ``repo_root`` (deferred import — see module docstring's "Cheap" requirement).
    If ``repo_root`` is None, or the git common dir cannot be resolved, or the
    write fails for any reason, this function does nothing observable to the
    caller — see the module docstring's "Never breaks dispatch" requirement.

    Never raises.
    """
    entry = {
        "op": op,
        "t_start": t_start,
        "elapsed_ms": elapsed_ms,
        "outcome": outcome,
        "pid": os.getpid(),
        "sid": sid,
        "repo_key": None,
        "kind": "complete",
        "corr_id": corr_id,
        "caller": caller,
        "error_code": error_code,
        "error_kind": _bounded_error_kind(error_kind),
        "restored": restored,
        "adopted": adopted,
        "remint": remint,
    }
    if blocked_leg is not None:
        entry["blocked_leg"] = blocked_leg
    _write_entry(entry, repo_root)


_ERROR_KIND_MAX_CHARS = 120


def _bounded_error_kind(error_kind: Optional[str]) -> Optional[str]:
    if not error_kind:
        return None
    flat = " ".join(str(error_kind).split())
    if len(flat) <= _ERROR_KIND_MAX_CHARS:
        return flat
    return flat[:_ERROR_KIND_MAX_CHARS - 1] + "…"


def record_op_started(
    *,
    op: str,
    t_start: float,
    corr_id: str,
    repo_root: Optional[Path] = None,
    sid: Optional[str] = None,
    caller: Optional[str] = None,
    sid_source: Optional[str] = None,
) -> None:
    """Append one JSON line marking an op invocation's START, before it runs.

    Record shape:
        {"op": str, "t_start": float epoch, "pid": int, "sid": str|null,
         "repo_key": str|null, "repo_key_source": "envelope"|"cwd",
         "kind": "started", "corr_id": str, "caller": str|null,
         "sid_source": "carried"|"env"|"spawner-env"|null}

    ``sid_source``, when provided, says where ``sid`` came from: ``carried``
    (the warm door's per-request identity), ``env`` (the caller's own
    environment), or ``spawner-env`` (a warm-served request that carried no
    identity, so ``sid`` is the engine owner's, not the caller's) -- optional
    and additive, so a spawner-labelled row is filterable.

    ``caller``, when provided, is the invoking module/entry point that
    called through to `coordinator_core.ipc.dispatch_message` for this
    invocation (see `caller_module`) -- optional and additive, defaulting to
    ``None`` so pre-C1 callers are unaffected.

    Written at the ``coordinator_core.ipc.dispatch_message`` wrapper's entry,
    BEFORE ``_dispatch_message_impl`` is awaited — so it is already durable
    on disk if the process is killed (e.g. by a caller-side
    ``subprocess.run(timeout=)`` in cc_invoke) before the handler returns and
    the completion row's ``finally`` block ever runs. ``corr_id`` must be the
    same id later passed to ``record_op_latency`` for this same invocation
    (see ``new_correlation_id``) so the two rows are joinable without
    inferring identity from ``(pid, op, t_start)`` proximity.

    An unpaired "started" row (no "complete" row sharing its ``corr_id``)
    means the invocation VANISHED — see module docstring's "Vanished vs
    timed-out" note for why that is a distinct, previously-invisible
    reconcile hazard from an ``outcome: "timeout"`` completion row.

    Same fail-open contract as ``record_op_latency``: resolves the sink via
    ``coordinator_core.lifecycle.git_common_dir``, honours
    ``COORDINATOR_OP_LATENCY_DISABLE``, and never raises — a telemetry defect
    must never fail a peer's op, and this now sits on the dispatch ENTRY
    path, where a raise would be worse than on the exit path.
    """
    entry = {
        "op": op,
        "t_start": t_start,
        "pid": os.getpid(),
        "sid": sid,
        "repo_key": None,
        "kind": "started",
        "corr_id": corr_id,
        "caller": caller,
        "sid_source": sid_source,
    }
    _write_entry(entry, repo_root)


def record_composition_span(
    *,
    composition_id: str,
    name: str,
    invocation_count: int,
    elapsed_secs: float,
    outcome: str,
    t_start: float,
    repo_root: Optional[Path] = None,
    sid: Optional[str] = None,
    exit_code_label: Optional[str] = None,
) -> None:
    """Append one JSON line recording a whole COMPOSITION's span -- one row per
    composition, written at flush time (not per directive/invocation).

    Record shape:
        {"composition_id": str, "name": str, "invocation_count": int,
         "elapsed_secs": float, "outcome": str, "t_start": float epoch,
         "pid": int, "sid": str|null, "repo_key": str|null,
         "kind": "composition", "exit_code_label": str|null}

    ``exit_code_label`` (docs/plans/2026-09-11-half-the-compositions-do-not-
    finish-clea.md § C1) is the symbolic name of the lineage's own exit-code
    ladder rung this run stopped on -- resolved by the caller via
    `contract.apply_base.exit_code_label` or `ceremony_common.apply_halt.
    exit_code_label` -- never the raw int (the two lineages' ladders collide
    at 2: `CLAIM_DENIED` on apply_base, `DIRECTIVE_FAILED` on the ceremony
    ladder). Additive and optional, defaulting to `None`; ALWAYS written as
    an explicit key on the entry (present-as-null, never omitted), so a
    census can tell "this run did not name its exit" from "this row predates
    the field".

    Deliberately NOT ``record_op_latency``: that function hardcodes
    ``kind: "complete"`` plus an ``op`` field, and this module's own
    backward-reading rule treats an absent ``kind`` as ``"complete"`` too --
    routing a composition row through it would enter the completed-OP
    population ``pairing_summary``/``cost_census`` read, adding a spurious
    35th "op" name to that population. ``kind: "composition"`` is a new,
    explicit row kind neither reader recognises: both ``pairing_summary``
    (this module) and ``coordinator_core.telemetry.cost_census`` dispatch on
    ``kind`` and already ignore any row matching neither ``"started"`` nor
    ``"complete"`` (cost_census: ``if (entry.get("kind") or "complete") !=
    "complete": continue``), so adding this row kind is safe without
    touching either reader.

    ``name`` is the composition's identity (which assembler/ceremony --
    the field a plain per-op row lacks, and the reason grouping by op alone
    cannot reconstruct which composition an invocation belonged to).
    ``t_start`` is the composition's wall-clock start as a float epoch, same
    field name and semantics as ``record_op_latency``'s. It is what makes a
    row's calendar day derivable: ``CompositionBudget`` measures span with
    ``time.monotonic``, which carries no date, and the ceiling-derivation
    population is partitioned across calendar days (docs/plans/
    2026-08-18-arm-the-composition-budget.md § C4). Without it a reader can
    only date rows by sink-file mtime, which rotation destroys.

    ``outcome`` is exactly one of ``"success"``, ``"partial_mutation"``, or
    ``"directive_failed"`` -- see
    ``coordinator_core.telemetry.composition_record.flush_composition_record``,
    this function's sole caller.

    Same fail-open contract as ``record_op_latency``/``record_op_started``:
    resolves the sink via ``coordinator_core.lifecycle.git_common_dir``,
    honours ``COORDINATOR_OP_LATENCY_DISABLE``, and never raises.
    """
    entry = {
        "composition_id": composition_id,
        "name": name,
        "invocation_count": invocation_count,
        "elapsed_secs": elapsed_secs,
        "outcome": outcome,
        "t_start": t_start,
        "pid": os.getpid(),
        "sid": sid,
        "repo_key": None,
        "kind": "composition",
        "exit_code_label": exit_code_label,
    }
    _write_entry(entry, repo_root)


def record_fact_span(
    *,
    fact: str,
    t_start: float,
    elapsed_ms: float,
    outcome: str,
    process_ms: Optional[float] = None,
    repo_root: Optional[Path] = None,
    sid: Optional[str] = None,
    invocation_id: Optional[str] = None,
) -> None:
    """Append one JSON line recording ONE served fact's timing, from
    `coordinator_core.session.session_facts` (C1, plan
    2026-08-27-the-fact-layer-is-measured-on-the-one-hot-path).

    Record shape:
        {"fact": str, "t_start": float epoch, "elapsed_ms": float,
         "outcome": "computed"|"degraded", "pid": int, "sid": str|null,
         "repo_key": str|null, "kind": "fact_span"}

    Deliberately NOT ``record_op_latency``: that function hardcodes
    ``kind: "complete"`` plus an ``op`` field, and routing a fact row through
    it would add a spurious "op" name to the completed-OP population
    ``pairing_summary``/``cost_census``/``breach_summary`` all read — none of
    the six ``session_facts.py`` facts are ops (they run in-process, never
    through ``dispatch_message``). Deliberately NOT ``record_composition_span``
    either: that row kind is the population DR-325 armed
    ``FLEET_AGGREGATE_ELAPSED_BUDGET`` from, and it requires
    ``composition_id``/``invocation_count``, neither of which a single fact
    call has — injecting fact rows there would corrupt that corpus.
    ``kind: "fact_span"`` is a new, explicit row kind neither existing reader
    recognises: ``pairing_summary`` and ``breach_summary`` (this module) key
    strictly on ``"started"``/``"complete"``, and ``cost_census`` only accepts
    a row whose ``kind`` is absent or ``"complete"`` — all three already
    ignore any other value, closing the "confirmed in two of three readers"
    gap without touching any of them.

    ``fact`` names the served function (e.g.
    ``"session_facts.session_diff_brightline"``) — there is no ``op`` field
    on this row kind, since none of the six facts is a registered op.

    ``outcome`` is exactly ``"computed"`` or ``"degraded"`` — DR-319's own
    discriminator (``record["degraded"]``), not a computed/error/timeout
    triad; a served fact never raises (``session_facts.py``'s own "zero raise
    statements by design"), so there is no third state to carry.

    EMISSION SHAPE (C1's own decision, stated per its dispatch brief): ONE
    row PER FACT CALL, not buffered across a ``brief()`` invocation. The
    brief's preferred default was one buffered row per ceremony call carrying
    a per-fact breakdown map; that shape needs a start/end SCOPE at the call
    site to know when to flush, and
    ``coordinator_core/quick_wrap_assemble/__init__.py::brief`` — the sole
    caller of five of the six facts — is out of this chunk's ``writes:``
    scope (``session_facts.py``'s own module docstring: "Does not edit
    ``quick_wrap_assemble/__init__.py``"). Per-fact rows are the only shape
    implementable without touching that file, so that is what is built here.

    ``sid`` ALONE CANNOT PRODUCE A PER-CEREMONY AGGREGATE, and an earlier
    version of this docstring claimed it could: "grouping by ``sid`` at read
    time recovers the per-ceremony breakdown". It does not. ``sid`` is the
    SESSION id and is stable across every ceremony invocation a session makes,
    so grouping N invocations by it alone collapses them into one — measured,
    ten real ``brief()`` calls yield an aggregate of n=1. ``invocation_id``
    (additive, optional, default ``None``) is the per-invocation correlation
    id option (a) of
    ``state/bug-backlog/2026-08-27-fact-span-rows-cannot-yield-a-per-ceremo-d9be470c2039.yaml``
    named: a caller minting one fresh id per ceremony call and passing it to
    every ``_timed_fact`` call within that ceremony lets a reader
    (``compute_timing_distributions``) group by it instead of ``sid`` and
    recover the real per-ceremony distribution. The production call site,
    ``coordinator_core/quick_wrap_assemble/__init__.py::brief``, now mints one
    id per call via ``new_correlation_id()`` and threads it to all five facts
    it reads, so rows written by that ceremony carry a real
    ``invocation_id`` and a reader recovers the true per-ceremony
    distribution rather than the ``sid``-collapsed aggregate. A caller that
    predates this (or any other served fact called outside ``brief()``)
    still defaults to ``None`` and falls back to the ``sid`` grouping.

    Same fail-open contract as the other three row kinds: resolves the sink
    via ``coordinator_core.lifecycle.git_common_dir``, honours
    ``COORDINATOR_OP_LATENCY_DISABLE``, and never raises.
    """
    entry = {
        "fact": fact,
        "t_start": t_start,
        "elapsed_ms": elapsed_ms,
        "process_ms": process_ms,
        "outcome": outcome,
        "pid": os.getpid(),
        "sid": sid,
        "invocation_id": invocation_id,
        "repo_key": None,
        "kind": "fact_span",
    }
    _write_entry(entry, repo_root)


# The longest a client-side subprocess.run(timeout=) waits before killing an
# invocation, for any op that has not overridden its budget — see
# coordinator/bin/lib/cc_invoke.py::_op_timeout_ceiling:
#   max(FLOOR=10, engine_budget(op)=DISPATCH_TIMEOUT_SECS default 30 + MARGIN=10) == 40
# A "started" row younger than this is unfinished, not vanished. Kept as a
# named module constant rather than inlined so a future cc_invoke change to
# the FLOOR/MARGIN/DISPATCH_TIMEOUT_SECS numbers has one place to update.
DEFAULT_STALENESS_CUTOFF_SECS: float = 40.0


def pairing_summary(
    *,
    repo_root: Optional[Path] = None,
    sink_path: Optional[Path] = None,
    staleness_cutoff_secs: float = DEFAULT_STALENESS_CUTOFF_SECS,
    now: Optional[float] = None,
) -> dict:
    if sink_path is not None:
        sink_paths = [sink_path]
    else:
        if repo_root is None:
            return {
                "total": 0, "paired": 0, "unpaired_started": 0,
                "unpaired_rate": 0.0, "in_flight": 0,
                "malformed_lines_skipped": 0,
            }
        sink_paths = sink_generations(repo_root)
        if not sink_paths:
            return {
                "total": 0, "paired": 0, "unpaired_started": 0,
                "unpaired_rate": 0.0, "in_flight": 0,
                "malformed_lines_skipped": 0,
            }

    if now is None:
        now = time.time()

    started_t_start: dict = {}
    completed_corr_ids: set = set()
    malformed = 0

    for path in sink_paths:
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                for raw_line in fh:
                    line = raw_line.strip()
                    if not line:
                        continue
                    try:
                        entry = json.loads(line)
                    except (json.JSONDecodeError, ValueError):
                        malformed += 1
                        continue
                    if not isinstance(entry, dict):
                        malformed += 1
                        continue

                    kind = entry.get("kind") or "complete"
                    corr_id = entry.get("corr_id")

                    if kind == "started":
                        if corr_id is not None:
                            started_t_start[corr_id] = entry.get("t_start")
                    elif kind == "complete":
                        if corr_id is not None:
                            completed_corr_ids.add(corr_id)
        except FileNotFoundError:
            pass
        except OSError:
            pass

    total = len(started_t_start)
    paired = 0
    in_flight = 0
    unpaired_started = 0

    for corr_id, t_start in started_t_start.items():
        if corr_id in completed_corr_ids:
            paired += 1
            continue

        age = None
        if isinstance(t_start, (int, float)):
            age = now - t_start

        if age is not None and age < staleness_cutoff_secs:
            in_flight += 1
        else:
            unpaired_started += 1

    unpaired_rate = (unpaired_started / total) if total else 0.0

    return {
        "total": total,
        "paired": paired,
        "unpaired_started": unpaired_started,
        "unpaired_rate": unpaired_rate,
        "in_flight": in_flight,
        "malformed_lines_skipped": malformed,
    }


#: The bar a breach is measured against. Deliberately NOT a per-op caller
#: timeout: a caller timeout is a dial somebody chose, so an op that was
#: given a bigger dial reads as compliant against it, and the ops this view
#: exists to find are exactly the ones that got more grace. DR-344's
#: brightline is PM-ratified and identical for every op. Stated once, in
#: `coordinator_core.op_census.timing.PROCESS_TIME_BAR_MS`; mirrored here as
#: a default only so this module keeps its no-new-imports property -- callers
#: pass `bar_ms` explicitly, and
#: `coordinator_core.telemetry.tests.test_breach_summary` asserts the two
#: numbers still agree.
DEFAULT_BREACH_BAR_MS: float = 500.0

TREND_MIN_ATTEMPTS_PER_HALF: int = 20

TREND_FLAT_BAND: float = 0.10

#: Breach kinds, kept separate everywhere. Never reported as one number
#: without the three alongside it:
#:   over_bar       -- a `complete` row that finished but took at least
#:                     `bar_ms`. It ran to completion and held the box for
#:                     the whole of it.
#:   caller_timeout -- a `complete` row with `outcome: "timeout"`. The CALLER
#:                     gave up; the handler kept running and MAY STILL HAVE
#:                     COMMITTED (module docstring, the "timeout" outcome).
#:   vanished       -- a `started` row with no `complete` row sharing its
#:                     `corr_id`, older than `staleness_cutoff_secs`. Killed
#:                     mid-flight; whether it committed is UNKNOWN from this
#:                     sink alone, and it carries no `elapsed_ms`, so it
#:                     contributes nothing to `stolen_ms` rather than a
#:                     fabricated cost.
BREACH_KINDS = ("over_bar", "caller_timeout", "vanished")

PLAUSIBLE_T_START_FLOOR: float = 1_577_836_800.0


def _percentile_idx(sorted_vals: list, fraction: float):
    if not sorted_vals:
        return None
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    idx = min(len(sorted_vals) - 1, int(round(fraction * (len(sorted_vals) - 1))))
    return sorted_vals[idx]


def _trend(early_attempts, early_breaches, late_attempts, late_breaches) -> str:
    """Direction of an op's breach rate across the two half-windows.

    Returns `"insufficient_data"` unless BOTH halves hold at least
    `TREND_MIN_ATTEMPTS_PER_HALF` attempts -- an op seen twice has no trend,
    and reporting one for it makes the ranking act on noise.
    """
    if early_attempts < TREND_MIN_ATTEMPTS_PER_HALF or late_attempts < TREND_MIN_ATTEMPTS_PER_HALF:
        return "insufficient_data"
    early_rate = early_breaches / early_attempts
    late_rate = late_breaches / late_attempts
    if early_rate == 0.0:
        return "worsening" if late_rate > 0.0 else "flat"
    delta = (late_rate - early_rate) / early_rate
    if delta > TREND_FLAT_BAND:
        return "worsening"
    if delta < -TREND_FLAT_BAND:
        return "improving"
    return "flat"


def breach_summary(
    entries,
    *,
    bar_ms: float = DEFAULT_BREACH_BAR_MS,
    staleness_cutoff_secs: float = DEFAULT_STALENESS_CUTOFF_SECS,
    now: Optional[float] = None,
    top_n: Optional[int] = None,
) -> dict:
    """Per-op budget-breach view over already-parsed op-latency rows.

    Answers, for every op that breached: how often, how badly, when first and
    last seen, and which way it is trending -- ranked so the ops doing the
    most damage to the shared box sort first.

    Ranking is `stolen_ms` DESCENDING, never raw breach count. `stolen_ms` is
    the summed WALL-CLOCK time an op took PAST the bar
    (``sum(elapsed_ms - bar_ms)`` over its `over_bar` rows) -- frequency times
    cost by construction. One 30s breach outranks fifty 520ms ones because
    that is what the ~50 sessions queued behind it actually paid; a raw count
    inverts that. Ties break on total breach count, then op name, so the order
    is deterministic across runs.

    WALL CLOCK, SAID PLAINLY, because this line said "process time" until
    2026-08-31 and was false. `elapsed_ms` is `perf_counter()`
    (`ipc.py :: _dispatch_message_impl`, which takes both clocks one line
    apart and keeps CPU in a separate `process_ms` key). The mislabel was
    worse than a wrong word: CLAUDE.md § The brightline forbids concluding on
    wall clock, so a reader auditing whether this instrument obeys that rule
    was told yes BY THIS FILE. Read `stolen_ms` as "box occupancy past the
    bar", which is a real and useful quantity, and never as CPU.

    NEGATIVE SPEC -- DO NOT "FIX" THIS BY RE-KEYING ONTO THE SINK'S
    `process_ms`. That was the obvious next move and it is wrong, measured
    2026-08-31 rather than argued:

      - The join is not the obstacle: every `complete` row carrying a
        `corr_id` pairs 1:1 with a `per_op_handler` `process_time` row
        (7,771/7,771 here; 304/304 for the over-bar population).
      - `process_ms` comes from `time.process_time()`, which EXCLUDES child
        processes. A child burning 396ms of pure CPU shows as 15.6ms in the
        parent -- the spawn overhead alone. A ~350ms `git status` shows as
        0.0ms.
      - So re-keying collapses `stolen_ms` from 587.8s to 0.7s over the same
        rows -- not an instrument getting honest, an instrument going blind
        to subprocess cost. That is precisely the cost the brightline exists
        to police ("git justifies itself per use -- process creation is the
        cost"), so the re-key would invert the rule it appears to satisfy.

    A child-inclusive re-key needs job-object accounting at the RECORDING
    site (`benchmarks/process_time.py` already does this correctly, and
    `LiveTreeAccountant` exists to bracket a warm-server op including its git
    children) -- a change to the writer, not a re-key in this reader.
    Separately, `process_ms` is a whole-process delta taken across an
    `await`, so it also absorbs concurrent ops' CPU
    (`op_census/timing.py` § CONSEQUENCE, unresolved): it is wrong in both
    directions for a spawning op, not merely incomplete.

    A `caller_timeout` row contributes nothing to `stolen_ms` -- see the
    accumulation site for why a deadline is not a measurement.

    The three breach kinds (`BREACH_KINDS`) are counted separately and never
    merged away: `breaches` is their sum and is reported ALONGSIDE the three,
    not instead of them. A `vanished` row has no `elapsed_ms` and adds nothing
    to `stolen_ms` or to any percentile.

    `bar_ms` is the brightline, not a per-op caller timeout -- see
    `DEFAULT_BREACH_BAR_MS` for why raising a dial must not clear an op.

    Return shape:
        {"bar_ms": float,
         "window": {"first_seen": float|None, "last_seen": float|None,
                    "trend_split_t_start": float|None,
                    "implausible_t_start_rows": int},
         "totals": {"attempts": int, "complete_rows": int, "over_bar": int,
                    "caller_timeout": int, "vanished": int, "in_flight": int,
                    "breaching_ops": int, "stolen_ms": float},
         "ops": [{"op": str, "attempts": int, "invocations": int,
                  "over_bar": int, "caller_timeout": int, "vanished": int,
                  "breaches": int, "breach_rate": float, "stolen_ms": float,
                  "p50_ms": float|None, "p95_ms": float|None,
                  "max_ms": float|None, "first_seen": float|None,
                  "last_seen": float|None, "trend": str}, ...]}

    `ops` lists ONLY ops with at least one breach -- a clean op has nothing to
    surface and padding the list with it buries the ones that do. `top_n`, if
    given, truncates the ranked list; `totals` always counts the whole
    population, truncated or not, and `totals.breaching_ops` is the untruncated
    count so a truncated list can never read as the whole population.

    ONE pass over `entries`. The trend split is not known until every row has
    been seen, so each op carries a compact `(t_start, breached)` timeline and
    is bucketed after the split is computed -- a second pass over the raw rows
    costs more, on a path held to DR-344's 200ms per-process bar. `entries` is
    materialised once; pass a BOUNDED iterable
    (`coordinator_core.ops.op_budget_breaches` holds the read bound).

    Rows whose `origin` DECLARES itself `TEST` or `BENCHMARK` are excluded, and
    this function is the reason that field exists. `invocation_origin`'s own note
    records the motivating case: 10,832 completions in seven days, none of them
    production traffic, from five benchmark modules timing the bare-invoke floor
    -- written down at the sink precisely because "EVERY completion count used to
    convict an op was contaminated by an unknown amount". Convicting an op is
    what this function does, and until 2026-08-26 it read the field not at all.
    A benchmark harness that exists to hammer an op to its ceiling is not that op
    stealing time from the box, and ranking it worst teaches an operator to skip
    the line.

    An ABSENT origin stays counted, as `UNKNOWN` rather than as production. Every
    row written before the field existed lacks the key, and dropping them would
    silently delete real traffic from the very census meant to surface it -- the
    "invisible to everyone" failure `invocation_origin`'s docstring weighs and
    rejects, reached from the reader's side instead of the writer's. Contaminated
    but visible beats clean but blind; a row that over-counts is arguable to
    anyone reading it, a row that vanished is arguable to no one.

    Note this filter cannot catch a harness that fails to DECLARE itself: the
    writer defaults to `PRODUCTION` on purpose, so a forgetful harness
    contaminates rather than disappears, by design. That is a bug in the harness,
    fixed at the harness (`ORIGIN_ENV`), and no name-based denylist belongs here
    -- a hardcoded op-name list is exactly what the `origin` field replaced.

    Never raises on a malformed row: a row that is not a dict, or that carries
    a non-numeric `elapsed_ms`/`t_start`, is skipped.
    """
    if now is None:
        now = time.time()

    rows = [
        e for e in entries
        if isinstance(e, dict) and e.get("origin", UNKNOWN) not in _NON_PRODUCTION_ORIGINS
    ]

    per_op: dict = {}
    started: dict = {}
    completed_corr_ids: set = set()
    complete_t_starts: list = []
    implausible_t_start = 0
    window_first = None
    window_last = None

    def _op_bucket(op_name: str) -> dict:
        bucket = per_op.get(op_name)
        if bucket is None:
            bucket = {
                "op": op_name,
                "invocations": 0,
                "over_bar": 0,
                "caller_timeout": 0,
                "vanished": 0,
                "stolen_ms": 0.0,
                "elapsed": [],
                "timeline": [],
                "first_seen": None,
                "last_seen": None,
            }
            per_op[op_name] = bucket
        return bucket

    def _note_seen(bucket: dict, t_start) -> None:
        if not isinstance(t_start, (int, float)):
            return
        if bucket["first_seen"] is None or t_start < bucket["first_seen"]:
            bucket["first_seen"] = float(t_start)
        if bucket["last_seen"] is None or t_start > bucket["last_seen"]:
            bucket["last_seen"] = float(t_start)

    for entry in rows:
        kind = entry.get("kind") or "complete"
        if kind not in ("started", "complete"):
            continue
        op_name = entry.get("op")
        if not isinstance(op_name, str):
            continue

        t_start = entry.get("t_start")
        if isinstance(t_start, (int, float)):
            if t_start < PLAUSIBLE_T_START_FLOOR:
                implausible_t_start += 1
            if window_first is None or t_start < window_first:
                window_first = float(t_start)
            if window_last is None or t_start > window_last:
                window_last = float(t_start)

        bucket = _op_bucket(op_name)
        _note_seen(bucket, t_start)
        corr_id = entry.get("corr_id")

        if kind == "started":
            if corr_id is not None:
                started[corr_id] = (op_name, t_start)
            continue

        if corr_id is not None:
            completed_corr_ids.add(corr_id)
        bucket["invocations"] += 1
        if isinstance(t_start, (int, float)):
            complete_t_starts.append(float(t_start))
        elapsed = entry.get("elapsed_ms")

        breached = True
        timed_out = entry.get("outcome") == "timeout"
        if timed_out:
            bucket["caller_timeout"] += 1
        elif isinstance(elapsed, (int, float)) and float(elapsed) >= bar_ms:
            bucket["over_bar"] += 1
        else:
            breached = False

        # A caller_timeout's `elapsed_ms` is the DEADLINE, not a measurement of
        # the handler -- which by this view's own `caller_timeout` note kept
        # running past it and may still have committed. The occupancy is real;
        # the number is not a reading of it. Summing it into `stolen_ms`, or
        # letting it into the percentile pool, publishes a precise-looking
        # arbitrary value that every consumer then reads as measured -- and a
        # kind marker beside a plausible number loses to the number (see
        # BREACH_KINDS: "contributes nothing to `stolen_ms` rather than a
        # fabricated cost").
        if isinstance(elapsed, (int, float)) and not timed_out:
            bucket["elapsed"].append(float(elapsed))

        if breached and not timed_out and isinstance(elapsed, (int, float)):
            bucket["stolen_ms"] += max(0.0, float(elapsed) - bar_ms)
        if isinstance(t_start, (int, float)):
            bucket["timeline"].append((float(t_start), breached))

    in_flight = 0
    for corr_id, (op_name, t_start) in started.items():
        if corr_id in completed_corr_ids:
            continue
        age = (now - t_start) if isinstance(t_start, (int, float)) else None
        if age is not None and age < staleness_cutoff_secs:
            in_flight += 1
            continue
        _op_bucket(op_name)["vanished"] += 1

    midpoint = None
    if complete_t_starts:
        ordered = sorted(complete_t_starts)
        candidate = ordered[len(ordered) // 2]
        if ordered[0] < candidate < ordered[-1]:
            midpoint = candidate

    ranked = []
    totals_over_bar = totals_timeout = totals_vanished = totals_complete = 0
    totals_stolen = 0.0

    for bucket in per_op.values():
        totals_complete += bucket["invocations"]
        totals_over_bar += bucket["over_bar"]
        totals_timeout += bucket["caller_timeout"]
        totals_vanished += bucket["vanished"]
        totals_stolen += bucket["stolen_ms"]

        breaches = bucket["over_bar"] + bucket["caller_timeout"] + bucket["vanished"]
        if breaches == 0:
            continue

        attempts = bucket["invocations"] + bucket["vanished"]
        elapsed_sorted = sorted(bucket["elapsed"])

        early_attempts = early_breaches = late_attempts = late_breaches = 0
        if midpoint is not None:
            for row_t_start, row_breached in bucket["timeline"]:
                if row_t_start >= midpoint:
                    late_attempts += 1
                    late_breaches += 1 if row_breached else 0
                else:
                    early_attempts += 1
                    early_breaches += 1 if row_breached else 0

        ranked.append(
            {
                "op": bucket["op"],
                "attempts": attempts,
                "invocations": bucket["invocations"],
                "over_bar": bucket["over_bar"],
                "caller_timeout": bucket["caller_timeout"],
                "vanished": bucket["vanished"],
                "breaches": breaches,
                "breach_rate": (breaches / attempts) if attempts else 0.0,
                "stolen_ms": round(bucket["stolen_ms"], 3),
                "p50_ms": _percentile_idx(elapsed_sorted, 0.50),
                "p95_ms": _percentile_idx(elapsed_sorted, 0.95),
                "max_ms": elapsed_sorted[-1] if elapsed_sorted else None,
                "first_seen": bucket["first_seen"],
                "last_seen": bucket["last_seen"],
                "trend": _trend(early_attempts, early_breaches, late_attempts, late_breaches),
            }
        )

    ranked.sort(key=lambda row: (-row["stolen_ms"], -row["breaches"], row["op"]))
    breaching_ops = len(ranked)
    if top_n is not None:
        ranked = ranked[:top_n]

    return {
        "bar_ms": bar_ms,
        "window": {
            "first_seen": window_first,
            "last_seen": window_last,
            "trend_split_t_start": midpoint,
            "implausible_t_start_rows": implausible_t_start,
        },
        "totals": {
            "attempts": totals_complete + totals_vanished,
            "complete_rows": totals_complete,
            "over_bar": totals_over_bar,
            "caller_timeout": totals_timeout,
            "vanished": totals_vanished,
            "in_flight": in_flight,
            "breaching_ops": breaching_ops,
            "stolen_ms": round(totals_stolen, 3),
        },
        "ops": ranked,
    }
