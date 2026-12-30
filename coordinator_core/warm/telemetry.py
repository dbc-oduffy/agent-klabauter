"""coordinator_core.warm.telemetry — warm lifecycle observability.

Spec backlink: docs/plans/2026-08-16-one-engine-for-the-whole-box.md § C26

WHY THIS IS LOAD-BEARING, not decoration. With warmth opt-in (C23) and
demand-driven (idle demotion, C24), "was this session served warm?" stops
being a property of the box and becomes a per-session fact -- an
unobservable one by default. DR-313 item 5 makes this concrete against a
live precedent: DoE's live-tree env override is silent and inherited
through `child_env()`, so exempt sessions are unidentifiable, and that DR
downgrades it from "mitigation" to "an exemption that must be made
observable before any coverage claim is credible." A warm engine with an
opt-in and an idle timer has exactly that shape and must not repeat it.
With no `warm.status` verb, this module is the SOLE observability
surface by design -- "was this session warm?" has no other answer.

WHAT THIS MODULE RECORDS, cheaply, on an already-open in-process
structure (`ServerTelemetry`, one instance per server life -- no new
spawn, no new file per invocation):

  1. Whether each invocation was served warm or cold
     (`record_invocation(warm=...)`).
  2. The reason a server exited -- `EXIT_REASON_SKEW` (C16's
     `evict_on_skew`), `EXIT_REASON_SUPERSEDED` (`warm.idle`'s
     token-mismatch predicate: a generation whose pipe name no longer
     matches the current engine, retiring without traffic),
     `EXIT_REASON_IDLE_DEMOTION` (C24's `demote_if_idle`),
     `EXIT_REASON_OPERATOR_STOP` (the operator stop hatch,
     `coordinator/bin/warm-engine-stop.py`), or `EXIT_REASON_DEGRADED` (a
     self-detected degraded-health stop) -- recorded by
     `record_exit(reason)`.

     `SUPERSEDED` is deliberately distinct from `IDLE_DEMOTION` even
     though both exit through `demote_if_idle`: they answer different
     questions in the telemetry record. `IDLE_DEMOTION` means "nobody
     needed this server"; `SUPERSEDED` means "a newer engine replaced
     it." Folding the two would make the stranded-generation population
     -- the one that motivated the predicate -- unmeasurable in exactly
     the record that exists to measure it.
  3. The served-invocation count per server life (`served_count()`) --
     not decoration: it is the direct measurement of the amortization
     argument this plan rests on (a server serving ~130 invocations per
     2.1-minute life), and C21's re-measurement cannot honestly assert
     warmth paid off without it. `served_count` is also the exact
     zero-arg shape C24's `idle.ServedCountFn` seam expects, so a caller
     wires `telemetry.served_count` straight into `idle.should_demote` /
     `idle.demote_if_idle`'s `served_count=` argument with no adapter.

WIRING NOTE (scope boundary, not a gap in this module): this row's
`writes:` is exactly `{telemetry.py, this module's own test file}`.
Constructing a `ServerTelemetry` at server boot, calling
`record_invocation` from the dispatch seam, calling `record_exit` from
each of the four trigger call sites, and calling `flush()` from C17's
`ctx_shutdown` step are all edits to files OUTSIDE that list
(`warm/server.py`, `warm/skew.py`, `warm/idle.py`,
`coordinator/bin/warm-engine-stop.py`) and are therefore NOT made by
this chunk -- this module supplies the recording primitives and the
on-disk flush target; wiring each call site is a follow-up chunk's job,
the same scope split `warm.breadcrumb`'s own docstring already
documents for its own storage/decision-vs-wiring split.

ON-DISK SHAPE: `<svc dir>/telemetry.jsonl`, one JSON line appended per
`flush()` -- an APPEND log, not a latest-snapshot file like
`warm.breadcrumb`'s `warm.json`, because the thing worth reading back is
a HISTORY of server lives (C27's soak explicitly reads "served-invocation
count per server life" across many short lives), not only the most
recent one. `svc_dir()` reuses the exact resolution
`warm.breadcrumb.svc_dir` already establishes as this package's
precedent for a resident-engine concern's on-disk home, rather than
inventing a second directory convention -- so this log follows that
function wherever it resolves, and moved out of the engine clone with it
on 2026-08-19.

NEGATIVE-SPEC:
  - Does NOT decide WHEN a server exits or WHY -- that is each trigger's
    own job (`warm.skew.evict_on_skew`, `warm.idle.demote_if_idle`, the
    operator stop hatch, a degraded self-stop); this module only records
    the reason a caller reports.
  - Does NOT call `warm.lifecycle.begin_shutdown` / `drain_and_exit`, and
    is not itself part of the single-shot shutdown guard -- flushing
    telemetry is orthogonal to, and safely re-orderable around, the
    four-step shutdown sequence (though C17's own step-3 language ---
    "flush the log" -- names this module's `flush()` as that step's
    eventual body once wired).
  - Does NOT raise past a flush failure -- a telemetry write must never
    be the reason `ctx_shutdown()` (and therefore the whole shutdown
    sequence, since step 3 precedes `os._exit` in `warm.lifecycle`) fails
    to complete.
"""

from __future__ import annotations

import collections
import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

from coordinator_core import locked_write
from coordinator_core.warm.breadcrumb import svc_dir

# Records are droppable: a writer that cannot take the lock within this
# deadline drops its record instead of waiting on a saturated disk.
BEST_EFFORT_LOCK_TIMEOUT_SECS: float = 0.05

__all__ = [
    "EXIT_REASON_SKEW",
    "EXIT_REASON_SUPERSEDED",
    "EXIT_REASON_IDLE_DEMOTION",
    "EXIT_REASON_OPERATOR_STOP",
    "EXIT_REASON_DEGRADED",
    "EXIT_REASONS",
    "TELEMETRY_FILENAME",
    "telemetry_path",
    "ServerTelemetry",
    "CLIENT_COLD_FILENAME",
    "client_cold_path",
    "record_client_cold_fallback",
    "SANDBOX_ADVISORY_ADMIT_FILENAME",
    "sandbox_advisory_admit_path",
    "record_sandbox_advisory_admit",
    "client_cold_count",
    "warm_rate",
    "BOOT_WAIT_FILENAME",
    "boot_wait_path",
    "record_client_boot_wait",
    "boot_wait_samples",
    "SPAWN_EPOCH_ENV",
    "SERVER_BOOT_FILENAME",
    "server_boot_path",
    "record_server_boot",
    "PROCESS_STARTS_FILENAME",
    "process_starts_path",
    "record_process_start",
    "server_boot_samples",
    "ELECTION_LOST_FILENAME",
    "election_lost_path",
    "record_election_lost",
    "election_lost_samples",
    "WORKER_POOL_DEPTH_FILENAME",
    "worker_pool_depth_path",
    "record_worker_pool_depth",
    "REQUEST_TELEMETRY_FILENAME",
    "REQUEST_TELEMETRY_KEEP",
    "REQUEST_TELEMETRY_MAX_BYTES",
    "REQUEST_TELEMETRY_GENERATIONS",
    "request_telemetry_path",
    "record_request",
    "request_samples",
    "SLOW_REQUEST_SECS",
    "slow_request_rows",
    "flush_requests",
    "PUSH_SWEEP_FILENAME",
    "push_sweep_path",
    "record_sweep",
    "worker_pool_depth_samples",
    "DEGRADE_FILENAME",
    "KIND_COLD_RUN",
    "KIND_HOOK_TIMEOUT",
    "KIND_COLD_FAILED",
    "DEGRADE_KINDS",
    "degrade_path",
    "record_degrade",
    "degrade_samples",
    "DOOR_COLD_LEG_KILL_CAUSE_PREFIX",
    "door_cold_leg_kill_rows",
    "PUBLISH_WARM_FILENAME",
    "publish_warm_path",
    "record_publish_warm_attempt",
    "publish_warm_samples",
]

EXIT_REASON_SKEW = "skew"
EXIT_REASON_SUPERSEDED = "superseded"
EXIT_REASON_IDLE_DEMOTION = "idle-demotion"
EXIT_REASON_OPERATOR_STOP = "operator-stop"
EXIT_REASON_DEGRADED = "degraded"

EXIT_REASONS = frozenset(
    {
        EXIT_REASON_SKEW,
        EXIT_REASON_SUPERSEDED,
        EXIT_REASON_IDLE_DEMOTION,
        EXIT_REASON_OPERATOR_STOP,
        EXIT_REASON_DEGRADED,
    }
)

TELEMETRY_FILENAME = "telemetry.jsonl"


def telemetry_path(engine_root: Optional[Path] = None) -> Path:
    return svc_dir(engine_root) / TELEMETRY_FILENAME


CLIENT_COLD_FILENAME = "client-cold.jsonl"


def client_cold_path(engine_root: Optional[Path] = None) -> Path:
    """`<svc dir>/client-cold.jsonl` -- the client-side counterpart to
    `telemetry_path()` above, deliberately a SEPARATE file rather than a
    row appended to `TELEMETRY_FILENAME`: that file is one row per SERVER
    life, flushed by the server on its own shutdown path, and a cold
    fallback is, by construction, the one outcome no server process ever
    observes (module docstring's "THE CLIENT IS THE ONLY PROCESS THAT CAN
    OBSERVE A COLD FALLBACK", `warm/client.py`). Follows `svc_dir` for the
    same reason `telemetry_path` does -- one resident-engine on-disk home,
    not a second convention.
    """
    return svc_dir(engine_root) / CLIENT_COLD_FILENAME


def record_client_cold_fallback(
    *,
    engine_root: Optional[Path] = None,
    op: Optional[str] = None,
    pid: Optional[int] = None,
    reason: Optional[str] = None,
) -> None:
    """Append one line recording a cold fallback observed by a CLIENT
    process -- the instrument `warm/client.py`'s `try_warm_dispatch` calls
    on every outcome that sends its caller down the cold dispatch path.

    `reason` (AC3, plan 2026-09-06-the-p90-reopens-on-a-measurement-not-a-
    rebuild.md § C2): one of `warm.client.COLD_BUCKET_SPAWN_TRIGGERING_MISS`
    or `warm.client.COLD_BUCKET_DRAIN_WINDOW_ZERO_BYTE_CLOSE` -- the two
    shared buckets every `_try_warm_dispatch_inner` None-return site
    classifies into, using (not replacing) `client._cold_reason`'s existing
    never-overwrite/first-reason-wins mechanism. Omitted, like `op`/`pid`,
    when the caller cannot name one, so the pre-AC3 rows on disk keep their
    exact shape.

    An APPEND log, matching `ServerTelemetry.flush()`'s own shape and for
    the same reason: many short-lived client processes each contribute at
    most a few rows, and what is worth reading back is the COUNT across
    all of them, not a single process's latest value -- a per-process
    in-memory counter would answer "did the client I am now" and nothing
    a separate reporting process (C2) could ever see.

    Best-effort: never raises, mirroring `ServerTelemetry.flush()`'s own
    contract -- a telemetry write must never be the reason the cold
    fallback itself fails (`warm/client.py`'s Backstop 2: nothing in the
    warm preamble may fail in a way that fails the op).
    """
    record: dict = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    # WHAT A BARE TIMESTAMP COULD NOT ANSWER. This file recorded 1600 rows in
    # 13 seconds on 2026-08-25 (~123/s) -- a burst that is, by the shape of
    # this instrument, many short-lived processes each taking one miss rather
    # than one process retrying. Which processes, and running which op, was
    # unanswerable from the rows, so the defect could not be chased at all
    # (state/bug-backlog/2026-08-26-sixteen-hundred-warm-misses-in-thirteen-
    # seconds.yaml). Both keys are OMITTED when unknown, so the six days of
    # rows already on disk keep their exact shape and a caller that cannot
    # name its op is not made to invent one.
    if op is not None:
        record["op"] = op
    if pid is not None:
        record["pid"] = pid
    if reason is not None:
        record["reason"] = reason
    path = client_cold_path(engine_root)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with locked_write.held_lock(path, holder_label="warm.telemetry.client_cold", timeout=BEST_EFFORT_LOCK_TIMEOUT_SECS):
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception:
        return


SANDBOX_ADVISORY_ADMIT_FILENAME = "sandbox-advisory-admit.jsonl"


def sandbox_advisory_admit_path(engine_root: Optional[Path] = None) -> Path:
    return svc_dir(engine_root) / SANDBOX_ADVISORY_ADMIT_FILENAME


def record_sandbox_advisory_admit(
    *,
    engine_root: Optional[Path] = None,
    key: Optional[str] = None,
    pid: Optional[int] = None,
) -> None:
    """Append one row for an `admit_before_spawn` that admitted unmeasured and unreserved
    because a sandbox denied the memory read and the warm engine was unreachable. The row
    count is how often a sandboxed run spawned invisible to peers' reservations.

    Best-effort, never raises: the sandbox may deny this write too."""
    record: dict = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    if key is not None:
        record["key"] = key
    if pid is not None:
        record["pid"] = pid
    path = sandbox_advisory_admit_path(engine_root)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with locked_write.held_lock(path, holder_label="warm.telemetry.sandbox_advisory_admit", timeout=BEST_EFFORT_LOCK_TIMEOUT_SECS):
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception:
        return


INTERNAL_ERROR_LOG_FILENAME = "internal-errors.jsonl"
#: One generation is kept: past this size the log moves to `<name>.1` before the next row, so a looping op stays bounded.
INTERNAL_ERROR_LOG_MAX_BYTES = 4 * 1024 * 1024


def internal_error_log_path(engine_root: Optional[Path] = None) -> Path:
    return svc_dir(engine_root) / INTERNAL_ERROR_LOG_FILENAME


def record_internal_error(
    *,
    engine_root: Optional[Path] = None,
    request_id: Any = None,
    op: Optional[str] = None,
    error_type: Optional[str] = None,
    traceback_text: Optional[str] = None,
) -> None:
    """Append one row keyed by `request_id` carrying the full traceback of an op that raised
    inside the warm server (the INTERNAL_ERROR reply carries only the innermost frames).

    Best-effort, never raises."""
    try:
        record = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "request_id": request_id,
            "op": op,
            "type": error_type,
            "traceback": traceback_text,
            "pid": os.getpid(),
        }
        path = internal_error_log_path(engine_root)
        path.parent.mkdir(parents=True, exist_ok=True)
        with locked_write.held_lock(path, holder_label="warm.telemetry.internal_error", timeout=BEST_EFFORT_LOCK_TIMEOUT_SECS):
            try:
                if path.stat().st_size > INTERNAL_ERROR_LOG_MAX_BYTES:
                    os.replace(path, path.with_name(path.name + ".1"))
            except OSError:
                pass
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False, default=repr) + "\n")
    except Exception:
        return


SPAWN_EPOCH_ENV = "COORDINATOR_WARM_SPAWN_EPOCH"

SERVER_BOOT_FILENAME = "server-boot.jsonl"


def server_boot_path(engine_root: Optional[Path] = None) -> Path:
    return svc_dir(engine_root) / SERVER_BOOT_FILENAME


def record_server_boot(
    *,
    listener_secs: float,
    ready_secs: float,
    pid: int,
    engine_root: Optional[Path] = None,
    parent_pid: Optional[int] = None,
    boot_reason: Optional[str] = None,
) -> None:
    """Append one row measuring a warm server's own boot: spawn -> endpoint
    bound (`listener_secs`) and spawn -> ready to answer (`ready_secs`).

    `parent_pid` (default `os.getppid()`) and `boot_reason` (supervisor
    respawn / door spawn / election / handover, as the caller names it;
    omitted when unnamed) make a restart attributable from disk.

    THE MEASUREMENT THREE OTHER FILES CANNOT PRODUCE. Boot time has been
    argued all week from proxies, and every proxy is censored by WHEN
    CALLERS HAPPENED TO CALL: `client-cold.jsonl` samples an outage only
    when someone dispatched into it (42 of 121 windows hold a single miss
    and measure 0s, and the two defensible readings of that file disagree
    9x on the median); `telemetry.jsonl`'s server-succession gaps are
    bounded the other way, because the next server does not start until a
    caller arrives to trigger a spawn, so they measure caller absence as
    much as boot. This row measures the interval directly, inside the
    process whose boot it is, and no caller appears in it at all.

    Both numbers, not one: an endpoint that is bound will accept a
    connection, but the op registry preloads AFTER election
    (`_preload_op_registry`, ~703ms of imports on the first dispatch it
    exists to spare), so "connectable" and "will answer promptly" are
    different instants and a client that reaches the first still waits for
    the second.

    Best-effort: never raises, matching every other recorder here.
    """
    record = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "listener_secs": round(listener_secs, 3),
        "ready_secs": round(ready_secs, 3),
        "pid": pid,
        "parent_pid": os.getppid() if parent_pid is None else parent_pid,
    }
    if boot_reason is not None:
        record["boot_reason"] = boot_reason
    path = server_boot_path(engine_root)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with locked_write.held_lock(path, holder_label="warm.telemetry.server_boot", timeout=BEST_EFFORT_LOCK_TIMEOUT_SECS):
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception:
        return


PROCESS_STARTS_FILENAME = "process-starts.jsonl"


def process_starts_path(engine_root: Optional[Path] = None) -> Path:
    return svc_dir(engine_root) / PROCESS_STARTS_FILENAME


def record_process_start(
    *,
    pid: int,
    role: str,
    parent_pid: Optional[int] = None,
    reason: Optional[str] = None,
    engine_root: Optional[Path] = None,
) -> None:
    """Append one row per process start (`role`: server / pool worker /
    supervisor, as the caller names it) so a restart or a replaced pool
    worker is attributable from disk. `parent_pid` defaults to
    `os.getppid()`; `reason` is omitted when unnamed. Best-effort: never
    raises. No production caller yet (speculative: server/supervisor start
    sites are the intended consumers, as is `boot_reason` on
    `record_server_boot`)."""
    record = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "pid": pid,
        "role": role,
        "parent_pid": os.getppid() if parent_pid is None else parent_pid,
    }
    if reason is not None:
        record["reason"] = reason
    path = process_starts_path(engine_root)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with locked_write.held_lock(path, holder_label="warm.telemetry.process_starts", timeout=BEST_EFFORT_LOCK_TIMEOUT_SECS):
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception:
        return


def server_boot_samples(engine_root: Optional[Path] = None) -> list:
    path = server_boot_path(engine_root)
    rows: list = []
    try:
        with path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        return []
    return rows


ELECTION_LOST_FILENAME = "election-lost.jsonl"


def election_lost_path(engine_root: Optional[Path] = None) -> Path:
    return svc_dir(engine_root) / ELECTION_LOST_FILENAME


def record_election_lost(
    *,
    endpoint: str,
    token: Optional[str] = None,
    pid: Optional[int] = None,
    lost_secs: Optional[float] = None,
    engine_root: Optional[Path] = None,
) -> None:
    """Append one row for a boot that ended at `election.ElectionLost` --
    the outcome `warm/server.py :: _run_guarded` previously reported ONLY
    by printing to `sys.stderr`, which `ops.ceremony.detached_spawn.
    spawn_detached` opens as `subprocess.DEVNULL` for every detached child.
    A failed succession attempt reached no file on disk at all, so every
    exit-reason census in the 2026-08-26 succession investigation was blind
    to them and censored upward
    (docs/research/2026-08-26-repo-warm-succession.md § 5.1, § 5.5).

    A SEPARATE FILE, not a `telemetry.jsonl` row, for the same reason
    `client_cold_path` is separate: that file is one row per server LIFE,
    written by `ServerTelemetry.flush()` from a `_ServerContext` -- and a
    losing process has no context, deliberately (the context is not
    constructed until after the election is won). This recorder runs
    pre-context, like `record_server_boot`, and writes only its own file:
    a process that lost the election must never touch the winner's
    artifacts, which is the same invariant `main`'s docstring states for
    the breadcrumb.

    `lost_secs` is spawn -> loss, available only when the spawner stamped
    `SPAWN_EPOCH_ENV`; omitted rather than invented otherwise, matching
    `record_server_boot`'s refusal to guess a start.

    VOLUME. This fires once per LOSING spawn, and losing spawns are most
    numerous under exactly the conditions that already produced 1600 client
    misses in 13 seconds
    (state/bug-backlog/2026-08-26-sixteen-hundred-warm-misses-in-thirteen-
    seconds.yaml). Sized for a burst: one small append under the same
    `held_lock` every writer here uses, and never-raises, so a storm
    degrades to missing rows rather than to failing exits.
    """
    record: dict = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "endpoint": endpoint,
    }
    if token is not None:
        record["token"] = token
    if pid is not None:
        record["pid"] = pid
    if lost_secs is not None:
        record["lost_secs"] = round(lost_secs, 3)
    path = election_lost_path(engine_root)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with locked_write.held_lock(path, holder_label="warm.telemetry.election_lost", timeout=BEST_EFFORT_LOCK_TIMEOUT_SECS):
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception:
        return


def election_lost_samples(engine_root: Optional[Path] = None) -> list:
    path = election_lost_path(engine_root)
    rows: list = []
    try:
        with path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        return []
    return rows


WORKER_POOL_DEPTH_FILENAME = "worker-pool-depth.jsonl"
WORKER_POOL_DEPTH_MAX_BYTES = 2 * 1024 * 1024
WORKER_POOL_DEPTH_HEARTBEAT_SECS = 600.0
_LAST_DEPTH_WRITE: "dict[tuple, tuple]" = {}


def worker_pool_depth_path(engine_root: Optional[Path] = None) -> Path:
    """`<svc dir>/worker-pool-depth.jsonl` -- one row per idle-watchdog tick
    that sampled a running server's live `_worker_loop` thread count
    (`warm/server.py :: _ServerContext.worker_pool_depth`, plan
    2026-09-06-warm-engine-survival-and-door-measurement.md T1). A depth
    below `WORKER_POOL_SIZE` (30) is the die-off `_worker_loop`'s own
    `except Exception` guard exists to close -- this is the only recorder
    that can ever observe one, since nothing else counts live worker
    threads."""
    return svc_dir(engine_root) / WORKER_POOL_DEPTH_FILENAME


def record_worker_pool_depth(
    *,
    depth: int,
    pid: int,
    engine_root: Optional[Path] = None,
    size: Optional[int] = None,
    ceiling: Optional[int] = None,
    holders: Optional[list] = None,
) -> None:
    """Append one row recording a running server's live worker-thread
    count, sampled on the idle watchdog's own bounded tick
    (`_ServerContext._idle_tick`, every `_IDLE_WATCHDOG_POLL_SECS`) --
    never a new sampling process or loop of its own (CLAUDE.md § Load
    norm).

    Best-effort: never raises, matching every other recorder here. Writes only when the depth
    differs from this process's last written depth for the file, or after
    `WORKER_POOL_DEPTH_HEARTBEAT_SECS`: the only consumer reads a depth below
    `WORKER_POOL_SIZE`, which a change row always carries.

    `size` (the live heavy gate size), `ceiling` (the executor's worker count) and `holders` (ops
    holding a task past the stall threshold) ride on the row and count in the change test; `depth`
    keeps its meaning.
    """
    record = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "depth": depth,
        "pid": pid,
    }
    if size is not None:
        record["size"] = size
    if ceiling is not None:
        record["ceiling"] = ceiling
    if holders is not None:
        record["holders"] = sorted(str(op) for op in holders)
    signature = (depth, size, ceiling, tuple(record.get("holders") or ()))
    path = worker_pool_depth_path(engine_root)
    key = (str(path), pid)
    now = time.monotonic()
    last = _LAST_DEPTH_WRITE.get(key)
    if last is not None and last[0] == signature and now - last[1] < WORKER_POOL_DEPTH_HEARTBEAT_SECS:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with locked_write.held_lock(path, holder_label="warm.telemetry.worker_pool_depth", timeout=BEST_EFFORT_LOCK_TIMEOUT_SECS):
            try:
                if path.stat().st_size > WORKER_POOL_DEPTH_MAX_BYTES:
                    os.replace(path, path.with_name(path.name + ".1"))
            except OSError:
                pass
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        _LAST_DEPTH_WRITE[key] = (signature, now)
    except Exception:
        return


REQUEST_TELEMETRY_FILENAME = "request-telemetry.jsonl"
REQUEST_TELEMETRY_KEEP = 512
# How much request history does diagnosing a pool stall need? One incident window, not weeks:
# a row is ~0.4 KiB, so 16 MiB holds ~40k requests per generation. Retained bytes are bounded by
# REQUEST_TELEMETRY_MAX_BYTES * (REQUEST_TELEMETRY_GENERATIONS + 1).
REQUEST_TELEMETRY_MAX_BYTES = 16 * 1024 * 1024
REQUEST_TELEMETRY_GENERATIONS = 2
SLOW_REQUEST_SECS = 8.0

_REQUESTS: "collections.deque" = collections.deque(maxlen=REQUEST_TELEMETRY_KEEP)


def request_telemetry_path(engine_root: Optional[Path] = None) -> Path:
    """`<svc dir>/request-telemetry.jsonl` -- per-request rows flushed from
    the in-memory ring by `flush_requests`."""
    return svc_dir(engine_root) / REQUEST_TELEMETRY_FILENAME


def record_request(
    *,
    op: Optional[str] = None,
    session: Optional[str] = None,
    enqueue_ts: Optional[float] = None,
    start_ts: Optional[float] = None,
    end_ts: Optional[float] = None,
    busy_workers: Optional[int] = None,
    outcome: Optional[str] = None,
    pid: Optional[int] = None,
    worker_pid: Optional[int] = None,
    lane: Optional[str] = None,
    dispatch_key: Optional[str] = None,
    slow_phase: Optional[str] = None,
    spans: Optional[list] = None,
    drive_fault: Optional[str] = None,
    drive: Optional[str] = None,
    cpu_ms: Optional[float] = None,
) -> None:
    """Append one request row to the bounded in-memory ring. No I/O, never
    raises; the oldest row is evicted past `REQUEST_TELEMETRY_KEEP`. Keys
    whose value is None are omitted. `cpu_ms` is the dispatching thread's
    `time.thread_time()` delta in ms (rounded to 0.1), never process CPU. `worker_pid` is the pool worker that
    ran the request, `lane` the pool lane, `dispatch_key` the pool's
    in-flight claim key, `slow_phase` the guard or phase that spent the
    most time and `spans` its per-phase timings (preuse dispatches).
    `drive_fault` (`drive_stall` | `enospc`) and `drive` name the drive whose
    fault failed this one request."""
    try:
        fields = {
            "op": op,
            "session": session,
            "enqueue_ts": enqueue_ts,
            "start_ts": start_ts,
            "end_ts": end_ts,
            "busy_workers": busy_workers,
            "outcome": outcome,
            "pid": pid,
            "worker_pid": worker_pid,
            "lane": lane,
            "dispatch_key": dispatch_key,
            "slow_phase": slow_phase,
            "spans": spans,
            "drive_fault": drive_fault,
            "drive": drive,
            "cpu_ms": round(cpu_ms, 1) if cpu_ms is not None else None,
        }
        row = {k: v for k, v in fields.items() if v is not None}
        if enqueue_ts is not None and start_ts is not None:
            row["queue_wait_ms"] = (start_ts - enqueue_ts) * 1000.0
        _REQUESTS.append(row)
    except Exception:
        return


def request_samples() -> list:
    """Snapshot of the ring, oldest first."""
    return list(_REQUESTS)


def slow_request_rows(rows, threshold_secs: float = SLOW_REQUEST_SECS) -> list:
    """Pure filter: the rows whose `end_ts - enqueue_ts` exceeds
    `threshold_secs`, each reduced to op, session, queue_wait_ms and
    busy_workers (absent keys omitted). Rows lacking either timestamp are
    skipped."""
    out: list = []
    for r in rows:
        enq, end = r.get("enqueue_ts"), r.get("end_ts")
        if enq is None or end is None or end - enq <= threshold_secs:
            continue
        out.append({k: r[k] for k in ("op", "session", "queue_wait_ms", "busy_workers") if k in r})
    return out


def flush_requests(engine_root: Optional[Path] = None) -> None:
    """Drain the ring into `request_telemetry_path` with one locked append. Its only per-request
    disk write; the request path itself writes the ring only, and callers flush on a slow request,
    a stall watcher or the idle tick. Consumer: stall diagnosis and `warm_restart_stall_bench`.
    Best-effort: never raises; rows are dropped if the lock or write fails.

    Size bound: under the held lock the file rotates (log_rotation cascade) before an append that
    would pass `REQUEST_TELEMETRY_MAX_BYTES`, and a rotated generation still over the cap (a file
    that grew unbounded before this bound) is deleted, not retained. One stat per flush.

    Trap: rotation can decline (a peer holds the file open, or the chain overran its join bound);
    the append then proceeds, so the cap is best-effort for that flush and the next flush retries."""
    rows: list = []
    try:
        while True:
            rows.append(_REQUESTS.popleft())
    except IndexError:
        pass
    if not rows:
        return
    path = request_telemetry_path(engine_root)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with locked_write.held_lock(path, holder_label="warm.telemetry.requests", timeout=BEST_EFFORT_LOCK_TIMEOUT_SECS):
            payload = "".join(json.dumps(_compact_row(r), ensure_ascii=False) + "\n" for r in rows)
            _rotate_requests_before_append(path, len(payload.encode("utf-8")))
            with path.open("a", encoding="utf-8") as fh:
                fh.write(payload)
    except Exception:
        return


_FAST_OK_DROPPED_KEYS = ("spans", "dispatch_key", "slow_phase")


def _compact_row(row: dict) -> dict:
    """The persisted form of a ring row. A fast `ok` row loses `spans`, `dispatch_key` and
    `slow_phase`: their only consumer is stall diagnosis, which reads slow or failed rows, and
    the preuse `spans` list is most of a row's bytes. The ring keeps the full row in memory."""
    enq, end = row.get("enqueue_ts"), row.get("end_ts")
    if row.get("outcome") != "ok" or enq is None or end is None or end - enq > SLOW_REQUEST_SECS:
        return row
    if row.get("drive_fault") or not any(k in row for k in _FAST_OK_DROPPED_KEYS):
        return row
    return {k: v for k, v in row.items() if k not in _FAST_OK_DROPPED_KEYS}


def _rotate_requests_before_append(path: Path, incoming_bytes: int) -> None:
    """Rotate `path` when `incoming_bytes` more would pass the cap; drop an over-cap generation."""
    from coordinator_core.telemetry import log_rotation

    cap = REQUEST_TELEMETRY_MAX_BYTES
    if not log_rotation.rotate_if_needed(
        path,
        threshold_bytes=max(1, cap - incoming_bytes),
        max_generations=REQUEST_TELEMETRY_GENERATIONS,
    ):
        return
    rotated = log_rotation._generation_path(path, 1)
    try:
        if rotated.stat().st_size > cap:
            rotated.unlink()
    except OSError:
        pass


PUSH_SWEEP_FILENAME = "push-sweep.jsonl"


def push_sweep_path(engine_root: Optional[Path] = None) -> Path:
    """`<svc dir>/push-sweep.jsonl` -- one row per push-cadence sweep."""
    return svc_dir(engine_root) / PUSH_SWEEP_FILENAME


def record_sweep(
    pushed: list,
    skipped: list,
    failed: list,
    *,
    not_reached: Optional[list] = None,
    backoff: Optional[dict] = None,
    ahead: Optional[list] = None,
    elapsed_secs: Optional[float] = None,
    engine_root: Optional[Path] = None,
) -> None:
    """Append one row naming the repos a sweep pushed, skipped and failed,
    and those it owed and did not attempt (`not_reached`, never a clean repo).
    `ahead` lists the repos judged to have outstanding work at sweep start and
    `elapsed_secs` is the sweep's duration (3 places); each key is written only
    when given.
    `backoff` maps each repo still inside a failure backoff to its consecutive
    failed-sweep count (those repos also appear in `skipped`); the key is
    omitted when empty.

    Best-effort: never raises, matching every other recorder here.
    """
    record = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "pid": os.getpid(),
        "pushed": [str(p) for p in pushed],
        "skipped": [str(p) for p in skipped],
        "failed": [str(p) for p in failed],
        "not_reached": [str(p) for p in (not_reached or [])],
    }
    if backoff:
        record["backoff"] = {str(p): n for p, n in backoff.items()}
    if ahead is not None:
        record["ahead"] = [str(p) for p in ahead]
    if elapsed_secs is not None:
        record["elapsed_secs"] = round(float(elapsed_secs), 3)
    path = push_sweep_path(engine_root)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with locked_write.held_lock(path, holder_label="warm.telemetry.push_sweep", timeout=BEST_EFFORT_LOCK_TIMEOUT_SECS):
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception:
        return


def worker_pool_depth_samples(engine_root: Optional[Path] = None) -> list:
    path = worker_pool_depth_path(engine_root)
    rows: list = []
    try:
        with path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        return []
    return rows


BOOT_WAIT_FILENAME = "client-boot-wait.jsonl"


def boot_wait_path(engine_root: Optional[Path] = None) -> Path:
    return svc_dir(engine_root) / BOOT_WAIT_FILENAME


def record_client_boot_wait(
    *,
    waited_secs: float,
    served: bool,
    deadline_secs: float,
    engine_root: Optional[Path] = None,
) -> None:
    """Append one row for a bounded warm-boot wait entered by a client.

    THE MEASUREMENT NOBODY HAD. Before this, the interval between a
    detached spawn and the first call that server accepted was supplied by
    a human retrying by hand, so every number on record was an operator's
    patience, not a boot. `waited_secs` is measured from the moment the
    client's own dispatch missed (which is also the moment its spawn
    attempt went out) to the moment a warm server served it, or to the
    deadline when none did -- `served` says which. Rows accumulate across
    processes exactly like `record_client_cold_fallback`'s, and are the
    only evidence that can settle whether this box's boot is seconds or
    minutes.

    Best-effort: never raises, same contract as
    `record_client_cold_fallback` -- an instrument may not be the reason
    an op fails.
    """
    record = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "waited_secs": round(waited_secs, 3),
        "served": served,
        "deadline_secs": deadline_secs,
    }
    path = boot_wait_path(engine_root)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with locked_write.held_lock(path, holder_label="warm.telemetry.boot_wait", timeout=BEST_EFFORT_LOCK_TIMEOUT_SECS):
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception:
        return


def boot_wait_samples(engine_root: Optional[Path] = None) -> list:
    path = boot_wait_path(engine_root)
    rows: list = []
    try:
        with path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        return []
    return rows


#: Longest a hot-path engine-root read waits on the filesystem. Same contract as
#: `server._bounded_fs_step` (not imported: server imports this module).
_FS_READ_DEADLINE_SECS = 0.2

#: Last answered value per read key, served (marked stale) while the filesystem does not answer.
_LAST_READ: "dict[str, Any]" = {}


def _bounded_fs_read(key: str, fn: Callable[[], Any], default: Any) -> Any:
    """`fn()` bounded by `_FS_READ_DEADLINE_SECS`; `default` when the filesystem does not answer.
    A kernel-blocked open cannot be cancelled, so the caller stops waiting and the stalled key
    answers `default` at once until the call returns."""
    from coordinator_core.bounded_io import run_bounded

    try:
        return run_bounded(key, fn, deadline=_FS_READ_DEADLINE_SECS, default=default)
    except Exception:  # noqa: BLE001 -- advisory read: never raises into an op
        return default


_UNANSWERED = object()


def _count_lines(path: Path) -> int:
    try:
        with path.open("r", encoding="utf-8") as fh:
            return sum(1 for _ in fh)
    except OSError:
        return 0


def client_cold_count_or_unknown(engine_root: Optional[Path] = None) -> Optional[int]:
    """File-sourced client cold-fallback row count, or None when the read did not answer in time."""
    path = client_cold_path(engine_root)
    key = f"telemetry-read:{path}"
    value = _bounded_fs_read(key, lambda: _count_lines(path), _UNANSWERED)
    if value is _UNANSWERED:
        return None
    _LAST_READ[key] = value
    return value  # type: ignore[return-value]


def client_cold_count(engine_root: Optional[Path] = None) -> int:
    """Row count of the client cold-fallback file. A read that does not answer within the deadline
    returns the last answered count for this path, else 0; `client_cold_count_or_unknown` tells
    the cases apart."""
    value = client_cold_count_or_unknown(engine_root)
    if value is not None:
        return value
    last = _LAST_READ.get(f"telemetry-read:{client_cold_path(engine_root)}")
    return last if isinstance(last, int) else 0


def _sum_warm_cold(path: Path) -> "tuple[int, int]":
    warm_count = 0
    cold_count = 0
    try:
        with path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                warm_count += record.get("warm_count", 0) or 0
                cold_count += record.get("cold_count", 0) or 0
    except OSError:
        pass
    return warm_count, cold_count


def warm_rate(engine_root: Optional[Path] = None) -> dict:
    """Warm/cold counts from the server telemetry file plus the client cold-fallback file. Each read
    is bounded; a read that does not answer serves its last answered value (0 when none) and the
    result carries `stale: True`."""
    path = telemetry_path(engine_root)
    key = f"telemetry-read:{path}"
    stale = False
    pair = _bounded_fs_read(key, lambda: _sum_warm_cold(path), _UNANSWERED)
    if pair is _UNANSWERED:
        stale = True
        pair = _LAST_READ.get(key, (0, 0))
    else:
        _LAST_READ[key] = pair
    warm_count, cold_count = pair  # type: ignore[misc]

    client_cold = client_cold_count_or_unknown(engine_root)
    if client_cold is None:
        stale = True
        client_cold = client_cold_count(engine_root)
    cold_count += client_cold

    total = warm_count + cold_count
    return {
        "warm_count": warm_count,
        "cold_count": cold_count,
        "total": total,
        "warm_rate": (warm_count / total) if total else None,
        "stale": stale,
    }


DEGRADE_FILENAME = "degrade.jsonl"

#: A request WAS delivered to a transport handler and this process chose
#: (or was forced) to answer without the served warm response -- the
#: distinction PM ruling 2 draws against the HARNESS-side silent fail-open
#: `http-hook-loopback`/`http-front-door`'s own `cannot_observe_reason`
#: already names: that reason is honest about the caller never reaching us
#: at all, and silent about what happens once one does. `kind="cold_run"`
#: is this module's answer for the latter.
KIND_COLD_RUN = "cold_run"

KIND_HOOK_TIMEOUT = "hook_timeout"

KIND_COLD_FAILED = "cold_failed"

# A plane reusing a kind owns a cause prefix and a filtered reader over
# `degrade_samples` (`_dialect.dialect_degrade_rows`,
# `door_install.install_door_degrade_rows`); an unfiltered count mixes planes.
DEGRADE_KINDS = frozenset({KIND_COLD_RUN, KIND_HOOK_TIMEOUT, KIND_COLD_FAILED})


def degrade_path(engine_root: Optional[Path] = None) -> Path:
    """`<svc dir>/degrade.jsonl` -- the durable sink `record_degrade`
    appends to, resolved through the same `svc_dir()` every other recorder
    in this module uses. A stderr print into a hook response is not
    something anyone reads a week later (module NEGATIVE-SPEC's sibling
    recorders make the identical argument for their own on-disk homes);
    this file is what makes "running cold for weeks" a fact recoverable
    from disk rather than a reconstructed session transcript."""
    return svc_dir(engine_root) / DEGRADE_FILENAME


def record_degrade(
    *,
    kind: str,
    cause: str,
    engine_root: Optional[Path] = None,
    session_id: Optional[str] = None,
    op: Optional[str] = None,
) -> None:
    """Append one attributable, durable row recording a cold run or a
    hook-budget overrun -- the sink `transports.json`'s `degrade_signal`
    field points callers at for `http-hook-loopback` (PM ruling 2).

    `kind` must be one of `DEGRADE_KINDS` (`KIND_COLD_RUN` /
    `KIND_HOOK_TIMEOUT`); an unrecognized kind is a caller bug and raised
    loudly here, matching `ServerTelemetry.record_exit`'s identical
    contract for its own closed `EXIT_REASONS` set -- this instrument must
    never silently accept a kind nothing downstream can attribute.

    `cause` is a short, free-text, human-attributable reason (naming the
    call site and what was observed), never omitted -- an empty cause row
    is exactly the escape clause AC15 exists to close for the schema, and
    this recorder does not reopen it for its own payload.

    `session_id` and `op`, when given and non-empty, are written as row
    fields so a degrade row can be matched to its caller; absent otherwise.

    Best-effort: never raises past the point `kind` is validated, mirroring
    every other recorder in this module -- an instrument may not be the
    reason the request it is describing also fails.
    """
    if kind not in DEGRADE_KINDS:
        raise ValueError(f"unknown degrade kind: {kind!r}, expected one of {sorted(DEGRADE_KINDS)}")
    record = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "kind": kind,
        "cause": cause,
    }
    if session_id:
        record["session_id"] = session_id
    if op:
        record["op"] = op
    path = degrade_path(engine_root)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with locked_write.held_lock(path, holder_label="warm.telemetry.degrade", timeout=BEST_EFFORT_LOCK_TIMEOUT_SECS):
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception:
        return


OWNER_REFUSAL_LOG_INTERVAL_SECS = 3600.0


def record_owner_refusal(reason: str, detail: str, engine_root: Optional[Path] = None) -> None:
    """One ``degrade.jsonl`` row for a refusal that rests on who owns the engine (``not_engine_owner``,
    ``restricted_token``, ``foreign_pipe_owner``), at most one per reason and
    ``OWNER_REFUSAL_LOG_INTERVAL_SECS``: every hook call meets it again. door.c's
    ``door_log_owner_refusal`` shares the ``<reason>.marker`` files. Never raises."""
    try:
        marker = svc_dir(engine_root) / f"{reason}.marker"
        try:
            if abs(time.time() - marker.stat().st_mtime) < OWNER_REFUSAL_LOG_INTERVAL_SECS:
                return
        except OSError:
            pass
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_bytes(b"")
        os.utime(marker)
        record_degrade(kind=KIND_COLD_RUN, cause=f"{reason}: {detail}", engine_root=engine_root)
    except Exception:  # noqa: BLE001 -- an instrument never fails its caller
        return


def degrade_samples(engine_root: Optional[Path] = None) -> list:
    """Parsed `degrade.jsonl` rows; `[]` when the file is absent or the read does not answer in time."""
    path = degrade_path(engine_root)
    return _bounded_fs_read(f"telemetry-read:{path}", lambda: _read_degrade_rows(path), [])


def _read_degrade_rows(path: Path) -> list:
    rows: list = []
    try:
        with path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        return []
    return rows


DOOR_COLD_LEG_KILL_CAUSE_PREFIX = "door.cold_leg_kill"


def door_cold_leg_kill_rows(engine_root: Optional[Path] = None) -> list:
    """Every `degrade_samples` row with `kind == KIND_HOOK_TIMEOUT` and a cause starting
    `DOOR_COLD_LEG_KILL_CAUSE_PREFIX`, oldest first. Never raises: an unreadable or absent sink
    reads as `[]`."""
    try:
        return [
            row
            for row in degrade_samples(engine_root)
            if isinstance(row, dict)
            and row.get("kind") == KIND_HOOK_TIMEOUT
            and str(row.get("cause", "")).startswith(DOOR_COLD_LEG_KILL_CAUSE_PREFIX)
        ]
    except Exception:  # noqa: BLE001 -- advisory reader
        return []


PUBLISH_WARM_FILENAME = "publish-warm.jsonl"


def publish_warm_path(engine_root: Optional[Path] = None) -> Path:
    """`<svc dir>/publish-warm.jsonl` -- one row per publish-path attempt to
    warm the round's successor listener (C9,
    docs/plans/2026-09-01-a-guard-that-cannot-reach-warmth-still-r.md).

    A SEPARATE FILE, not a fold-in to `TELEMETRY_FILENAME` or
    `ELECTION_LOST_FILENAME`: this row is written by the PUBLISHING
    process, at `percolate.round.step_commit`'s call site, never by a
    server life or a losing election -- neither existing file's writer is
    this one, and folding in would blur which process wrote which row."""
    return svc_dir(engine_root) / PUBLISH_WARM_FILENAME


def record_publish_warm_attempt(
    *,
    stamped: bool,
    listener_reachable: Optional[bool] = None,
    engine_root: Optional[Path] = None,
) -> None:
    """Append one row recording a publish-path attempt to warm the round's
    successor listener (C9's spawn-attribution row, folded in from C1 per
    review -- not `record_election_lost`'s mirror, not a `listener_secs`/
    `ready_secs` split, not a dedicated test file: one row).

    `stamped=False` is the POSITIVELY DETECTED unstamped-destination case
    (`warm.engine_root.is_engine_root` returned False against
    `context.dest_repo_root`) -- recorded here explicitly rather than
    silently returning, which is exactly the gap C9's chunk body names
    (finding #4: `ensure_listener`'s `is_engine_root` gate returns `None`
    silently against an unstamped root, which would otherwise make the
    publish-warm attempt spawn nothing, log nothing, and pass any test
    asserting only "no exception").

    `listener_reachable` is omitted when `stamped` is False (no listener
    call was ever attempted); when `stamped` is True it is
    `supervisor.ensure_listener(...)  is not None` -- True means a live
    listener already answered, False means the call fell through to its
    own fail-open spawn-or-debounce path (§ `ensure_listener`'s own
    docstring: never a raise, never a wait for a boot).

    Best-effort: never raises, matching every other recorder in this
    module -- this instrument must never be the reason a publish round
    fails."""
    record: dict = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "stamped": bool(stamped),
    }
    if listener_reachable is not None:
        record["listener_reachable"] = bool(listener_reachable)
    path = publish_warm_path(engine_root)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with locked_write.held_lock(path, holder_label="warm.telemetry.publish_warm", timeout=BEST_EFFORT_LOCK_TIMEOUT_SECS):
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception:
        return


def publish_warm_samples(engine_root: Optional[Path] = None) -> list:
    path = publish_warm_path(engine_root)
    rows: list = []
    try:
        with path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        return []
    return rows


def skew_exit_summary(engine_root: Optional[Path] = None, since: Any = None) -> dict:
    """Summarise `exit_reason == "skew"` lines of `telemetry_path(engine_root)`
    as `{total, by_day, by_detail, drained, cut}`. `since` (a `YYYY-MM-DD...`
    string, `date` or `datetime`) drops lines flushed before that day; with a
    `since`, a line lacking `flushed_at` is dropped. Malformed lines and an
    absent file are skipped (zeroed summary). `by_detail` keys an absent
    `exit_detail` as "unknown".
    """
    summary: dict = {"total": 0, "by_day": {}, "by_detail": {}, "drained": 0, "cut": 0}
    since_day = since.isoformat()[:10] if hasattr(since, "isoformat") else (str(since)[:10] if since else None)
    try:
        text = telemetry_path(engine_root).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return summary
    for line in text.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict) or row.get("exit_reason") != EXIT_REASON_SKEW:
            continue
        flushed = row.get("flushed_at")
        day = flushed[:10] if isinstance(flushed, str) and len(flushed) >= 10 else None
        if since_day is not None and (day is None or day < since_day):
            continue
        summary["total"] += 1
        day_key = day or "unknown"
        summary["by_day"][day_key] = summary["by_day"].get(day_key, 0) + 1
        detail = row.get("exit_detail")
        detail_key = detail if isinstance(detail, str) and detail else "unknown"
        summary["by_detail"][detail_key] = summary["by_detail"].get(detail_key, 0) + 1
        drain = row.get("skew_drain")
        if isinstance(drain, dict):
            for key in ("drained", "cut"):
                value = drain.get(key)
                if isinstance(value, int) and not isinstance(value, bool):
                    summary[key] += value
    return summary


class ServerTelemetry:

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        transport: Optional[str] = None,
        engine_token: Optional[str] = None,
    ) -> None:
        # `transport` names which transport's life this row describes, and is
        # OMITTED from `snapshot()` when None. That default is what keeps the
        # pipe server's rows byte-identical to the ~seven days already on disk.
        # It exists because the HTTP transport was untelemetered until
        # 2026-08-26 and, once it is not, both transports append to the SAME
        # `telemetry.jsonl` -- an undifferentiated file would silently change
        # the denominator under every existing census. Absence therefore means
        # "the pipe server, or a row written before this field", and a reader
        # separating the two populations filters on the presence of this key
        # rather than inferring one.
        # `engine_token` names WHICH ENGINE GENERATION this life served, and
        # is OMITTED from `snapshot()` when None, on the identical contract as
        # `transport` above -- absence means "a row written before this field",
        # never "no token".
        #
        # WHY IT IS LOAD-BEARING RATHER THAN DECORATIVE: `supervisor_pipe_name`
        # embeds `skew.compute_client_token(root)`, so an old-token and a
        # new-token generation elect on DISTINCT pipe names and legitimately
        # coexist during a stamp rotation's drain window. A concurrent-listener
        # high-water taken across the whole file therefore counts that designed
        # overlap as if it were orphaning, and can never fall to 1 no matter how
        # correct the election is. Keying lifetimes by this field is what turns
        # that census from an unfalsifiable global number into the per-generation
        # one the single-instance property is actually about.
        self._lock = threading.Lock()
        self._clock = clock
        self._transport = transport
        self._engine_token = engine_token
        self._started_monotonic = clock()
        self._served_count = 0
        self._warm_count = 0
        self._cold_count = 0
        self._exit_reason: Optional[str] = None
        self._exit_detail: Optional[str] = None
        self._skew_drain: Optional[dict] = None

    def record_invocation(self, *, warm: bool) -> int:
        with self._lock:
            self._served_count += 1
            if warm:
                self._warm_count += 1
            else:
                self._cold_count += 1
            return self._served_count

    def served_count(self) -> int:
        with self._lock:
            return self._served_count

    def record_exit(self, reason: str, detail: Optional[str] = None) -> None:
        """Record why this server is exiting. `reason` must be one of
        `EXIT_REASONS` (skew / superseded / idle-demotion / operator-stop /
        degraded).

        `detail` is an optional free-text refinement of `reason`, surfaced
        as `exit_detail` and OMITTED when absent, so every row written
        before this existed keeps its exact shape and no reader has to
        learn a new key to keep working. Its first use is the skew axis
        (`warm.skew.SKEW_AXIS_SOURCE` / `SKEW_AXIS_TOKEN`, comma-joined
        when both hold): `skew` was the largest exit reason on this box and
        collapsed two mechanisms whose remediations point in opposite
        directions, so the aggregate could not tell anyone which one to go
        fix.

        First call wins -- a server exits at most once (`warm.lifecycle`'s
        single-shot guard), so a second call is a caller bug, not a
        legitimate second exit; it is silently ignored rather than raised,
        since telemetry recording must never be the reason a shutdown
        sequence fails (module docstring's negative-spec).
        """
        if reason not in EXIT_REASONS:
            raise ValueError(f"unknown exit reason: {reason!r}, expected one of {sorted(EXIT_REASONS)}")
        with self._lock:
            if self._exit_reason is None:
                self._exit_reason = reason
                self._exit_detail = detail

    def record_skew_drain(self, drained: int, cut: int, drain_secs: float) -> None:
        """Record the outcome of a skew exit's in-flight drain: `drained`
        requests finished inside the ceiling, `cut` were still running at it,
        over `drain_secs`. Flushed as `skew_drain` on the exit line and absent
        when never called. Last call wins; never raises.
        """
        with self._lock:
            self._skew_drain = {
                "drained": int(drained),
                "cut": int(cut),
                "drain_secs": float(drain_secs),
            }

    def snapshot(self) -> dict:
        with self._lock:
            record = {
                "served_count": self._served_count,
                "warm_count": self._warm_count,
                "cold_count": self._cold_count,
                "exit_reason": self._exit_reason,
                "life_seconds": self._clock() - self._started_monotonic,
            }
            if self._exit_detail is not None:
                record["exit_detail"] = self._exit_detail
            if self._skew_drain is not None:
                record["skew_drain"] = dict(self._skew_drain)
            if self._transport is not None:
                record["transport"] = self._transport
            if self._engine_token is not None:
                record["engine_token"] = self._engine_token
            return record

    def flush(self, *, engine_root: Optional[Path] = None) -> None:
        record = self.snapshot()
        record["flushed_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

        path = telemetry_path(engine_root)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with locked_write.held_lock(path, holder_label="warm.telemetry", timeout=BEST_EFFORT_LOCK_TIMEOUT_SECS):
                with path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        except Exception:
            return
