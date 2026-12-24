"""coordinator_core.warm.client — client-side warm-pipe preamble.

Purpose: C15 of docs/plans/2026-08-16-one-engine-for-the-whole-box.md. The
warm preamble `coordinator_core.invoke.__main__.main()` runs BEFORE its
existing (verbatim, unmodified) cold dispatch path: resolve this engine
clone's server pipe name, skip straight to cold when warmth is disabled,
attempt one framed-NDJSON request/response over the pipe, and fall back to
cold on any outcome other than a well-formed, non-skewed JSON-RPC response.

NO CLIENT EVER WAITS FOR A SERVER TO BOOT -- design change 2026-08-15
(this chunk's own plan body), superseding an earlier "spawn then poll to
START_DEADLINE 2.0s at 25ms". The only trigger this module ever spawns on
is `FileNotFoundError` (no pipe -- nobody home), and a spawn is followed
IMMEDIATELY by going cold this call, never by waiting or retrying the
open. Every other outcome in the table below goes cold with no spawn.
Rationale (not re-litigated here): with C24's idle demotion, the no-pipe
case stops being a rare cold start and becomes the ordinary first call
after every quiet period -- waiting would turn the cool-down into a
recurring latency penalty. Spawn-and-go-cold costs exactly ONE cold
invocation (the same ~273ms p50 a client would pay with no warm engine at
all); every call after it is warm.

THE ANTI-STORM TABLE (verbatim intent from the plan body -- this table IS
the chunk, not a detail):
    FileNotFoundError (errno 2)      -- THE ONLY SPAWN TRIGGER, then cold.
                                         Also what a genuinely-absent pipe
                                         AND a momentarily pool-starved one
                                         (fewer listening instances than
                                         simultaneous openers) both surface
                                         as -- see `warm.server`'s
                                         `PENDING_LISTENER_POOL_SIZE`
                                         (problem 3 of the 2026-08-19
                                         concurrency problem set), which
                                         closes the pool-starved case at
                                         its source rather than asking this
                                         table to tell the two apart after
                                         the fact.
    OSError winerror == 231          -- ERROR_PIPE_BUSY: server up, go cold
                                         this call, never spawn. Verified
                                         live on this box 2026-08-15: does
                                         NOT surface as a named exception
                                         subclass -- plain OSError,
                                         winerror=231, errno=22, because
                                         CPython's winerror-to-errno table
                                         has no entry for 231. MUST branch
                                         on `e.winerror`, never on
                                         exception class, or a busy-server
                                         OSError misclassifies as "no
                                         pipe" and re-triggers the ~49-
                                         process spawn storm this table
                                         exists to prevent.
    OSError errno == EINVAL (22),
    winerror != 231                  -- a second, distinct contended-pipe
                                         outcome measured under 16-way
                                         concurrency (~8% of failed opens,
                                         docs/research/warm-engine-premise/
                                         warm-under-concurrency.md), never
                                         reproduced with a winerror of 231.
                                         Treated the same as ERROR_PIPE_BUSY
                                         -- server up, contended, go cold
                                         this call, never spawn -- rather
                                         than falling through to Backstop 2,
                                         which used to print a diagnostic to
                                         stderr on this exact hot path for
                                         every occurrence (problem 4).
    PermissionError (winerror 5)     -- someone else's pipe. Never spawn.
    ForeignPipeOwner                 -- another account made the pipe. Never
                                         spawn: the server would only lose the
                                         election.
    BrokenPipeError mid-request      -- one re-open, then cold.
    well-formed JSON-RPC response,
    including an error envelope      -- server up; USE the response.
    ENGINE_SKEW (-32002)             -- server up and stale: go cold.
    ENGINE_TOKEN_SKEW (-32011)       -- server up, client token derives from a
                                         different identity record: go cold,
                                         provably undispatched like ENGINE_SKEW.
    read-deadline expiry             -- go cold.
    Backstop 1: ONE spawn attempt per client process, ever.
    Backstop 2: THIS PREAMBLE never fails the op -- every row in this table
        resolves to a served response or a clean `None`, never a raised
        exception. That mechanical guarantee stands, unchanged.

        The caller (`invoke.__main__._dispatch_argv_body`) runs cold on a
        `None` after one bounded boot wait, LOUDLY -- a `None` is never a
        delivered mutation, so that cold run cannot execute an op twice.

Caller-identity seam: `_caller_session_id()` resolves THIS client process's
own session id (`coordinator_core.session.core.resolve_session_id()`) --
cold, in the true caller's own environment, before the request ever
crosses the pipe -- and the request carries it beside `_engine_token` under
one top-level `_caller` object, whose fields ARE `warm.caller_context.
CallerContext` serialised directly (ADDED 2026-08-30, docs/plans/
2026-08-30-every-op-runs-in-the-callers-environment.md § C1b; previously a
bare `_session_id` string). Exists to close the warm-engine
identity-attribution defect (state/bug-backlog/2026-08-18-a-warm-server-
stamps-every-op-it-serves-eeb801fc6bee.yaml): a long-lived warm server's
own `os.environ` reflects whoever SPAWNED it, not the caller of any given
request, so identity must cross the wire explicitly rather than being
re-resolved server-side. An unresolvable `session_id` is `None` inside the
`_caller` object, never a fabricated value -- the server-side
`session.core.session_identity_override` no-ops on a `None`/non-UUID value
exactly like `resolve_session_id()`'s own env chain does today, so an older
client (or a caller this process cannot identify) degrades to the server's
pre-existing behaviour, not a broken one.

Engine-token seam: `engine_token()` is a placeholder. C16 ("Version tokens
and skew eviction", dispatched after this chunk) owns computing the real
skew-signal value and is free to replace this function's body outright.
Its name and zero-argument signature are the pinned seam the rest of this
module (pipe-name resolution, the request envelope) binds to; nothing else
here assumes anything about how the token is derived.

Server-spawn seam: `SERVER_ENTRY_SCRIPT` names the script `spawn_detached`
execs on the FileNotFoundError trigger. C18 ("Spawn, breadcrumb, and the
runnable stop script") owns building that script and layering the
breadcrumb spawn-debounce in front of this call. Until C18 lands, spawning
a not-yet-existing script is harmless by construction:
`spawn_detached`'s own contract is "never raise", asserts only that
`Popen` itself did not fail, and never observes or waits on the spawned
child (`coordinator_core.ops.ceremony.detached_spawn` module docstring).
That is exactly this chunk's own contract too -- attempt a spawn, then go
cold immediately, without ever depending on whether the spawn's target
exists yet.

Wire format: NDJSON + JSON-RPC 2.0 (`coordinator_core.ipc` Decision D1) --
one compact JSON object, UTF-8, newline-terminated, per direction. The
client-side transport API is the spike's measured shape
(docs/research/spike-verdicts/2026-08-14-stdlib-named-pipe-server-on-windows.md):
`_winapi.CreateFile` plus a pipe-owner check (`_open_owned_pipe`).

Negative-spec:
    - Does NOT wait for a server to boot, in any form -- no poll loop, no
      retry-until-ready, no boot deadline. See module docstring above.
    - Does NOT implement the breadcrumb spawn-debounce -- C18's job.
    - Does NOT compute the real engine-generation token -- C16's job.
    - Does NOT touch anything after the preamble in
      `coordinator_core.invoke.__main__.main()` -- the existing cold
      dispatch path there is unchanged; this module only supplies an
      optional, earlier-available `response`.

Spec backlink: docs/plans/2026-08-16-one-engine-for-the-whole-box.md § C15

AC3/AC4 (docs/plans/2026-08-19-the-fired-path-reaches-the-engine.md § C3):
    - The in-process path above (`try_warm_dispatch`) keeps its existing
      module-level `election`/`is_warm_enabled` names UNCHANGED: both are
      the pinned monkeypatch surface `warm/tests/test_client_fallback.py`
      patches by attribute (`client.is_warm_enabled`, `client.election.
      pipe_name`) on every test in that module, and caching or deferring
      either import here would either silently defeat that per-test
      monkeypatch (a cached result surviving across tests) or require
      editing that test file, which sits outside this chunk's `writes:`
      scope. The P2 cost these two calls carry on the in-process path is
      therefore NOT eliminated here -- it is a follow-up that needs the
      test file in scope alongside `client.py`.
    - The fourth P2 cost -- `op_latency`'s two NDJSON disk appends inside
      `ipc.dispatch_message` -- is likewise not edited here: that file is
      outside this chunk's `writes:` scope (C4 owns it). Per staff-data-sci
      review M6, `COORDINATOR_OP_LATENCY_DISABLE=1` is a ready-made CONTROL
      for that cost's own measurement (`op_latency._write_entry` checks it
      first and cheaply, hard-disabling both row kinds) -- named here as
      the control an AC4 measurement should use, not a fix landed in this
      file, and not itself usable to measure the instrument it disables.
    - The `_cli_*`/`_cli_main` section at the bottom of this file is the
      separate, stdlib-only, `-S -E`-runnable CLI artifact AC3 asks for.
      It is a pure ADDITION -- nothing above it calls into it and it calls
      nothing above it -- so it carries none of the in-process path's P2
      costs (no `election`/`settings` import at all, cached or not) without
      touching that path's pinned shape. See that section's own docstring
      for why it duplicates rather than imports `election`/`settings`/
      `skew`.
    - (Superseded for `election`: it now binds lazily on first attribute access via
      the module `__getattr__`, so an unstamped-clone decline never imports it; the
      attribute stays patchable.) The `is_warm_enabled` import below is guarded on
      `__name__ != "__main__"` rather than moved inside a function: run as
      `import coordinator_core.warm.client` (every existing caller and
      test), `__name__` is the dotted module path, so this executes exactly
      as before -- unconditionally, at import time -- and every attribute
      `warm/tests/test_client_fallback.py` monkeypatches
      (`client.is_warm_enabled`, `client.election.pipe_name`) still exists
      to patch. Run DIRECTLY as a script (`python -S -E client.py ...`),
      `__name__` is `"__main__"`, so this import is SKIPPED -- which is the
      only way `-S -E` (no site, no `coordinator_core` on `sys.path`) can
      reach the `if __name__ == "__main__":` block at the bottom of this
      file at all: an unconditional `import coordinator_core....` here
      would raise `ModuleNotFoundError` under `-S -E` before that block
      ever ran.
"""

from __future__ import annotations

import errno
import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

__all__ = [
    "ERROR_PIPE_BUSY",
    "ENGINE_SKEW",
    "ENGINE_TOKEN_SKEW",
    "READ_DEADLINE_SECS",
    "SERVER_ENTRY_SCRIPT",
    "engine_token",
    "try_warm_dispatch",
]

ERROR_PIPE_BUSY = 231

#: POSIX errnos that mean "the server is up and cannot take this connection
#: right now" -- never "the server is absent". They share ERROR_PIPE_BUSY's
#: disposition exactly (go cold, never spawn); the split exists only because
#: the two platforms report one condition through different fields.
_CONTENDED_ERRNOS = frozenset({errno.EAGAIN, errno.ECONNABORTED, errno.ECONNRESET})

#: Distinct from `coordinator_core.ipc.STRUCTURAL_PIN_ERROR` (-32001) on
#: purpose -- that code is a cross-repo surface (cc_invoke pins it, DoE reads
#: rc=2 off it) and MUST NOT move. `ENGINE_SKEW` crosses only our own pipe, so
#: it took the collision instead. Pinned distinct by
#: `coordinator_core/warm/tests/test_client_fallback.py`.
ENGINE_SKEW = -32002

#: invariant: the server answers this before dispatch, so the op provably did not run.
ENGINE_TOKEN_SKEW = -32011

#: `ipc.ENTRYPOINT_NOT_WARM_LOADABLE_ERROR`, spelled here for the import budget.
#: invariant: the server answers it only for a call that did not run or that only reads, so the
#: caller may run it cold.
RUNS_COLD = -32007

#: `engine_root.current_engine_clone` is imported lazily, at call time,
#: inside `_engine_clone_root()` and `_cli_main` -- never at this module's
#: top level. `engine_root` imports `skew`, and `skew` re-exports
#: `ENGINE_SKEW` from THIS module via a lazy `__getattr__` (never a
#: module-scope import of `client`), because `client` itself imports
#: `election`, which imports `engine_root` -- a module-scope import in
#: either direction here closes `engine_root -> skew -> client -> election
#: -> engine_root` into a real cycle.
if __name__ != "__main__":
    from coordinator_core.warm import dispatch_ack
    from coordinator_core.warm.settings import is_warm_enabled


def __getattr__(name: str) -> Any:
    """Lazy `election`: it drags `engine_root` and the pipe-name machinery, none
    of which an unstamped-clone decline reaches. `client.election` stays
    resolvable (tests patch `client.election.pipe_name`); the first access
    binds the real module into this namespace."""
    if name == "election":
        from coordinator_core.warm import election as _election_mod

        globals()["election"] = _election_mod
        return _election_mod
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


READ_DEADLINE_SECS = 2.0

#: Read deadline for a MUTATING op whose request has already been DELIVERED to
#: the server. `READ_DEADLINE_SECS` above is a liveness probe sized for "is the
#: server wedged" -- 2s is far below how long a real mutation takes on this box
#: (a `git commit` with the Python pre-commit hook in the path, at the stated
#: load norm of 50-70 concurrent sessions, routinely exceeds it). Applying the
#: liveness probe's deadline to a delivered mutation is what made the client
#: abandon a request the server was still EXECUTING and re-run it cold --
#: see `_MUTATION_INDETERMINATE_MESSAGE` for the incident.
#:
#: A slow op is not a wedged server -- BUT this wait also runs inside the
#: CALLER's own subprocess kill ceiling (`cc_invoke.py::_op_timeout_ceiling`,
#: `max(FLOOR=10, engine_budget(op) + MARGIN=10)`), and a flat 120s here blew
#: past that ceiling for every mutating op: `ipc.py::_OP_TIMEOUT_OVERRIDES` is
#: now empty (`ceremony.scoped_git_commit`'s 150s row was revoked 2026-08-21 by
#: the ceremony budget, `ipc.CEREMONY_BUDGET_SECS`), so every `ceremony.*` op
#: resolves to that 2s ceiling and every other op to `ipc.DISPATCH_TIMEOUT_SECS`
#: = 30s, giving the caller a ceiling well under 120s in either case, so this
#: client was killed by its own parent long before a flat 120s wait could ever
#: return the `WARM_DISPATCH_INDETERMINATE` envelope -- the exact protection
#: this deadline exists to guarantee, silently absent everywhere it was not the
#: incident's own op (WARN, coordinator-code-reviewer sidecar dcf219af, SLICE
#: 1). `_mutation_deadline_for` below derives the real wait per-op from
#: `ipc.mutation_read_deadline_for`, and THE CEILING IS HELD FROM THE OTHER
#: SIDE: the same dump the caller sizes that ceiling from
#: (`invoke/__main__.py::_dump_op_timeouts`) publishes this transport deadline
#: as `__ceremony_mutation_read_deadline__`, and `cc_invoke::
#: _op_timeout_ceiling` takes the max of it and the op's budget.
#:
#: BOTH HALVES ARE LOAD-BEARING, and each alone reproduces the incident. This
#: client once derived from `ipc._timeout_for` instead, which inherits the 2s
#: `ceremony.*` clamp -- the same value as `READ_DEADLINE_SECS` -- so the
#: extension computed `max(0.0, 2.0 - 2.0)` and waited ZERO seconds on exactly
#: the ops that commit (fixed 2026-09-20). Dropping that clamp without also
#: publishing the transport row put the 30s wait back outside a 2+2=4s caller
#: ceiling, which is dcf219af's finding again by a different route. A change to
#: either side that is not matched on the other silently restores it.
#:
#: This constant is now only the fail-safe floor: 30.0 mirrors `ipc`'s own
#: `DISPATCH_TIMEOUT_SECS` default, which is what an un-derivable op's ceiling
#: resolves from too.
MUTATION_READ_DEADLINE_SECS = 30.0

#: Frozen at import time, never reassigned -- the yardstick
#: `_mutation_deadline_for` compares `MUTATION_READ_DEADLINE_SECS` against to
#: tell "nobody touched the constant" from "something (a test, an operator)
#: reassigned it". Without this, a monkeypatched `MUTATION_READ_DEADLINE_SECS`
#: would be invisible: it is not consulted at all when the per-op derivation
#: succeeds.
#:
#: An override so detected may only NARROW (PM ruling 2026-08-21, no dial
#: raises). Honoring it verbatim -- what this seam did until that ruling --
#: skipped `ipc._timeout_for` entirely, and with it the `ceremony.*`
#: `CEREMONY_BUDGET_SECS` clamp every ceremony op is held to, so any
#: import-time reassignment of this module constant was a clamp bypass
#: reachable without touching `ipc` at all. `min(override, derived)` keeps
#: the seam that makes a test's lowered deadline real while removing the
#: direction that widens one.
_MUTATION_READ_DEADLINE_DEFAULT = MUTATION_READ_DEADLINE_SECS

#: JSON-RPC error code for "your mutation was delivered and its outcome is
#: unknown". Distinct from INTERNAL_ERROR so a caller can tell "the op failed"
#: from "the op may well have SUCCEEDED and we cannot see the answer".
WARM_DISPATCH_INDETERMINATE = -32004
SERVER_ENTRY_SCRIPT = "coordinator_core/warm/server.py"

_spawned_this_process = False

#: Set True the first time `engine_token()` observes `UnstampedEngineRootError`
#: in THIS process -- i.e. this clone is a live working tree, not a published
#: engine root. Gates `_spawn_once`: see `_log_live_tree_cold_once`'s
#: docstring for why a spawn from here is doomed, never merely undesirable.
_live_tree_cold = False

#: DR-315 s2 (PM ruling 2026-08-16, restated in CLAUDE.md) settles that the
#: warm server runs the published build, never the live working tree,
#: box-wide -- corroborated by DR-326 ("the engine does not resolve via
#: agent-klabauter") and DR-331 ("an engine root is a stamped build"), both accepted.
#: LIVE-TREE-COLD IS CORRECT BEHAVIOUR: this message exists so the code that
#: implements the ruling says so by name, instead of leaving a reader to
#: independently conclude, as a staff reviewer once did, that the question
#: is still open.
_LIVE_TREE_COLD_MESSAGE = (
    "warm engine: this clone carries no engine build stamp, so it is not a "
    "warm-server host -- by ruling, not by defect (DR-315 s2; corroborated "
    "by DR-326 and DR-331). Every call from this tree goes cold; no server "
    "will be spawned for it."
)

#: The last reason THIS process went permanently cold, as
#: `_log_live_tree_cold_once` phrased it -- read back by
#: `invoke.__main__`'s warm-miss block via `last_cold_reason()`, which names it in
#: the loud cold-run notice and skips the boot wait (it recurs on every poll).
#:
#: Without it the operator got both halves of a contradiction and neither
#: half named a path: this module's "every call from this tree goes cold",
#: immediately followed by `__main__`'s "cold fallback is disabled ... retry
#: in a moment" (observed 2026-08-22, every settings-home `bin/` live op on
#: `machine-b`). The retry advice is correct for a transient warm miss and
#: wrong for this one -- the condition is permanent for the process
#: population, and retrying it forever is what the operator actually did.
_cold_reason: "str | None" = None

#: AC3's two shared reason-tag buckets for `client-cold.jsonl` rows, per
#: `_try_warm_dispatch_inner`'s own None-return sites -- never a distinct
#: reason per site. `COLD_BUCKET_SPAWN_TRIGGERING_MISS`: no connection was
#: ever made (warmth disabled, no pipe, busy, someone else's pipe -- an
#: ENGINE_SKEW response counts here too, since the server answered from a
#: DIFFERENT generation's pipe). `COLD_BUCKET_DRAIN_WINDOW_ZERO_BYTE_CLOSE`:
#: a connection was made and then the drain window closed on it (broken
#: pipe after re-open, malformed frame, read-deadline expiry, the final
#: catch-all `return None`).
COLD_BUCKET_SPAWN_TRIGGERING_MISS = "spawn-triggering-miss"
COLD_BUCKET_DRAIN_WINDOW_ZERO_BYTE_CLOSE = "drain-window-zero-byte-close"
COLD_BUCKET_MUTATION_DEADLINE_COLD_REPLAY = "mutation-deadline-cold-replay"
COLD_BUCKET_FOREIGN_ROOT = "foreign-engine-root"
COLD_BUCKET_SERVER_ASKED = "server-asked-cold"

#: MUTATING ops whose delivered-then-expired warm request may be re-run cold
#: once. Admission invariant: the op's writes are content-addressed and a
#: differing re-write is refused, and concurrent duplicate execution is
#: serialized (the abandoned warm run may still be executing). review.prep:
#: `ops/review_prep.py` computes only under an O_EXCL lock (the loser waits,
#: then reads the winner's sidecar or returns a busy refusal), its diff/sha
#: files refuse a differing re-write of a non-run-keyed id, and the sidecar and
#: blobs use `atomic_write_bytes`. Re-verify the op against this invariant before adding a name.
_COLD_REPLAY_SAFE = frozenset({"review.prep"})

#: invariant: admission needs the op's record replaced per run_id (`measured_rev.measured_rev`) and the
#: original run dead with its engine, so no concurrent duplicate; never widen `_COLD_REPLAY_SAFE` instead.
_RESTART_RESEND_SAFE = frozenset({"dispatch.measured_rev"})

#: Read-only CLI `(entrypoint basename, first positional argv)` pairs whose
#: delivered-then-expired warm request may be re-run cold once. Mirrors
#: `door_replay_safe_invocations` in `door/door_core.c`
#: (`door/tests/test_replay_safe_table_parity.py` pins the equality).
_REPLAY_SAFE_ENTRYPOINTS = frozenset(
    {("consolidate-assemble", "brief")}
    | {("machine-local", verb) for verb in ("get", "require", "has", "path", "dir", "dump", "keys")}
)

_FROM_ARGV_VALUE_FLAGS = frozenset({"--repo", "--params-file", "--from-task-output"})


def _frame_is_replay_safe(msg: dict) -> bool:
    """True when a delivered frame may be re-run cold once after the warm wait expired.

    Either a door-form frame running an op in `_COLD_REPLAY_SAFE`, or an
    `entrypoint` frame naming a `_REPLAY_SAFE_ENTRYPOINTS` pair. Anything
    unparsable answers False.
    """
    if _replay_op_name(msg) in _COLD_REPLAY_SAFE:
        return True
    params = msg.get("params")
    if msg.get("method") != "invoke.from_argv" or not isinstance(params, dict):
        return False
    entrypoint = params.get("entrypoint")
    argv = params.get("argv")
    if not isinstance(entrypoint, str) or not isinstance(argv, list) or not argv:
        return False
    return isinstance(argv[0], str) and (entrypoint, argv[0]) in _REPLAY_SAFE_ENTRYPOINTS


def _replay_op_name(msg: dict) -> Any:
    """The op a frame runs, for `_COLD_REPLAY_SAFE` membership.

    A door-form frame is `invoke.from_argv` with the op as the first positional
    of `params.argv`; a frame naming an `entrypoint` runs a CLI script, never an op.
    Anything unparsable answers the wrapper method, which is never replay-safe.
    """
    method = msg.get("method")
    if method != "invoke.from_argv":
        return method
    params = msg.get("params")
    if not isinstance(params, dict) or params.get("entrypoint"):
        return method
    argv = params.get("argv")
    if not isinstance(argv, list):
        return method
    skip = False
    for token in argv:
        if skip:
            skip = False
        elif not isinstance(token, str):
            return method
        elif token in _FROM_ARGV_VALUE_FLAGS:
            skip = True
        elif not token.startswith("-"):
            return token
    return method


#: Ops classed MUTATING as a whole whose no-write call shape is a read; a frame in that shape
#: classifies as the paired name, which `_op_may_mutate` answers False for. Each entry is a
#: (op, params keys that select a writing mode) pair; list mode is the call carrying none of them.
_READ_MODE_OPS = {"review.reverify": ("failing", "probe")}

#: Names `_classified_op_name` answers for a read-mode frame; never in `OP_CLASSIFICATION`.
_READ_MODE_NAMES = frozenset(op + ".list" for op in _READ_MODE_OPS)


def _classified_op_name(msg: dict) -> Any:
    """The name `_op_may_mutate` classifies for a frame: the op it runs, not its wrapper.

    A frame running an op in `_READ_MODE_OPS` with none of its writing-mode keys in its params
    answers `<op>.list`. An unreadable params object keeps the op name, so the whole-op
    classification (MUTATING) still applies.
    """
    name = _wrapper_op_name(msg)
    writing_keys = _READ_MODE_OPS.get(name) if isinstance(name, str) else None
    if writing_keys is None:
        return name
    op, params = _frame_op_and_params(msg)
    if op != name or not params or any(params.get(k) is not None for k in writing_keys):
        return name
    return name + ".list"


def _wrapper_op_name(msg: dict) -> Any:
    """The op name before read-mode refinement.

    A door-form frame answers `_replay_op_name(msg)`. An entrypoint frame answers
    `<entrypoint with - as _>.<argv[0]>`, the subcommand slot the entrypoint's `main` reads;
    an empty or non-str `argv[0]` answers the wrapper method. Any other frame answers its method.
    """
    method = msg.get("method")
    if method != "invoke.from_argv":
        return method
    params = msg.get("params")
    if not isinstance(params, dict):
        return method
    entrypoint = params.get("entrypoint")
    if not entrypoint:
        return _replay_op_name(msg)
    argv = params.get("argv")
    sub = argv[0] if isinstance(argv, list) and argv else None
    if not isinstance(entrypoint, str) or not isinstance(sub, str) or not sub:
        return method
    return entrypoint.replace("-", "_") + "." + sub


_STAGE_LEG_OPS = frozenset({"dispatch.ask_stage", "dispatch.ask_gate"})


def _frame_op_and_params(msg: dict) -> "tuple[Any, dict]":
    """The op a frame runs and its params object; `{}` when the params are not a readable JSON object."""
    op = _replay_op_name(msg)
    params = msg.get("params")
    if msg.get("method") != "invoke.from_argv":
        return op, params if isinstance(params, dict) else {}
    argv = params.get("argv") if isinstance(params, dict) else None
    if not isinstance(argv, list):
        return op, {}
    seen_op = skip = False
    for token in argv:
        if not isinstance(token, str):
            break
        if skip:
            skip = False
        elif token in _FROM_ARGV_VALUE_FLAGS:
            skip = True
        elif token.startswith("-"):
            continue
        elif not seen_op:
            seen_op = True
        else:
            try:
                parsed = json.loads(token)
            except ValueError:
                break
            return op, parsed if isinstance(parsed, dict) else {}
    return op, {}


#: A hook-shaped caller waits this long for a pending handover to clear, not the full
#: `breadcrumb.STAGE_ADMISSION_BOUND_S`: a hook answers within 1s, and the server's instant backstop
#: refuses a mint that proceeds past the bound.
HOOK_STAGE_ADMISSION_BOUND_S = 0.25


def _await_stage_admission(msg: dict, hook_path: bool = False) -> None:
    """Queue a stage-leg start (`run_id` on ask_stage/ask_gate) or an ask mint (`dispatch.emit`) behind a
    pending publish handover, bounded (`HOOK_STAGE_ADMISSION_BOUND_S` for `hook_path`); any other frame
    returns at once. Never raises. Past the bound the call proceeds and the server's instant backstop
    refuses it."""
    try:
        op, params = _frame_op_and_params(msg)
        if op in _STAGE_LEG_OPS:
            wanted = bool(params.get("run_id"))
        else:
            wanted = op == "dispatch.emit" and bool(params.get("ask") or params.get("sizing_path"))
        if wanted:
            from coordinator_core.warm import breadcrumb

            breadcrumb.await_stage_admission(
                _engine_clone_root(), bound_s=HOOK_STAGE_ADMISSION_BOUND_S if hook_path else None
            )
    except Exception:  # noqa: BLE001 -- the preamble never fails the op
        pass


#: The bucket classification of THIS call's own `return None` inside
#: `_try_warm_dispatch_inner`, read back by `_cold_bucket_for_row()`
#: immediately after that call returns. Reset to `None` at the top of every
#: `_try_warm_dispatch_inner` call -- unlike `_cold_reason`, this is a
#: per-call classification, never a permanent, first-wins one.
_last_cold_bucket: "str | None" = None

#: True when the last `_try_warm_dispatch_inner` call hit "no server" -- the one miss that
#: starts a server. The inner only records it; `try_warm_dispatch` acts on it, so a caller of
#: `try_warm_dispatch_no_spawn` reaches no spawn site.
_warm_attempt = threading.local()


#: Per-call like `_last_cold_bucket`: why the last call was refused over the
#: configured engine root. Recurs on every retry, so a caller never waits on it.
_foreign_root_reason: "str | None" = None


def last_foreign_root_reason() -> "str | None":
    """Why the last call went cold over its configured engine root, else None."""
    return _foreign_root_reason


def _cold_bucket_for_row() -> "str | None":
    """The reason tag AC3's `record_client_cold_fallback` attaches to the
    row about to be written for THIS `try_warm_dispatch` call.

    Uses -- never replaces -- `_cold_reason`'s existing never-overwrite/
    first-reason-wins mechanism: when a permanent preamble failure is
    already on record (`last_cold_reason()` is not None), that failure
    happened strictly before any pipe was ever opened, so it folds into
    `COLD_BUCKET_SPAWN_TRIGGERING_MISS` -- the same bucket an ordinary
    no-pipe/busy miss gets -- rather than a new, unclassified value.
    Otherwise reports the per-call site classification `_last_cold_bucket`
    already recorded.
    """
    if _cold_reason is not None:
        return COLD_BUCKET_SPAWN_TRIGGERING_MISS
    return _last_cold_bucket


def last_cold_reason() -> "str | None":
    """Why this process can never reach a warm server, or None if the last
    warm miss was an ordinary transient one (server booting, busy, evicted).

    A caller turning a warm miss into a fatal error uses this to choose
    between "retry in a moment" and a remediation that names the actual
    broken thing. Never raises and never computes: it reports what
    `_log_live_tree_cold_once` already observed."""
    return _cold_reason


def _live_tree_cold_message(exc: Exception) -> str:
    """The stderr line for a clone that can never host a warm server.

    TWO CONDITIONS, and conflating them is the defect being fixed. An
    unstamped tree that IS on disk is the ruling, and naming DR-315 there is
    the point (see `_LIVE_TREE_COLD_MESSAGE`). A resolved engine root that is
    NOT on disk is a broken root-resolution channel; DR-315 does not cover
    it, and citing the ruling for it sent an operator to a decision record
    instead of to the pointer file holding a path from another machine. That
    arm therefore names the path that failed to resolve and routes to the
    reader that shows which channel produced it.

    Only an explicit `root_exists=False` takes that arm. `root_exists` is
    `None` (unknown) on a bare-message construction and on any future call
    site that passes `root=` without `root_exists=`; unknown is not
    evidence of absence, so it falls through to the ruling-shaped message
    below, same as an explicit `True`.
    """
    root = getattr(exc, "root", None)
    if root is not None and getattr(exc, "root_exists", None) is False:
        return (
            f"warm engine: resolved engine root does not exist: {root}. No warm "
            "server can be hosted from it and none will be spawned. "
            "Remediation: python3 -m coordinator_core.root_channel_reconcile"
        )
    if root is not None:
        return f"{_LIVE_TREE_COLD_MESSAGE} Resolved engine root: {root}."
    return _LIVE_TREE_COLD_MESSAGE


def _engine_clone_root() -> Path:
    """This coordinator_core clone's own resolved root -- collapsed onto
    the single shared definition, `engine_root.current_engine_clone()`
    (plan 2026-08-19-an-engine-root-is-a-stamped-build § C3). Used as the
    `repo_root` `spawn_detached` logs housekeeping failures under.

    Import is deferred to call time, not module scope: `engine_root`
    imports `skew`, and `skew` imports `ENGINE_SKEW` back from this module
    at ITS module scope, so a module-level import here would close
    `client -> engine_root -> skew -> client` into a real cycle."""
    from coordinator_core.warm.engine_root import current_engine_clone

    return current_engine_clone()


def engine_token() -> str:
    """The engine-generation token `election.pipe_name` stamps into the pipe
    name, so a successor bound to a new generation binds immediately while
    the predecessor is still draining.

    Delegates to `skew.compute_client_token()`: sha1 over `(mtime_ns, size)`
    of `.git/HEAD` and of the ref it names. Two stats, no subprocess -- the
    client never pays `resolve_engine_sha()` (a `git rev-parse` at ~5-15ms),
    because paying a subprocess per call to avoid a subprocess per call is
    self-defeating. Server-side dirty detection is a separate axis and is
    NOT computed here.

    Import direction is client -> skew inside this function body only
    (deferred past module-load time); `skew` imports `ENGINE_SKEW` back from
    this module at its own module scope, which stays acyclic precisely
    because this edge is deferred, not because the two modules avoid
    importing each other.

    Falls back to the previous stable placeholder if the token cannot be
    computed. A token that raises would fail the preamble, and nothing in
    the preamble may fail in a way that fails the op (C15's contract); a
    constant token merely means skew eviction cannot fire, which degrades
    to today's behaviour rather than breaking the call.

    `UnstampedEngineRootError` is handled separately from every other
    failure here: it does not mean "token not yet known", it means this
    clone is a live working tree, which cannot host a warm server by
    ruling (see `_LIVE_TREE_COLD_MESSAGE`). Logged once per process and
    remembered on `_live_tree_cold`, which `_spawn_once` consults so this
    tree never wastes a spawn attempt on a server it can never boot.

    Spec backlink: plan 2026-08-16-one-engine-for-the-whole-box, C15 seam
    filled by C16. Live-tree-cold naming: plan
    2026-08-20-a-refusal-cannot-exit-zero.md § C3.
    """
    try:
        from coordinator_core.warm.skew import UnstampedEngineRootError, compute_client_token
    except Exception:
        return "unversioned"
    try:
        return compute_client_token()
    except UnstampedEngineRootError as exc:
        _log_live_tree_cold_once(exc)
        return "unversioned"
    except Exception:
        return "unversioned"


def _log_live_tree_cold_once(exc: "Exception | None" = None) -> None:
    """Emit the cold-forever reason on this process's stderr exactly once,
    and remember it on `_live_tree_cold` (for `_spawn_once`) and on
    `_cold_reason` (for whoever turns the miss into a fatal error).

    ONCE, deliberately: this is the permanent condition of a whole process
    population (every dispatch from an unstamped clone), not a per-call
    fact -- a per-call diagnostic here would be pure noise on the hot path
    this module sits on.

    `_cold_reason` is set on EVERY call, not only the first: it is read by a
    later caller that may run after the one-shot print already happened, and
    a reason that existed only for the first dispatch in a process would be
    missing from exactly the message that needs it."""
    global _live_tree_cold, _cold_reason
    message = _live_tree_cold_message(exc) if exc is not None else _LIVE_TREE_COLD_MESSAGE
    _cold_reason = message
    if not _live_tree_cold:
        print(f"[warm-client] {message}", file=sys.stderr)
    _live_tree_cold = True


def _caller_session_id() -> str:
    """This client process's own resolved session id, cold, in its own
    (true-caller) environment -- see module docstring's "Caller-identity
    seam". Never raises: `resolve_session_id()` itself never raises (its
    own docstring), and an import failure here is treated identically to
    "unresolvable" so this preamble never fails the op over an identity
    lookup (Backstop 2)."""
    try:
        from coordinator_core.session.core import resolve_session_id

        return resolve_session_id()
    except Exception:
        return ""


#: The one definition of "test-only environment variable": consumed by the spawn choke point
#: (`detached_spawn`), the client decline, and the server and supervisor boot scrubs.
TEST_ENV_PREFIXES = ("PYTEST_", "_COORDINATOR_TEST_", "COORDINATOR_PYTEST_")


def is_test_env_key(name: str) -> bool:
    """True when `name` is a test-only environment variable."""
    return name.startswith(TEST_ENV_PREFIXES)


def scrub_test_env(environ: Any = None) -> None:
    """Delete every test-only variable from `environ` (default `os.environ`) in place."""
    env = os.environ if environ is None else environ
    for key in [k for k in env if is_test_env_key(k)]:
        del env[key]


def scrub_spawner_identity(environ: Any = None) -> None:
    """Delete the spawning session's identity from `environ` (default `os.environ`) in place.
    invariant: a warm process belongs to no session; a dispatch that borrows no identity reads
    its boot environment, and would answer every caller as the session that spawned it."""
    from coordinator_core.warm.env_forwarding import FORWARDING_SET, OVERRIDE

    env = os.environ if environ is None else environ
    for name in [e.name for e in FORWARDING_SET if e.mode == OVERRIDE] + ["CLAUDE_PID"]:
        env.pop(name, None)


def process_is_test_marked() -> bool:
    """True when this process runs inside pytest or descends from a test-marked one."""
    return "PYTEST_CURRENT_TEST" in os.environ or any(
        k.startswith("_COORDINATOR_TEST_") for k in os.environ
    )


#: Trailing path segments of the warm-pair entry scripts (server, supervisor, front door).
_PAIR_ENTRY_TAILS = (
    "coordinator_core/warm/server.py",
    "coordinator_core/warm/supervisor.py",
    "coordinator_core/warm/front_door.py",
)

_PUBLISH_MIRRORS_PREFIX = "publish.mirrors."
_PUBLISH_MIRROR_PATH_SUFFIX = ".path"


class PublishCloneRefusal(RuntimeError):
    """A warm-pair spawn was refused because its root is a publish-only clone."""

    def __init__(self, root: str, mirror_key: str) -> None:
        self.root = root
        self.mirror_key = mirror_key
        super().__init__(
            f"warm spawn refused: {root} is the publish clone for repos.{mirror_key}"
            f" (a publish.mirrors.{mirror_key} path), never an engine host."
            f" Engine clone: repos.{mirror_key}."
        )


def _same_dir(a: str, b: str) -> bool:
    def norm(p: str) -> str:
        try:
            return os.path.normcase(os.path.realpath(p))
        except (OSError, ValueError):
            return os.path.normcase(os.path.normpath(p))

    return norm(a) == norm(b)


def publish_clone_mirror_key(repo_root: str) -> Optional[str]:
    """The mirror key whose publish-only clone `repo_root` is, else None.

    A root is a publish-only clone when the registry names it as a `publish.mirrors.<key>` path
    and registers a different clone for `repos.<key>`. A mirror with no separate `repos.<key>`
    is the box's only clone and is never refused. Registry read failure answers None.

    Trap: the percolate round starts the successor pair in whatever dest root is stamped, so a
    stamped publish clone hosted a server (pid 34276, 2026-11-24 17:35).
    """
    try:
        from coordinator_core import machine_resolver

        flat = machine_resolver.merged_flat_registry()
    except Exception:  # noqa: BLE001 -- a registry fault must not block a legitimate spawn
        return None
    for key, value in flat.items():
        if not (key.startswith(_PUBLISH_MIRRORS_PREFIX) and key.endswith(_PUBLISH_MIRROR_PATH_SUFFIX)):
            continue
        if not isinstance(value, str) or not value or not _same_dir(value, repo_root):
            continue
        name = key[len(_PUBLISH_MIRRORS_PREFIX) : -len(_PUBLISH_MIRROR_PATH_SUFFIX)]
        engine_clone = flat.get(f"repos.{name}")
        if isinstance(engine_clone, str) and engine_clone and not _same_dir(engine_clone, repo_root):
            return name
    return None


def publish_clone_refusal(repo_root: str, script_path: str) -> Optional[PublishCloneRefusal]:
    """The typed refusal for a warm-pair entry script spawned from a publish-only clone, else
    None. Any other script, or any other root, is never refused. Never raises."""
    try:
        tail = os.path.normpath(str(script_path)).replace("\\", "/")
        if not any(tail.endswith(t) for t in _PAIR_ENTRY_TAILS):
            return None
        key = publish_clone_mirror_key(str(repo_root))
        return PublishCloneRefusal(str(repo_root), key) if key else None
    except Exception:  # noqa: BLE001
        return None


def spawn_detached(
    repo_root: str,
    script_path: str,
    args: Optional[Any] = None,
    env_extra: Optional[dict] = None,
    stderr_path: "Optional[str]" = None,
) -> bool:
    """Lazy delegate to `ops.ceremony.detached_spawn.spawn_detached`.

    A test-marked process spawns nothing here unless it runs a test-isolated runtime base:
    every spawn delegate (client, front door, supervisor) is closed by `detached_spawn`'s
    own check of `process_is_test_marked`.

    THE IMPORT IS INSIDE THE FUNCTION ON PURPOSE — it is the single most
    expensive thing this module could do, and it was being done on every
    invocation of the engine. `detached_spawn` lives under
    `coordinator_core.ops`, so importing it executes `ops/__init__.py` and
    registers the ENTIRE op surface: measured on this box, importing this
    module pulled 527 `coordinator_core` modules (316 of them
    `coordinator_core.ops.*`) and cost ~330 ms over a 40 ms interpreter
    floor, against 4 modules and ~53 ms for `invoke.__main__` by itself.
    `detached_spawn`'s own imports are all stdlib; the whole cost is the
    registration chain reached through the package `__init__`.

    `invoke/__main__.py` imports this module unconditionally, ahead of its
    warm/cold branch, so that cost was paid by every call — warm hit and
    cold fallback alike, and even with `COORDINATOR_WARM=0`. The warm
    preamble was therefore paying, up front, the exact engine-import cost
    warmth exists to avoid, which is why a confirmed warm hit measured no
    faster than cold (221 ms vs 224 ms for CLI `ping`, 2026-08-19). It also
    silently undid `__main__`'s own "No eager `import coordinator_core.ops`"
    property, through a package-`__init__` side door rather than a direct
    import. Found by agent-klabauter-44.

    The only caller is `_spawn_once`, on the `FileNotFoundError` "no pipe,
    nobody home" branch — never on a warm hit, a disabled read, or any
    other cold-fallback outcome. So the registry now loads only when this
    process is actually about to start a server.

    NEGATIVE-SPEC: this wrapper is a MODULE-LEVEL NAME by design, not an
    inlined function-local import at the call site. `warm/tests/
    test_client_fallback.py` substitutes the spawn seam with
    `monkeypatch.setattr(client, "spawn_detached", ...)` at five sites; a
    function-local import at `_spawn_once` would bypass every one of them
    and quietly spawn real detached processes during the suite.
    """
    refusal = publish_clone_refusal(repo_root, script_path)
    if refusal is not None:
        sys.stderr.write(f"{refusal}\n")
        return False

    from coordinator_core.ops.ceremony.detached_spawn import (
        spawn_detached as _spawn_detached_impl,
    )

    from coordinator_core.warm import breadcrumb

    holder_env = breadcrumb.publish_holder_env(Path(repo_root))
    if holder_env:
        env_extra = {**(env_extra or {}), **holder_env}
    if stderr_path is not None:
        return _spawn_detached_impl(repo_root, script_path, args, env_extra, stderr_path=stderr_path)
    return _spawn_detached_impl(repo_root, script_path, args, env_extra)


#: invariant: a death row older than this process's own spawn belongs to a previous child.
_spawn_epoch: "float | None" = None

_BOOT_DEATH_REASON_MAX = 200


def _boot_death_reason(path: Path, stderr_path: Path, wait: float = 0.0) -> "str | None":
    """The cold reason for the newest un-served death row at `path`, else None. Never raises."""
    try:
        from coordinator_core.warm import boot_death

        row = boot_death.latest(path)
        if row is None:
            return None
        if _spawn_epoch is not None and float(row.get("ts") or 0.0) < _spawn_epoch:
            return None
        text = " ".join(str(row.get("reason") or "").split())
        if len(text) > _BOOT_DEATH_REASON_MAX:
            text = text[: _BOOT_DEATH_REASON_MAX - 3] + "..."
        reason = (
            f"warm server died at boot ({row.get('stage')}: {text}, exit {row.get('exit_code')}); "
            f"record {path}; stderr {stderr_path}"
        )
        if wait > 0:
            reason += f"; next respawn in {wait:.0f}s"
        return reason
    except Exception:  # noqa: BLE001 -- a hint; never fails the op
        return None


def _note_boot_death(path: Path, stderr_path: Path, wait: float = 0.0) -> None:
    """Set the permanent cold reason from the boot-death record unless one is already set."""
    global _cold_reason
    if _cold_reason is not None:
        return
    reason = _boot_death_reason(path, stderr_path, wait)
    if reason is not None:
        _cold_reason = reason


def _server_autostart_disabled() -> bool:
    """True when `COORDINATOR_WARM_SERVER_AUTOSTART` is exactly "0".

    The codex native-worker child env pins this so the child reaches a live
    engine but never spawns a warm server from a pipe-open miss.
    """
    return os.environ.get("COORDINATOR_WARM_SERVER_AUTOSTART") == "0"


def _note_foreign_pipe(foreign: "ForeignPipeOwner") -> None:
    """Another account holds the warm pipe's name. A server started now would only lose the
    election, so none is; the squat is named instead."""
    root = _engine_clone_root()
    from coordinator_core.warm import election

    try:
        expected, record = election.engine_owner(root)
    except Exception:  # noqa: BLE001 -- the owner is detail; the squat is the news
        expected, record = "unknown", None
    where = f"recorded in {record}" if record is not None else "no owner record"
    _note_owner_refusal(
        "foreign_pipe_owner",
        f"its pipe name is held by {foreign.owner}, not the engine owner {expected} ({where})",
        root,
    )


def _note_owner_refusal(reason: str, detail: str, root: Path) -> None:
    """Name the refusal in the COLD line a person sees (`last_cold_reason`; first reason wins) and
    in the engine's degrade log, which is rate-limited."""
    global _cold_reason
    if _cold_reason is None:
        _cold_reason = f"warm engine not started: {detail}"
    from coordinator_core.warm import telemetry

    telemetry.record_owner_refusal(reason, detail, root)


def _spawn_once() -> None:
    """Best-effort spawn on the FileNotFoundError trigger, gated to at most
    one attempt per client process (Backstop 1). See module docstring's
    "Server-spawn seam". Idempotent: safe to call from more than one call
    site in this module without re-checking the guard at each site.

    Also gated on `_live_tree_cold`: a clone `engine_token()` has already
    identified as an unstamped live working tree cannot host a warm server
    (DR-315 s2, corroborated by DR-326/DR-331) -- spawning one is not merely
    wasted work, it is a doomed process every SessionStart would otherwise
    repeat. `engine_token()` is always called before this function on every
    reachable call path (`_try_warm_dispatch_inner` computes it before the
    pipe-open loop that calls `_spawn_once`), so `_live_tree_cold` is
    current by the time this check runs.

    W13: also consults `breadcrumb.should_spawn` before spawning -- the
    debounce check `warm_start.py` already wires into the SessionStart
    spawn trigger, but this is the OTHER path that can spawn (every CLI
    invocation whose pipe-open hits `FileNotFoundError`, one fresh process
    per concurrent caller). Backstop 1 above is per-PROCESS only, so on its
    own it does nothing to stop N concurrent clients from each winning
    their own one-per-process spawn race after an eviction; `should_spawn`
    is the cross-process debounce (a young, alive breadcrumb) that closes
    that race here too. Imported lazily, matching this module's own
    import-budget discipline (`spawn_detached`'s docstring) -- paid only on
    the `FileNotFoundError` branch that was already about to import
    `spawn_detached`'s own heavy `ops` chain, never on a warm hit or any
    other cold-fallback outcome."""
    global _spawned_this_process, _spawn_epoch
    if _server_autostart_disabled():
        return
    if _live_tree_cold:
        return
    root = _engine_clone_root()
    from coordinator_core.warm import boot_death
    from coordinator_core.warm.breadcrumb import should_spawn, svc_dir
    from coordinator_core.warm.idle import ladder_gone_tombstoned

    svc = svc_dir(root)
    death_path = boot_death.boot_death_path(svc)
    stderr_path = boot_death.boot_stderr_path(svc)
    if _spawned_this_process:
        _note_boot_death(death_path, stderr_path)
        return
    import time

    wait = boot_death.respawn_wait_secs(death_path, time.time())
    if wait > 0:
        _note_boot_death(death_path, stderr_path, wait)
        return
    if sys.platform == "win32":
        from coordinator_core.warm import election

        # Only a proven non-owner spawns nothing; an unreadable SID spawns, and the election checks.
        try:
            election.require_engine_owner(root)
        except election.NotEngineOwner as refused:
            _note_owner_refusal(refused.reason, str(refused), root)
            return
        except Exception:  # noqa: BLE001 -- spawn as before
            pass
    if ladder_gone_tombstoned(root) or not should_spawn(root):
        _note_boot_death(death_path, stderr_path)
        return
    _spawned_this_process = True
    # Stamp the spawn instant so the CHILD can measure its own boot. Boot has
    # been argued from three separate files this week and every one of them is
    # censored by when callers happened to call -- a client can only observe
    # that a server was absent at the moments it asked, never how long the
    # absence ran. The one process that can measure the interval with no caller
    # in it is the server itself, and it needs this t0 to do it (see
    # `telemetry.record_server_boot`).
    #
    # Passed as CHILD-ONLY env, never written to this process's own
    # `os.environ`. A global env write outlives this call and is inherited by
    # every later subprocess, so a differently-routed spawn would boot carrying
    # a stale t0 and record a FABRICATED boot duration -- the exact invented-t0
    # failure `_record_own_boot` refuses on the server side. Caught here by the
    # suite's env-leak fixture, which names the fix: scope the write.
    from coordinator_core.warm.telemetry import SPAWN_EPOCH_ENV

    _spawn_epoch = time.time()
    spawn_detached(
        str(root),
        SERVER_ENTRY_SCRIPT,
        env_extra={
            SPAWN_EPOCH_ENV: repr(_spawn_epoch),
            boot_death.BOOT_DEATH_PATH_ENV: str(death_path),
            boot_death.BOOT_STDERR_PATH_ENV: str(stderr_path),
        },
        stderr_path=str(stderr_path),
    )


def _boot_wait_disabled() -> bool:
    """True iff `COORDINATOR_WARM_BOOT_WAIT_SECS` parses to <= 0: the declaration
    a hook path makes (see `invoke/warm_miss.py`) that blocking is unacceptable."""
    raw = os.environ.get("COORDINATOR_WARM_BOOT_WAIT_SECS")
    if raw is None or raw.strip() == "":
        return False
    try:
        return float(raw) <= 0
    except ValueError:
        return False


def _drain_publish_hold(hook_path: bool = False) -> "Optional[bool]":
    """Queue this caller behind a publish copy instead of failing it.

    None: no publish marker held (caller proceeds to its normal spawn path).
    True: marker was held and released during the swap window (caller retries
    the pipe once). False: the holder is wedged (stale heartbeat) or the swap
    backstop elapsed; the runnable remedy goes to stderr, the caller spawns
    nothing and goes cold. Never raises.

    `hook_path`: a hook-shaped caller waits at most `DRAIN_WAIT_SECS` for the
    release, then gets False at once (its degraded answer) -- never the swap
    backstop, never a spawn.
    """
    try:
        from coordinator_core.warm import breadcrumb

        root = _engine_clone_root()
        if not breadcrumb.publish_marker_held(breadcrumb.svc_dir(root)):
            return None
        if hook_path or _boot_wait_disabled():
            return breadcrumb.wait_for_publish_release(root)
        released = breadcrumb.wait_for_publish_swap(root)
        if not released:
            try:
                sys.stderr.write(f"coordinator: {breadcrumb.publish_wedge_remedy(root)}\n")
            except Exception:  # noqa: BLE001 -- the remedy line is best-effort
                pass
        return released
    except Exception:  # noqa: BLE001 -- the preamble never fails the op
        return None


#: How long a POSIX `connect()` may take before the server counts as
#: CONTENDED rather than absent. Not a latency budget and not fitted to an
#: observation: a listening `AF_UNIX` socket accepts in microseconds on the
#: local machine, so the only thing this bounds is a FULL BACKLOG, which is
#: the anti-storm table's "server up, contended -> go cold, never spawn"
#: row. The Windows arm answers that question instantly (`ERROR_PIPE_BUSY`
#: comes straight back from `open`); POSIX has no such immediate signal, so
#: a blocking `connect` against a full backlog would wait instead of going
#: cold -- and a wait is the one answer this seam must never give, since the
#: whole point of the cold fallback is that it is bounded.
CONNECT_DEADLINE_SECS = 0.25


CONFIGURED_ROOT_ENV = "COORDINATOR_CLONE_ROOT"


def _settings_home() -> Path:
    base = Path(os.environ.get("CLAUDE_HOME", "").strip() or str(Path.home()))
    new = base / ".agent-coordinator-settings"
    legacy = base / ".coordinator-claude-settings"
    home = os.environ.get("COORDINATOR_SETTINGS_HOME", "").strip()
    if home:
        stale = os.path.normcase(os.path.normpath(home)) == os.path.normcase(os.path.normpath(str(legacy)))
        return new if stale and new.exists() else Path(home)
    return new if new.exists() or not legacy.exists() else legacy


def _settings_configured_root() -> str:
    """The root named by settings-home `machine-local/.agent-klabauter-root`,
    the channel the door's rung 3 reads; empty when absent or unreadable."""
    try:
        return (_settings_home() / "machine-local" / ".agent-klabauter-root").read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _door_sidecar_root() -> str:
    """The root the installed door's `door.engine-root.txt` names (settings-home
    `bin/`); empty when absent or unreadable. A root inside a scratch tree draws a
    once-per-process stderr advisory; the root is still returned, never refused."""
    try:
        root = (_settings_home() / "bin" / "door.engine-root.txt").read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    if root:
        _warn_scratch_sidecar_once(root)
    return root


_scratch_sidecar_warned = False
_scratch_sidecar_checked: set = set()


def _warn_scratch_sidecar_once(root: str) -> None:
    """Advisory only: never raises and never changes the root the caller uses."""
    global _scratch_sidecar_warned
    if _scratch_sidecar_warned or root in _scratch_sidecar_checked:
        return
    try:
        from coordinator_core.install.engine_root_for_install import is_scratch_engine_root

        _scratch_sidecar_checked.add(root)
        if not is_scratch_engine_root(root):
            return
        _scratch_sidecar_warned = True
        print(
            f"[warm-client] door.engine-root.txt names a scratch tree ({root}): every session's "
            "engine is pinned to it. Re-run the door installer from the published engine.",
            file=sys.stderr,
        )
    except Exception:
        return


def _configured_root() -> str:
    return _configured_root_and_source()[0]


_stale_root_warned: set = set()


def _warn_stale_root_once(root: str, source: str) -> None:
    key = (root, source)
    if key in _stale_root_warned:
        return
    _stale_root_warned.add(key)
    print(
        f"[warm-client] {source} names an engine root that does not exist: {root}; "
        "stale pointer, skipped.",
        file=sys.stderr,
    )


def _resolve_configured_root() -> "tuple[str, str, list]":
    """(root, source, stale): the first channel naming an engine root that exists
    (`COORDINATOR_CLONE_ROOT`, settings `.agent-klabauter-root`, door sidecar);
    `stale` lists the (root, source) pairs of nonexistent roots skipped before it.
    No root exists: the first named stale root, with every stale pair in `stale`.
    Nothing named: ("", sidecar path, [])."""
    sidecar = str(_settings_home() / "bin" / "door.engine-root.txt")
    channels = (
        (CONFIGURED_ROOT_ENV, lambda: os.environ.get(CONFIGURED_ROOT_ENV, "").strip()),
        (str(_settings_home() / "machine-local" / ".agent-klabauter-root"), _settings_configured_root),
        (sidecar, _door_sidecar_root),
    )
    stale: list = []
    for source, read in channels:
        root = read()
        if not root:
            continue
        if os.path.isdir(root):
            for stale_root, stale_source in stale:
                _warn_stale_root_once(stale_root, stale_source)
            return root, source, stale
        stale.append((root, source))
    for stale_root, stale_source in stale:
        _warn_stale_root_once(stale_root, stale_source)
    if stale:
        return stale[0][0], stale[0][1], stale
    return "", sidecar, []


def _configured_root_and_source() -> "tuple[str, str]":
    """The configured engine root and the channel that named it."""
    root, source, _ = _resolve_configured_root()
    return root, source


def _describe_foreign_root() -> str:
    root, source, stale = _resolve_configured_root()
    if os.path.isdir(root):
        return f"{source} names another engine root: {root}"
    return "; ".join(
        f"{src} names an engine root that does not exist: {r}" for r, src in stale
    ) or f"{source} names an engine root that does not exist: {root}"


def _configured_root_is_foreign() -> bool:
    """True when the session names an engine root other than the clone this
    client was imported from: `COORDINATOR_CLONE_ROOT`, else the settings-home
    `.agent-klabauter-root`, else the door sidecar's root, each skipped when its
    root does not exist. This clone's endpoint reaches only this clone's
    server, so serving the session would run another root's code; the caller
    goes cold, never spawns. No named root is not foreign; only nonexistent
    roots are foreign."""
    configured = _configured_root()
    if not configured:
        return False
    try:
        return Path(configured).resolve() != _engine_clone_root()
    except (OSError, RuntimeError):
        return True


def _endpoint_name(token: str) -> str:
    """This engine generation's endpoint: a named pipe on Windows, a unix
    socket path everywhere else.

    The socket arm asks `election.socket_path` rather than spelling the
    shape, for the same reason `server._elect_unix_socket_endpoint` does:
    it is the single production derivation, and the C door reproduces it
    independently. A second Python copy would let the two drift while both
    halves stayed green."""
    election = globals().get("election") or __getattr__("election")
    if sys.platform == "win32":
        return election.pipe_name(token)
    keyed = _sidecar_keyed_clone()
    if keyed is None:
        return str(election.socket_path(token))
    return str(election.socket_path(token, engine_clone=keyed))


def _sidecar_keyed_clone() -> "Optional[Path]":
    """The door sidecar's root when it is the channel the selection chose, so the
    endpoint is keyed on it; None keeps the import clone's key."""
    root, source, _ = _resolve_configured_root()
    if root and os.path.isdir(root) and source == str(_settings_home() / "bin" / "door.engine-root.txt"):
        return Path(root)
    return None


_PIPE_NAME_PREFIX = "\\\\.\\pipe\\coordinator-core."
#: FILE_GENERIC_READ | FILE_WRITE_DATA | FILE_WRITE_ATTRIBUTES. Never GENERIC_WRITE: it carries
#: FILE_CREATE_PIPE_INSTANCE, which the pipe's DACL withholds from restricted callers.
_PIPE_OPEN_ACCESS = 0x0012018B
#: SECURITY_SQOS_PRESENT | SECURITY_IDENTIFICATION: a server cannot act as this caller.
_PIPE_OPEN_FLAGS = 0x00110000
_ADMINISTRATORS_SID = "S-1-5-32-544"


def _pipe_owner_trusted(owner: "str | None", expected: "str | None", own_sid: "Callable[[], str]") -> bool:
    """True when `owner` (the pipe object's) is the engine owner the name carries, Administrators
    (an elevated engine's default owner) or the caller. Mirrors door.c's `pipe_owner_trusted_w`
    and both session bridges."""
    if not owner:
        return False
    return owner in (expected, _ADMINISTRATORS_SID) or owner == own_sid()


def _pipe_owner_sid(handle: int) -> "str | None":
    """SID string of the pipe object's owner, or None when it cannot be read."""
    import ctypes
    from ctypes import wintypes

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32.GetKernelObjectSecurity.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    advapi32.GetSecurityDescriptorOwner.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.BOOL)]
    advapi32.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    buf = ctypes.create_string_buffer(512)
    size, defaulted = wintypes.DWORD(0), wintypes.BOOL()
    owner, text = ctypes.c_void_p(), wintypes.LPWSTR()
    if not advapi32.GetKernelObjectSecurity(handle, 1, buf, 512, ctypes.byref(size)):
        return None
    if not advapi32.GetSecurityDescriptorOwner(buf, ctypes.byref(owner), ctypes.byref(defaulted)) or not owner:
        return None
    if not advapi32.ConvertSidToStringSidW(owner, ctypes.byref(text)):
        return None
    try:
        return text.value
    finally:
        kernel32.LocalFree(text)


class ForeignPipeOwner(FileNotFoundError):
    """The warm pipe's name is held by the account `owner`: no engine for this caller."""

    def __init__(self, owner: "str | None", endpoint: str) -> None:
        super().__init__(errno.ENOENT, f"pipe is owned by {owner}, not the engine owner", endpoint)
        self.owner = owner


def _open_owned_pipe(endpoint: str) -> Any:
    """Open the warm pipe, or raise `ForeignPipeOwner` when another account made it: to this
    caller that is no engine. Nothing is sent before the check. Stdlib only (`_cli_main` uses it)."""
    import _winapi
    import msvcrt

    handle = _winapi.CreateFile(
        endpoint, _PIPE_OPEN_ACCESS, 0, _winapi.NULL, _winapi.OPEN_EXISTING, _PIPE_OPEN_FLAGS, _winapi.NULL)
    try:
        expected = endpoint[len(_PIPE_NAME_PREFIX):].split(".")[0] if endpoint.startswith(_PIPE_NAME_PREFIX) else None
        owner = _pipe_owner_sid(handle)
        if not _pipe_owner_trusted(owner, expected, _cli_user_sid):
            raise ForeignPipeOwner(owner, endpoint)
        fd = msvcrt.open_osfhandle(handle, os.O_RDWR | os.O_BINARY)
    except BaseException:
        _winapi.CloseHandle(handle)
        raise
    return os.fdopen(fd, "r+b")


def _open_pipe(endpoint: str):
    """Open the client end of the warm endpoint. Isolated as its own
    function so tests can monkeypatch the transport without a real named
    pipe or socket -- a seam four other modules name by this exact
    attribute, which is why it keeps the `_open_pipe` name now that it
    opens either transport.

    Windows: `_open_owned_pipe`, which checks who owns the pipe.

    POSIX: an `AF_UNIX` connect handed to `makefile("rwb")`, which is the
    SAME blocking `readline` / `write` / `flush` / `close` surface, so
    nothing downstream of this call is platform-aware. `sock.close()`
    immediately after `makefile` is the documented CPython idiom, not a
    bug, and is the accept side's own (`server._wrap_socket`): the file
    object holds its own reference to the fd, so the connection lives until
    the caller's single `fh.close()` in its `finally`. Without it every
    dispatch would leak a socket object.

    `settimeout(None)` before `makefile` is load-bearing: a socket left
    with a timeout gives a file object whose internal buffer is documented
    as inconsistent if one fires, and read deadlines are `_PendingRead`'s
    job on its own thread, never the socket's.

    `socket` is imported here rather than at module scope for this module's
    standing reason -- the Windows path must not pay an import it never
    reaches."""
    if sys.platform == "win32":
        return _open_owned_pipe(endpoint)

    import socket

    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.settimeout(CONNECT_DEADLINE_SECS)
        sock.connect(endpoint)
        sock.settimeout(None)
        io = sock.makefile("rwb")
    except BaseException:
        sock.close()
        raise
    sock.close()
    return io


#: Bounded pre-delivery wait for a free pipe instance on Windows. TRAP: it runs BEFORE, and adds to,
#: the liveness read deadline (`READ_DEADLINE_SECS`), so a busy-then-slow call waits up to the sum.
PIPE_BUSY_WAIT_SECS = 1.5
_PIPE_BUSY_POLL_SECS = 0.02
_PIPE_BUSY_WAIT_SLICE_SECS = 0.25


def _open_pipe_waiting(endpoint: str) -> Any:
    """`_open_pipe`, retried for up to `PIPE_BUSY_WAIT_SECS` while every pipe instance is busy
    (Windows `ERROR_PIPE_BUSY` / `EINVAL`), so each call makes its own round trip instead of failing
    open. Pre-delivery only: nothing has been sent, so a retry cannot duplicate a request. The last
    busy error is re-raised once the wait is spent; every other error passes through at once."""
    deadline = time.monotonic() + PIPE_BUSY_WAIT_SECS
    while True:
        try:
            return _open_pipe(endpoint)
        except OSError as exc:
            busy = getattr(exc, "winerror", None) == ERROR_PIPE_BUSY or (
                sys.platform == "win32" and exc.errno == errno.EINVAL
            )
            left = deadline - time.monotonic()
            if not busy or left <= 0:
                raise
            _wait_pipe_instance(endpoint, min(left, _PIPE_BUSY_WAIT_SLICE_SECS))


def _wait_pipe_instance(endpoint: str, secs: float) -> None:
    """Block until the pipe has a free instance (`WaitNamedPipeW`) or `secs` pass; a short sleep where
    the call is unavailable or fails."""
    if sys.platform == "win32":
        try:
            import ctypes

            if ctypes.windll.kernel32.WaitNamedPipeW(endpoint, max(1, int(secs * 1000))):
                return
        except (AttributeError, OSError):
            pass
    time.sleep(min(secs, _PIPE_BUSY_POLL_SECS))


#: Sentinel distinguishing "the deadline expired" from "the server sent an
#: empty frame". The old `Optional[bytes]` return conflated them, which was
#: harmless while both went cold and is not once they diverge.
_TIMED_OUT = object()


class _PendingRead:
    """One `readline()` running in a daemon thread, waitable MORE THAN ONCE.

    Runs the blocking read off this thread so a wedged server never blocks
    this process past a deadline -- on final expiry the thread is simply
    abandoned (never joined again) and dies with the process.

    Waitable more than once because the two questions this module asks have
    different deadlines and only the FIRST is answerable up front: "is the
    server alive?" (`READ_DEADLINE_SECS`) and, when the answer to that is "no
    idea" for a mutation already delivered, "is it still working?"
    (`MUTATION_READ_DEADLINE_SECS`). Re-joining the same thread continues the
    SAME read -- re-issuing it would mean re-sending the request, which for a
    mutation is the very double-execution this class exists to prevent.
    """

    def __init__(self, fh: Any) -> None:
        self._result: dict[str, Any] = {}
        self._thread = threading.Thread(target=self._run, args=(fh,), daemon=True)
        self._thread.start()

    def _run(self, fh: Any) -> None:
        try:
            self._result["line"] = fh.readline()
        except OSError as exc:
            self._result["exc"] = exc
        except ValueError as exc:
            # The caller closed `fh` under an abandoned read ("peek of closed
            # file"). Uncaught, it lands on stderr as a thread traceback.
            self._result["exc"] = ConnectionAbortedError(str(exc))

    def wait(self, deadline_secs: float) -> Any:
        """The frame, or `_TIMED_OUT`. Re-raises an `OSError` the read itself
        hit (e.g. `BrokenPipeError` mid-response) so the caller's own
        broken-pipe handling covers it."""
        self._thread.join(deadline_secs)
        if self._thread.is_alive():
            return _TIMED_OUT
        if "exc" in self._result:
            raise self._result["exc"]
        return self._result.get("line")


#: Kernel verbs that only read (`coordinator/bin/machine-local.py :: _READ_VERBS`).
_MACHINE_LOCAL_READ_VERBS = frozenset({"get", "require", "has", "path", "dir", "dump", "keys"})
#: The kernel's own process-wide backstop (`_machine_local._BACKSTOP_S`), pinned by
#: `test_client_machine_local_stall.py`; this module never imports the kernel.
_MACHINE_LOCAL_BACKSTOP_S = 8.0


def _machine_local_read_deadline(msg: dict) -> Optional[float]:
    """The reply-wait bound for a `machine-local <read verb>` door frame, else None.

    A stalled read must reach the caller as the kernel's typed timeout inside the
    kernel's own deadline, not as the generic mutation wait's -32004.

    Trap: `MACHINE_LOCAL_DEADLINE_S` is read from the caller's env here, while the worker reads
    the warm server's env, so an override shortens only this wait; `0` means the backstop here
    but "no in-process deadline" in `machine-local.py :: _deadline_seconds`.
    """
    params = msg.get("params")
    if msg.get("method") != "invoke.from_argv" or not isinstance(params, dict):
        return None
    argv = params.get("argv")
    if params.get("entrypoint") != "machine-local" or not isinstance(argv, list) or not argv:
        return None
    if argv[0] not in _MACHINE_LOCAL_READ_VERBS:
        return None
    try:
        secs = float(os.environ.get("MACHINE_LOCAL_DEADLINE_S") or _MACHINE_LOCAL_BACKSTOP_S)
    except ValueError:
        secs = _MACHINE_LOCAL_BACKSTOP_S
    return secs if secs > 0 else _MACHINE_LOCAL_BACKSTOP_S


def _machine_local_timeout_response(msg: dict, secs: float) -> dict:
    """The `invoke.from_argv` result for a stalled warm machine-local read: exit 4, typed stderr."""
    verb = msg["params"]["argv"][0]
    return {
        "jsonrpc": "2.0",
        "id": msg.get("id"),
        "result": {
            "stdout": "",
            "stderr": (
                f"machine-local-timeout: warm engine gave no reply to `{verb}` within {secs:g}s "
                f"-- the answer is unknown, not unset\n"
            ),
            "exit_code": 4,
        },
    }


def _op_may_mutate(method: Any) -> bool:
    """True unless the named op is affirmatively classified COMPUTE_ONLY.

    FAIL-CLOSED: an unknown op, an unimportable classification table, anything
    unexpected -- all answer True, because the cost of being wrong in that
    direction is one honest error, and the cost of being wrong in the other is
    a mutation executed twice.

    Imported lazily and ONLY from the post-delivery failure branches, never on
    the happy path: this module is on every invocation's cold-start preamble
    and is import-budget-guarded, and the classification table is neither
    small nor free.

    The reconcile poll itself is the one exception to fail-closed: it is never a mutation, so an
    unavailable table must not turn its unanswered read into a -32004 of its own.
    """
    if method == _RECONCILE_POLL_METHOD or method in _READ_MODE_NAMES:
        return False
    try:
        from coordinator_core.authz.classification import OpClass, classify

        return classify(method) is not OpClass.COMPUTE_ONLY
    except Exception as exc:  # noqa: BLE001 -- fail closed, see docstring
        import logging

        logging.getLogger(__name__).warning("op class of %r unreadable (%s): answering MUTATING", method, exc)
        return True


def _mutation_deadline_for(method: Any) -> float:
    """The mutation read deadline for `method`, derived from the same source
    of truth the CALLER's own kill ceiling comes from -- `ipc`'s per-op
    dispatch resolution -- but WITHOUT the `ceremony.*` performance clamp,
    via `ipc.mutation_read_deadline_for` rather than `ipc._timeout_for`.

    WHY THE CLAMP MUST NOT APPLY HERE. This wait is `mutation_deadline -
    READ_DEADLINE_SECS` at the one call site below. `_timeout_for` clamps
    every `ceremony.*` op to `CEREMONY_BUDGET_SECS`, which is 2.0 -- the same
    value as `READ_DEADLINE_SECS`. So for every ceremony op the extension
    computed `max(0.0, 2.0 - 2.0)` and waited ZERO additional seconds: the
    mechanism whose entire purpose is to not abandon a delivered mutation was
    inert for exactly the ops that commit, while a non-ceremony mutation got
    the intended 28s. Every commit on a loaded box reported
    `WARM_DISPATCH_INDETERMINATE` and then landed seconds later.

    The clamp is a PERFORMANCE bar; this is a TRANSPORT deadline. See
    `ipc.mutation_read_deadline_for` for why conflating them turns a slowness
    report into an integrity unknown. No budget is widened by this: the op is
    still held to `CEREMONY_BUDGET_SECS` and still reported when it misses.

    THE DERIVATION ALWAYS RUNS. An explicit `MUTATION_READ_DEADLINE_SECS`
    (a test, an operator) may only NARROW the result -- `min(override,
    derived)` -- never widen it and never replace it. A monkeypatch that
    lowers the deadline keeps working unchanged, which is what the existing
    tests pin; a reassignment that raises it is inert, because raising a
    dial to make a slow op fit is the habit the 2026-08-21 PM ruling bans,
    and because honoring one verbatim skipped this derivation outright and
    with it the `ceremony.*` `ipc.CEREMONY_BUDGET_SECS` clamp -- a clamp
    bypass reachable from any import-time reassignment of a module constant.

    Imported lazily and ONLY from the post-delivery expiry path, matching
    `_op_may_mutate`'s own lazy-on-failure-path-only pattern above: this
    module is on every invocation's cold-start preamble and is
    import-budget-guarded, and `ipc` is neither small nor free. On any
    import or lookup failure the derivation degrades to
    `_MUTATION_READ_DEADLINE_DEFAULT` -- the fail-safe floor, still subject
    to the same narrowing-only `min` -- never to an unbounded or unresolved
    wait.
    """
    try:
        from coordinator_core.ipc import mutation_read_deadline_for

        derived = mutation_read_deadline_for(method)
    except Exception:
        derived = _MUTATION_READ_DEADLINE_DEFAULT
    if MUTATION_READ_DEADLINE_SECS != _MUTATION_READ_DEADLINE_DEFAULT:
        return min(MUTATION_READ_DEADLINE_SECS, derived)
    return derived


#: WHAT THIS MESSAGE MAY CLAIM, and why it no longer claims delivery
#: (example-retrieval-repo-ue-addon-em, 2026-09-02): it used to open "this MUTATING op's
#: request was delivered to the warm engine". `delivered` is set after
#: `flush()` returns, which proves the bytes left THIS process -- not that the
#: engine read them, and not that it dispatched them. A complete frame sitting
#: unread in the pipe buffer is indistinguishable here from one the server is
#: mid-way through executing.
#:
#: That reporter hit the unread case on a first warm call: they reconciled,
#: found nothing had happened, and an identical retry landed all six
#: directives cleanly. The refusal was still the RIGHT action -- this client
#: cannot tell the two apart, and re-running a mutation that WAS executing is
#: the double-commit this exists to prevent -- but the sentence asserting
#: delivery was not something the client knew. Their own note names the cost:
#: a message that overclaims on the common case trains its readers to skip it,
#: and this one must be read every time it fires.
#:
#: So the text now states the uncertainty it actually has and keeps every
#: instruction unchanged.
#:
#: 2026-09-21 (C4, docs/plans/2026-09-20-stop-the-engine-spawning-to-talk-to-
#: itself.md): "a slow op is not a hung one, and the engine does not stop when
#: this client stops waiting" cut for the same reason. Both are claims about the
#: engine this client cannot observe, and both were contradicted the day they
#: were cited: a no-op ping waited 28.8s on a server idle at 0.0% CPU, which is
#: neither "slow" nor observably "working". The "may never have started" half
#: already carries the only uncertainty the client actually has. NEGATIVE SPEC: do not restore a delivery claim here
#: without a server-side read/dispatch acknowledgement to support it -- an ack
#: is the only thing that would make the stronger sentence true, and no part
#: of today's framing gives this client one.
_MUTATION_INDETERMINATE_MESSAGE = (
    "warm dispatch indeterminate: this MUTATING op's request was written to "
    "the warm engine's pipe, which did not answer in time. Whether the engine "
    "read it is unknown from here, so the op may have COMPLETED, or may never "
    "have started. The absence of a trace is not evidence the op did not run. "
    "Deliberately NOT retried and NOT re-run cold here: a mutation the engine "
    "IS executing, re-executed, is the double-execution this refusal prevents "
    "(state/bug-backlog/2026-08-19-scoped-git-commit-still-reports-a-landed-"
    "d4c7d9dc8e14.yaml). Retry is NOT safe: run the printed warm.request_status "
    "poll (phase queued = never ran; running/done = ran); for a commit, "
    "`git log -1 -- <path>` or `git status` shows whether it landed."
)


#: The SERVER-SIDE sibling, for `ipc._timeout_error_envelope`. Kept here, next to
#: the client message and imported from there, so the two stay one edit apart
#: rather than two copies that drift -- the same single-home reasoning that
#: constant's own consumer records.
#:
#: It exists because the two sites know DIFFERENT things and must not share a
#: sentence. This client cannot tell whether the engine read its bytes at all;
#: `ipc`'s timeout fires INSIDE the engine, around an op it has already read
#: and dispatched, so "may never have started" would be false there. Until
#: 2026-09-02 `ipc` imported the client's text verbatim and inherited a
#: delivery claim that happened to be true for it and not for the client --
#: correcting the client's overclaim is what made the shared sentence
#: untenable for both.
_OP_TIMEOUT_INDETERMINATE_MESSAGE = (
    "warm dispatch indeterminate: this MUTATING op was dispatched inside the "
    "warm engine and exceeded its own budget before returning. The op may have "
    "COMPLETED -- the engine does not stop executing when its budget expires. "
    "Deliberately NOT retried here: re-executing a dispatched mutation whose "
    "outcome is unknown is exactly the double-execution this refusal prevents "
    "(state/bug-backlog/2026-08-19-scoped-git-commit-still-reports-a-landed-"
    "d4c7d9dc8e14.yaml). Retry is NOT safe: reconcile first; for a commit, "
    "`git log -1 -- <path>` or `git status` shows whether it landed."
)


#: The fire-and-forget sibling of `_MUTATION_INDETERMINATE_MESSAGE`. Rendered
#: instead of it when `evidence_class(method)` is `FIRE_AND_FORGET`
#: (docs/decisions/DR-442-completion-evidence-is-the-engine-s-record-not-the-side-effect.md):
#: the op's own effect lands off-box or after return, so the result is
#: telemetry, never an instruction to reconcile or re-run by hand.
_FIRE_AND_FORGET_INDETERMINATE_MESSAGE = (
    "warm dispatch indeterminate: this MUTATING op's request was written to "
    "the warm engine's pipe, which did not answer in time. This op's own "
    "effect lands off-box or after the handler returns, so its outcome was "
    "not observed here and is not this caller's to adjudicate. Deliberately "
    "NOT retried and NOT re-run cold here: the next cadence tick re-drives "
    "it, not a blind re-run "
    "(state/bug-backlog/2026-08-19-scoped-git-commit-still-reports-a-landed-"
    "d4c7d9dc8e14.yaml). Retry is NOT safe: none is needed."
)


#: `dispatch.emit`'s indeterminate text. The door still never re-sends it (not in
#: `_COLD_REPLAY_SAFE`); the CALLER may, because the engine answers a re-send of the same
#: sizing_path or ask with the live run's run_id instead of minting a second run.
_EMIT_INDETERMINATE_MESSAGE = (
    "warm dispatch indeterminate: this dispatch.emit was written to the warm engine, which did "
    "not answer in time. Run the printed warm.request_status poll; state not_received "
    "means the emit was NOT STARTED, so re-send the emit. Otherwise re-send the same params: a live "
    "run already holding the same sizing_path or ask answers with its run_id, so the re-send "
    "yields exactly one run."
)


#: A `JOURNALED_LATE_OUTCOME` op's indeterminate text: the handler outlives the budget and the engine
#: journals its outcome, so the poll (not a re-run) reads what it did.
_LATE_OUTCOME_INDETERMINATE_MESSAGE = (
    "warm dispatch indeterminate: this op was written to the warm engine and may still be running past "
    "the op budget; the engine journals its outcome under the request key. Run the printed "
    "warm.request_status poll (state finished carries the op's late result); do not re-run before it answers."
)


#: Commit-class keyed ops: their poll answers a `land_record` verdict (committed / not_committed /
#: inconclusive) with a `retry` gate; the indeterminate text points the caller at that gate.
_COMMIT_CLASS_METHODS = frozenset({"ceremony.commit_v2", "session.safe_commit_offer"})
_COMMIT_RETRY_GATE_SENTENCE = (
    "For this commit-class op the poll's land_record.verdict and land_record.retry gate are the only "
    "retry authority: re-run only when retry.eligible is true (run retry.command); committed means "
    "do not retry, and inconclusive means wait for retry.settles_on (worker_end / attributable_commit)."
)


def _indeterminate_text_for(method: Any) -> str:
    """The indeterminate message text for `method`, selected by its declared
    completion-evidence class (docs/decisions/DR-442-completion-evidence-is-
    the-engine-s-record-not-the-side-effect.md).

    Imported lazily and ONLY from this failure-path function, matching
    `_op_may_mutate`'s own lazy-on-failure-path-only pattern: this module is
    on every invocation's cold-start preamble. `UNDECLARED`, and any import
    or lookup failure, fall back to the fail-closed `_MUTATION_INDETERMINATE_MESSAGE`.
    """
    if method == "dispatch.emit":
        return _EMIT_INDETERMINATE_MESSAGE
    try:
        from coordinator_core.authz.completion_evidence import EvidenceClass, evidence_class

        if evidence_class(method) is EvidenceClass.FIRE_AND_FORGET:
            return _FIRE_AND_FORGET_INDETERMINATE_MESSAGE
        if evidence_class(method) is EvidenceClass.JOURNALED_LATE_OUTCOME:
            return _LATE_OUTCOME_INDETERMINATE_MESSAGE
    except Exception:  # noqa: BLE001 -- fail closed, see docstring
        pass
    return _MUTATION_INDETERMINATE_MESSAGE


#: The poll op named in every client-minted -32004 (D5, C5). A bare literal,
#: not imported from `coordinator_core.ops.warm_request_status` -- importing
#: that module would pull the ops-registration graph onto this client's
#: cold-start preamble, which `test_warm_reach_import_ceiling.py` forbids.
_RECONCILE_POLL_METHOD = "warm.request_status"


def _delivering_engine() -> Optional[dict]:
    """`{"pid": int}` of the engine whose breadcrumb is on disk now, or None.
    Failure-path only (a disk read; `breadcrumb` is imported here, never at module
    scope -- cold-start preamble). Never raises."""
    try:
        from coordinator_core.warm import breadcrumb
        from coordinator_core.warm.engine_root import current_engine_clone

        pid = (breadcrumb.read_breadcrumb(current_engine_clone()) or {}).get("pid")
    except Exception:  # noqa: BLE001 -- diagnostics never mask the envelope
        return None
    return {"pid": pid} if isinstance(pid, int) and not isinstance(pid, bool) else None


def _poll_command_for(dispatch_key: str, engine: Optional[dict] = None) -> str:
    """The exact, runnable poll invocation for `dispatch_key` (C5).

    Follows the one precedent already in the tree for a printed CLI
    reconcile command (`ops/session/guard_settings_integrity.py ::
    _KS_DETAIL_COMMAND`): `python3 -m coordinator_core.invoke <op> <params>
    --bare`. `--bare` prints just `result`, matching a poll's own shape (a
    caller wants the state dict, not a JSON-RPC envelope).
    """
    poll: dict = {"key": dispatch_key}
    if engine:
        poll["expect_engine"] = engine
    params = json.dumps(poll, ensure_ascii=False)
    return f"python3 -m coordinator_core.invoke {_RECONCILE_POLL_METHOD} '{params}' --bare"


def _journaled_outcome(dispatch_key: Optional[str]) -> Optional[dict]:
    """The `finished` payload the engine journaled for `dispatch_key` (the op landed
    before its reply or worker was lost), or None. Failure-path only; never raises."""
    if not dispatch_key:
        return None
    try:
        from coordinator_core.warm import breadcrumb, dispatch_ack
        from coordinator_core.warm.engine_root import current_engine_clone

        svc = breadcrumb.svc_dir(current_engine_clone())
        return dispatch_ack.read_outcome(dispatch_ack.journal_dir_under(svc), dispatch_key)
    except Exception:  # noqa: BLE001 -- diagnostics never mask the envelope
        return None


def _abandoned_in_import(dispatch_key: Optional[str]) -> bool:
    """True when `dispatch_key`'s worker is still in the cold import of its op's module and this
    call fenced it: the handler will never start, so the op did not run. Failure-path only;
    never raises."""
    if not dispatch_key:
        return False
    try:
        from coordinator_core.warm import breadcrumb, dispatch_ack
        from coordinator_core.warm.engine_root import current_engine_clone

        svc = breadcrumb.svc_dir(current_engine_clone())
        return dispatch_ack.abandon_import_phase(dispatch_ack.journal_dir_under(svc), dispatch_key)
    except Exception:  # noqa: BLE001 -- diagnostics never mask the envelope
        return False


_STALL_DUMPS_DIRNAME = "stall-dumps"
_SAFE_KEY_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_.")


def _stall_dump_sentence(dispatch_key: Optional[str]) -> "tuple[str, Optional[str], Optional[str]]":
    """`(sentence, dump_path, absent_reason)` naming the engine's stall dump for
    `dispatch_key`, or why none is on disk. Failure-path only: `breadcrumb` is imported
    here, never at module scope (cold-start preamble). Globs one bounded directory
    (`STALL_DUMP_KEEP` files); never raises."""
    reason = "no stall dump matches this request"
    try:
        from coordinator_core.warm import breadcrumb
        from coordinator_core.warm.engine_root import current_engine_clone

        dump_dir = breadcrumb.svc_dir(current_engine_clone()) / _STALL_DUMPS_DIRNAME
    except Exception:  # noqa: BLE001 -- diagnostics never mask the envelope
        reason = "the stall directory could not be resolved"
        return f"No stall dump named: {reason}.", None, reason
    if not dispatch_key or not set(dispatch_key) <= _SAFE_KEY_CHARS:
        reason = "this request carries no dispatch key to match a dump"
    else:
        try:
            hits = sorted(dump_dir.glob(f"*-*{dispatch_key}*.txt"), reverse=True)
        except OSError:
            hits = []
            reason = "the stall directory is unreadable"
        if hits:
            return f"Stall dump: {hits[0]}.", str(hits[0]), None
    return (
        f"No stall dump named: {reason}; the engine writes dumps under {dump_dir}.",
        None,
        reason,
    )


def stall_dir_named() -> str:
    """The stall-dump dir the engine published at `<settings home>/state/warm-stall-dir.txt`, or
    `unknown`. One small read, no spawn; never raises."""
    try:
        from coordinator_core._settings_home import settings_home

        text = (settings_home() / "state" / "warm-stall-dir.txt").read_text(encoding="utf-8").strip()
    except Exception:  # noqa: BLE001 -- diagnostics never mask the envelope
        return "unknown"
    return text or "unknown"


def _indeterminate_envelope(
    msg: dict,
    detail: str,
    dispatch_key: Optional[str] = None,
    waited_secs: Optional[float] = None,
) -> dict:
    """A JSON-RPC error envelope for a written-but-unanswered mutation.

    Returned rather than raised, and returned rather than `None`, because both
    alternatives are wrong in the same direction: `None` is this module's
    "go cold" signal, which re-runs the op, and a raise is swallowed by
    `try_warm_dispatch`'s Backstop 2 into that same `None`. An envelope reaches
    `coordinator_core.invoke.__main__` as THE response, so the cold path is
    skipped and the caller's existing error ladder surfaces this text.

    `dispatch_key`, when given (every live call site mints one -- see
    `_try_warm_dispatch_inner`), is threaded into `error.data.dispatch_key`
    and `error.data.reconcile` (contract § 9, D5), and the exact poll
    invocation is appended to the message text. This does NOT restore the
    delivery claim the message deliberately withholds -- the poll, not this
    message, is what now knows whether the op ran.

    `waited_secs`, when given, adds `error.data.diagnosis` naming the
    `no_reply` case (vs the server's `worker_died`): op, how long the client
    waited after delivery, and the stage that ended the wait.
    """
    landed = _journaled_outcome(dispatch_key)
    if landed is not None and landed.get("result") is not None and landed.get("outcome") == "result":
        return {"jsonrpc": "2.0", "id": msg.get("id"), "result": landed["result"]}
    text = _indeterminate_text_for(msg.get("method"))
    if msg.get("method") in _COMMIT_CLASS_METHODS:
        text = f"{text} {_COMMIT_RETRY_GATE_SENTENCE}"
    message = f"{text} ({detail})"
    data: dict = {"retry_safe": False}
    if _abandoned_in_import(dispatch_key):
        data["retry_safe"] = True
        data["import_phase"] = True
        message = (
            f"warm dispatch did not start: the worker was still importing the op's module, "
            f"so the op never ran and is safe to retry ({detail})"
        )
    if msg.get("method") == "dispatch.emit":
        data["resend_returns_existing_run"] = True
    if landed is not None:
        data["landed"] = landed
        message = (
            f"warm dispatch LANDED: the engine journaled this op's outcome before the reply was lost; "
            f"it ran exactly once, do NOT retry. Outcome: {json.dumps(landed, default=str)[:600]}. {message}"
        )
    if waited_secs is not None:
        data["diagnosis"] = {
            "case": "no_reply",
            "op": msg.get("method"),
            "waited_secs": round(waited_secs, 3),
            "stage": detail,
        }
        message = f"{message} [no_reply: op={msg.get('method')!r} waited {waited_secs:.1f}s]"
    error: dict = {
        "code": WARM_DISPATCH_INDETERMINATE,
        "message": message,
    }
    if dispatch_key is not None:
        engine = _delivering_engine()
        reconcile_command = _poll_command_for(dispatch_key, engine)
        error["message"] = f"{message} Reconcile: {reconcile_command}"
        data["reconcile_command"] = reconcile_command
        data["dispatch_key"] = dispatch_key
        if engine:
            data["engine_pid"] = engine["pid"]
        data["reconcile"] = _RECONCILE_POLL_METHOD
        sentence, dump, absent = _stall_dump_sentence(dispatch_key)
        error["message"] = f"{error['message']} {sentence}"
        if dump:
            data["stall_dump"] = dump
        else:
            data["stall_dump_absent_reason"] = absent
    stall_dir = stall_dir_named()
    error["message"] = f"{error['message']} stall_dir={stall_dir}"
    data["stall_dir"] = stall_dir
    error["data"] = data
    return {
        "jsonrpc": "2.0",
        "id": msg.get("id"),
        "error": error,
    }


def _with_reconcile_poll(response: dict, dispatch_key: Optional[str]) -> dict:
    """`response` with the exact `warm.request_status` poll for `dispatch_key` appended when it is a
    server-minted `WARM_DISPATCH_INDETERMINATE` timeout that names none (the server does not see the key).
    Any other reply passes through unchanged; never raises."""
    try:
        error = response.get("error")
        if not dispatch_key or not isinstance(error, dict) or error.get("code") != WARM_DISPATCH_INDETERMINATE:
            return response
        data = error.get("data") if isinstance(error.get("data"), dict) else {}
        if data.get("dispatch_key") or "Reconcile:" in str(error.get("message", "")):
            return response
        command = _poll_command_for(dispatch_key, _delivering_engine())
        error = {
            **error,
            "message": f"{error.get('message', '')} Reconcile: {command} (finished carries the op's late result).",
            "data": {**data, "dispatch_key": dispatch_key, "reconcile_command": command, "reconcile": _RECONCILE_POLL_METHOD},
        }
        return {**response, "error": error}
    except Exception:  # noqa: BLE001 -- the poll text is a courtesy; the envelope stands
        return response


#: Total wall budget of one reconcile poll (open + write + read), over the door the op rode; a poll
#: that overruns it is no answer and the indeterminate envelope stands. `_reconcile_poll` joins the
#: whole poll under `min(this, 0.5)`, so the 500ms brightline holds even when open or write blocks.
RECONCILE_POLL_SECS = 0.5


def _reconciled_reply(msg: dict, status: Any) -> Optional[dict]:
    """The JSON-RPC reply a TERMINAL `warm.request_status` answer settles, else None.

    Only `state: finished` is terminal: `result` (with the kept payload) or a recorded `error`.
    `not_received`, `queued`, `executing` and every `unknowable` (worker killed or lost, engine
    restarted, expired) settle nothing and stay indeterminate.
    """
    if not isinstance(status, dict) or status.get("state") != "finished":
        return None
    outcome = status.get("outcome")
    if outcome == "result" and "result" in status:
        return {"jsonrpc": "2.0", "id": msg.get("id"), "result": status["result"]}
    code = status.get("error_code")
    if outcome == "error" and isinstance(code, int) and not isinstance(code, bool):
        if code == WARM_DISPATCH_INDETERMINATE:
            return None
        text = status.get("failure_text")
        message = text if isinstance(text, str) and text else "op failed; outcome reconciled from warm.request_status"
        return {"jsonrpc": "2.0", "id": msg.get("id"), "error": {"code": code, "message": message}}
    return None


def _reconcile_poll(pipe: str, token: str, dispatch_key: str, engine: Optional[dict]) -> Optional[dict]:
    """One bounded `warm.request_status` poll for `dispatch_key` over the warm pipe: its `result`
    object, or None on any failure or when the poll outlives `min(RECONCILE_POLL_SECS, 0.5)`. The
    poll runs on a daemon thread, so a blocked open or write cannot hold the caller past the bound;
    an abandoned poll closes its own handle when it unblocks. Never re-sends the op; never raises."""
    box: list = []
    worker = threading.Thread(
        target=lambda: box.append(_reconcile_poll_blocking(pipe, token, dispatch_key, engine)),
        daemon=True,
    )
    worker.start()
    worker.join(min(RECONCILE_POLL_SECS, 0.5))
    return box[0] if box else None


def _reconcile_poll_blocking(pipe: str, token: str, dispatch_key: str, engine: Optional[dict]) -> Optional[dict]:
    """`_reconcile_poll`'s body: may block in open or write; its caller bounds it."""
    fh = None
    started = time.monotonic()
    try:
        params: dict = {"key": dispatch_key}
        if engine:
            params["expect_engine"] = engine
        frame = {
            "jsonrpc": "2.0",
            "id": "reconcile",
            "method": _RECONCILE_POLL_METHOD,
            "params": params,
            "_engine_token": token,
        }
        fh = _open_pipe(pipe)
        fh.write(json.dumps(frame, ensure_ascii=False).encode("utf-8") + b"\n")
        fh.flush()
        remaining = min(RECONCILE_POLL_SECS, 0.5) - (time.monotonic() - started)
        if remaining <= 0:
            return None
        line = _PendingRead(fh).wait(remaining)
        if line is _TIMED_OUT or not line or not line.strip():
            return None
        reply = json.loads(line)
        result = reply.get("result") if isinstance(reply, dict) else None
        return result if isinstance(result, dict) else None
    except Exception:  # noqa: BLE001 -- a failed poll leaves the indeterminate envelope
        return None
    finally:
        if fh is not None:
            try:
                fh.close()
            except Exception:  # noqa: BLE001
                pass


RECONCILE_SETTLE_SECS = 60.0
RECONCILE_SETTLE_INTERVAL_SECS = 0.25
RECONCILE_SETTLE_MAX_INTERVAL_SECS = 2.0


def _still_running(status: Any) -> bool:
    """True when `status` says the engine still holds the op (`queued` or `executing`): a later
    poll can settle it. Every other state, and a failed poll, is final for the door."""
    return isinstance(status, dict) and status.get("state") in ("queued", "executing")


def _reconcile_or_indeterminate(
    msg: dict,
    detail: str,
    dispatch_key: Optional[str],
    pipe: str,
    token: str,
    waited_secs: Optional[float] = None,
    resend: "Optional[Callable[[], Optional[dict]]]" = None,
) -> dict:
    """`_indeterminate_envelope`, unless `warm.request_status` (re-read while the op is still
    queued/executing, up to `RECONCILE_SETTLE_SECS`) or the dispatch journal reads a terminal
    outcome for the keyed op: then that outcome is the reply. The op is never re-run, except an
    op in `_RESTART_RESEND_SAFE` whose status is `unknowable/engine-restarted`: `resend` runs once."""
    envelope = _indeterminate_envelope(msg, detail, dispatch_key, waited_secs)
    error = envelope.get("error")
    data = error.get("data") if isinstance(error, dict) else None
    if (
        not isinstance(error, dict)
        or not isinstance(data, dict)
        or not dispatch_key
        or data.get("dispatch_key") != dispatch_key
    ):
        return envelope
    if error.get("code") != WARM_DISPATCH_INDETERMINATE or data.get("import_phase"):
        return envelope
    engine = {"pid": data["engine_pid"]} if isinstance(data.get("engine_pid"), int) else None
    status = _reconcile_poll(pipe, token, dispatch_key, engine)
    reply = _reconciled_reply(msg, status)
    settle_budget = RECONCILE_SETTLE_SECS
    bound = None
    try:
        from coordinator_core.ops.workflow_fire.issued_deadline import DeadlineRefused, current_issued_deadline

        bound = current_issued_deadline()
        if bound is not None:
            settle_budget = min(settle_budget, bound.remaining_s())
    except DeadlineRefused:
        settle_budget = 0.0
    deadline = time.monotonic() + settle_budget
    interval = RECONCILE_SETTLE_INTERVAL_SECS
    while reply is None and _still_running(status):
        if bound is not None:
            try:
                remaining = min(deadline - time.monotonic(), bound.remaining_s())
            except DeadlineRefused:
                break
        else:
            remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(interval, remaining))
        interval = min(interval * 2, RECONCILE_SETTLE_MAX_INTERVAL_SECS)
        landed = _journaled_outcome(dispatch_key)
        if isinstance(landed, dict) and landed.get("outcome") == "result" and landed.get("result") is not None:
            return {"jsonrpc": "2.0", "id": msg.get("id"), "result": landed["result"]}
        status = _reconcile_poll(pipe, token, dispatch_key, engine)
        reply = _reconciled_reply(msg, status)
    if (
        reply is None
        and resend is not None
        and _replay_op_name(msg) in _RESTART_RESEND_SAFE
        and isinstance(status, dict)
        and status.get("state") == dispatch_ack.STATE_UNKNOWABLE
        and status.get("reason") == dispatch_ack.REASON_ENGINE_RESTARTED
    ):
        reply = resend()
    return reply if reply is not None else envelope


#: Consecutive unanswered calls (connect timeout / busy, or a read that outlived its full
#: deadline) with no answered call in between, across every caller of one engine token, that
#: mean the engine is hung rather than busy. A busy engine still answers one caller per accept
#: tick and every answer clears the count, so a run of K with zero answers is not contention.
UNANSWERED_RESTART_K = 5
#: An unanswered run older than this is a stale file, not a chain.
_UNANSWERED_CHAIN_SECS = 120.0
#: The counter write and the restart decision each run under starved IO; either overrunning
#: this reads as "no decision".
_UNANSWERED_DEADLINE_SECS = 1.0
_UNANSWERED_FILENAME = "unanswered.json"
#: Key in the unanswered file: wall-clock epoch the engine reads unhealthy until (a live restart backoff).
_UNHEALTHY_KEY = "unhealthy_until"
#: `hang_restart.HANG_RESTART_LOG_FILENAME`, spelled here because importing `hang_restart` pulls
#: `breadcrumb` onto the hot path; `test_client_cold_direct_while_reborn_unhealthy.py` pins them equal.
_HANG_RESTART_LOG_FILENAME = "hang-restarts.log"
#: In-process twin of `_UNHEALTHY_KEY`: `(token, until)` for a caller that outlives one call.
_unhealthy_mark: Optional[tuple] = None


def _unanswered_path() -> Path:
    """The counter file beside the discovery record (`breadcrumb.svc_dir`'s directory).

    Re-derives `breadcrumb.svc_dir` / `_runtime_base` because importing `breadcrumb` pulls
    `session.core` onto every call's hot path; `test_client_unanswering_restart.py` pins the
    two derivations equal."""
    import hashlib

    base = (
        os.environ.get("COORDINATOR_WARM_RUNTIME_BASE", "").strip()
        or os.environ.get("LOCALAPPDATA")
        or str(Path.home() / ".cache")
    )
    clone_hash = hashlib.sha1(str(_engine_clone_root().resolve()).encode("utf-8")).hexdigest()[:16]
    return Path(base) / "coordinator" / "warm" / clone_hash / _UNANSWERED_FILENAME


def _run_bounded(fn, deadline: float):
    """`fn()`'s result, or None when it raised or outlived `deadline` (the leg is abandoned)."""
    box: list = []

    def _leg() -> None:
        try:
            box.append(fn())
        except Exception:  # noqa: BLE001 -- an unreadable disk reads as no decision
            pass

    helper = threading.Thread(target=_leg, name="warm-unanswered", daemon=True)
    helper.start()
    helper.join(deadline)
    return box[0] if box else None


def _count_unanswered(token: str, now: float, started: Optional[float] = None) -> int:
    """One more unanswered call for `token`; the run restarts at 1 for another token or a stale file.

    A call that began before the last counted one gave up (`started` < its stamp) was in flight
    beside it, so it is the same delay seen twice: it adds nothing and returns 0, so it never
    re-triggers the restart request the counted call already made at K.
    """
    path = _unanswered_path()
    count = 1
    unhealthy_until = None
    # Read-modify-write is unlocked: a concurrent caller can lose an increment, which only delays
    # the restart; a torn read falls back to 1.
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
        if record.get("token") == token and 0.0 <= now - float(record["last"]) < _UNANSWERED_CHAIN_SECS:
            if started is not None and started < float(record["last"]):
                return 0
            count = int(record["count"]) + 1
            unhealthy_until = record.get(_UNHEALTHY_KEY)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    fresh = {"token": token, "count": count, "last": now}
    if isinstance(unhealthy_until, (int, float)) and not isinstance(unhealthy_until, bool):
        fresh[_UNHEALTHY_KEY] = unhealthy_until
    path.write_text(json.dumps(fresh), encoding="utf-8")
    return count


def _clear_unanswered() -> None:
    """Drop the run counter: one unlink, run inline so an answered call spawns no thread."""
    try:
        os.unlink(_unanswered_path())
    except OSError:
        pass


def _mark_unhealthy_in_backoff(token: str) -> None:
    """Mark the engine unhealthy until its restart backoff ends, when a restart sits inside one.

    Called after an unanswered call is counted (run >= 1): the reborn engine left a call
    unanswered while the restart log's last restart is still inside `hang_restart._gate`'s
    backoff, so the next read-only call goes cold-direct (`_cold_direct_while_unhealthy`).
    One tail read of the restart log, no spawn; the log's absence (no restart ever) returns
    before `hang_restart` is imported. Writes the mark into the unanswered file and the process."""
    global _unhealthy_mark
    path = _unanswered_path()
    if not (path.parent / _HANG_RESTART_LOG_FILENAME).exists():
        return
    from coordinator_core.warm import hang_restart

    svc = path.parent
    now = time.time()
    lines = hang_restart._tail_lines(svc / hang_restart.HANG_RESTART_LOG_FILENAME)
    reason, backoff = hang_restart._gate(svc, lines, now, hang_restart.RESTART_MIN_INTERVAL_SECS)
    last, _ = hang_restart._last_line(lines, restart=True)
    if reason != "backoff" or last is None or last + backoff <= now:
        return
    until = float(last + backoff)
    _unhealthy_mark = (token, until)
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
        record[_UNHEALTHY_KEY] = until
        path.write_text(json.dumps(record), encoding="utf-8")
    except (OSError, ValueError, TypeError, AttributeError):
        pass


def _cold_direct_while_unhealthy(token: str, msg: dict) -> bool:
    """True when `msg` is a read-only op and the engine for `token` is marked unhealthy inside a
    restart backoff: the caller goes cold before connecting. A mutating or unclassifiable op
    never does (its reply stays `_reconcile_or_indeterminate`'s). No mark: one file read, no import."""
    now = time.time()
    mark = _unhealthy_mark
    until = mark[1] if mark is not None and mark[0] == token else None
    if until is None:
        try:
            record = json.loads(_unanswered_path().read_text(encoding="utf-8"))
            if record.get("token") == token:
                value = record.get(_UNHEALTHY_KEY)
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    until = float(value)
        except (OSError, ValueError, TypeError, AttributeError):
            return False
    if until is None or until <= now:
        return False
    return not _op_may_mutate(_classified_op_name(msg))


def _request_restart(count: int) -> Optional[str]:
    """Ask `hang_restart.decide` about the live engine in the discovery record and, on
    "restart", end it. The note names the outcome, or the backoff remaining when suppressed."""
    from coordinator_core.warm import breadcrumb, hang_restart
    from coordinator_core.warm.engine_root import current_engine_clone

    root = current_engine_clone()
    record = breadcrumb.read_breadcrumb(root) or {}
    pid = record.get("pid")
    if not isinstance(pid, int) or isinstance(pid, bool):
        return None
    epoch = record.get("stable_pid_start_epoch")
    if not breadcrumb.stable_pid_alive(pid, "", str(epoch if isinstance(epoch, int) else 0)):
        return None
    svc = breadcrumb.svc_dir(root)
    verdict = hang_restart.decide(svc, server_pid=pid, source="client-unanswering")
    if verdict == "restart":
        hang_restart.exit_server(pid)
        _clear_unanswered()
        return (
            f"engine pid {pid} left {count} consecutive calls unanswered; "
            "restart requested, the next call spawns the replacement"
        )
    now = time.time()
    lines = hang_restart._tail_lines(svc / hang_restart.HANG_RESTART_LOG_FILENAME)
    reason, backoff = hang_restart._gate(svc, lines, now, hang_restart.RESTART_MIN_INTERVAL_SECS)
    last, _ = hang_restart._last_line(lines, restart=True)
    remaining = max(0.0, backoff - (now - last)) if last is not None else 0.0
    return (
        f"engine pid {pid} left {count} consecutive calls unanswered; restart suppressed "
        f"({reason or 'hold'}), backoff remaining {remaining:.0f}s"
    )


def _note_unanswered(token: str, started: Optional[float] = None) -> Optional[str]:
    """Count one unanswered call (begun at wall-clock `started`) against `token`; at
    `UNANSWERED_RESTART_K` request a backed-off restart. Calls overlapping an already counted
    one add nothing, so one delay seen by concurrent hooks never reaches K. Returns a note for the
    caller's text, or None for "no decision" (below K, a dead pid, any OSError or overrun). Never raises."""
    try:
        def _count_and_mark() -> int:
            run = _count_unanswered(token, time.time(), started)
            if run >= 1:
                _mark_unhealthy_in_backoff(token)
            return run

        count = _run_bounded(_count_and_mark, _UNANSWERED_DEADLINE_SECS)
        if count is None or count < UNANSWERED_RESTART_K:
            return None
        note = _run_bounded(lambda: _request_restart(count), _UNANSWERED_DEADLINE_SECS)
    except Exception:  # noqa: BLE001 -- the call path never fails on a restart decision
        return None
    if note:
        print(f"[warm-client] {note}", file=sys.stderr)
    return note


def try_warm_dispatch(
    msg: dict, *, read_deadline_secs: Optional[float] = None, hook_path: bool = False
) -> Optional[dict]:
    """Attempt one warm-pipe request/response for JSON-RPC request `msg`.

    `hook_path=True` (or `COORDINATOR_WARM_BOOT_WAIT_SECS<=0`) bounds a miss
    under a held publish marker to `DRAIN_WAIT_SECS`: cold at once, no spawn.

    `read_deadline_secs`, when given, lowers the liveness read below
    `READ_DEADLINE_SECS` so a caller holding its own bound (the op/CLI door's
    `_wait_for_warm_boot`) can charge the attempt against it. It bounds the
    whole read ONLY for a compute-only op, whose expiry is a plain miss.
    NEGATIVE SPEC: it never shortens a DELIVERED mutation's wait -- the
    extension still runs to `_mutation_deadline_for`, because abandoning a
    delivered mutation early mints an indeterminate for an op that may merely
    be slow. A caller that must bound a mutation probes with a compute-only op
    first and dispatches the mutation only once the server answers.

    Returns the JSON-RPC response dict when the warm server served it --
    ANY well-formed response counts, including an error envelope, per the
    anti-storm table, EXCEPT an ENGINE_SKEW (-32002) error, which means
    "server up and stale" and goes cold instead. Returns None for every
    other outcome (warmth disabled, no pipe, busy, someone else's pipe, a
    broken mid-request pipe after one re-open, a malformed response, or
    read-deadline expiry) -- the caller (`coordinator_core.invoke.
    __main__.main`) falls through to its existing, unmodified cold
    dispatch path on None.

    Never raises -- Backstop 2, "the cold path is a SUCCESS path": nothing
    in this preamble may fail in a way that fails the op, so any
    unanticipated exception is caught here and treated as a cold-path
    signal rather than propagated.
    """
    result = try_warm_dispatch_no_spawn(msg, read_deadline_secs=read_deadline_secs, hook_path=hook_path)
    if spawn_wanted():
        try:
            _spawn_once()
        except Exception as exc:  # noqa: BLE001 -- Backstop 2: never fail the op
            _record_permanent_preamble_failure(exc)
    return result


def try_warm_dispatch_no_spawn(
    msg: dict, *, read_deadline_secs: Optional[float] = None, hook_path: bool = False
) -> Optional[dict]:
    """`try_warm_dispatch` that never starts a server on a "no server" miss.

    `spawn_wanted()` reports whether the miss was the one that would have. Same return and
    never-raises contract; a caller that must not spawn (a sandboxed codex EM) uses this."""
    _warm_attempt.spawn_wanted = False
    try:
        result = _try_warm_dispatch_inner(msg, read_deadline_secs, hook_path)
    except Exception as exc:  # noqa: BLE001 -- Backstop 2: never fail the op
        if hook_path:
            print(
                f"[warm-client] preamble failed, falling back to cold: {exc!r}",
                file=sys.stderr,
            )
        else:
            _print_preamble_notice(msg.get("method"), exc)
        _record_permanent_preamble_failure(exc)
        result = None
    if result is None:
        _record_cold_fallback(msg.get("method"))
    return result


def _print_preamble_notice(op: object, exc: BaseException) -> None:
    """One plain stderr notice that the op runs the slower route; the raw exception goes to the log."""
    try:
        from coordinator_core import engine_failure

        text = engine_failure.message(
            str(op or "command"),
            exc,
            effect="The work still runs here, slower.",
            cause=engine_failure.RAN_SLOWER,
        )
        print("[warm-client] " + text, file=sys.stderr)
    except Exception:  # noqa: BLE001 -- Backstop 2: the notice never fails the op
        print("[warm-client] the warm engine could not be reached; running the slower route.", file=sys.stderr)


def spawn_wanted() -> bool:
    """True when this thread missed because no server was listening."""
    return getattr(_warm_attempt, "spawn_wanted", False)


def _record_permanent_preamble_failure(exc: Exception) -> None:
    """Record `_cold_reason` for a Backstop 2 failure that will recur
    identically on every retry, so the caller does not advise a retry.

    THE SECOND ROUTE TO ONE CONTRADICTION. `SocketPathTooLongError` is
    raised by `election.socket_path` when the runtime base makes the socket
    path exceed `sun_path` -- a property of the base, not of this call. Left
    unclassified it reached the caller as an ordinary transient miss, and
    the operator got the same "go cold, and cold is forbidden" pair that the
    absent-engine-root arm produced: warm unavailable, cold refused, retry
    advised, nothing that changes on a retry. The exception already carries
    both the path and the byte budget, so the reason wraps it verbatim
    rather than re-deriving either.

    Deliberately narrow. Every other Backstop 2 exception stays unclassified
    and keeps the retry advice: an unanticipated failure in the preamble is
    exactly the case where "this recurs forever" is a guess, and a wrong
    permanent verdict removes the advice that would have worked.

    NEVER OVERWRITES an already-established reason, and the asymmetry with
    `_log_live_tree_cold_once` (which always writes) is deliberate. Both
    conditions can hold at once -- an unstamped or absent engine root AND a
    runtime base too long to bind -- and the root-resolution reason is the
    one the operator must act on first, since it is upstream of which clone
    is even being asked to host a server. First permanent reason wins here;
    the root-resolution site outranks it and may replace it.
    """
    global _cold_reason
    if _cold_reason is not None:
        return
    try:
        from coordinator_core.warm.election import SocketPathTooLongError
    except Exception:
        return
    if isinstance(exc, SocketPathTooLongError):
        _cold_reason = (
            f"warm engine: {exc}. No server can bind that path, so no call from this "
            "runtime base reaches one. Remediation: set COORDINATOR_WARM_RUNTIME_BASE "
            "to a shorter directory."
        )


def _process_token_is_restricted() -> bool:
    """True when this process runs under a restricted token (a sandbox child).

    Windows-only; False off Windows and on any API failure, so a probe
    problem never invents a cause."""
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        from ctypes import wintypes

        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        advapi32.OpenProcessToken.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.HANDLE),
        ]
        advapi32.IsTokenRestricted.argtypes = [wintypes.HANDLE]
        advapi32.IsTokenRestricted.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        token = wintypes.HANDLE()
        token_query = 0x0008
        if not advapi32.OpenProcessToken(
            kernel32.GetCurrentProcess(), token_query, ctypes.byref(token)
        ):
            return False
        try:
            return bool(advapi32.IsTokenRestricted(token))
        finally:
            kernel32.CloseHandle(token)
    except Exception:  # noqa: BLE001 -- a probe failure names no cause
        return False


def _record_restricted_token_denial(exc: PermissionError) -> None:
    """Record a Darwin EPERM, or name a winerror-5 pipe denial when the caller's token is
    restricted, so the COLD line says why instead of citing a respawn that
    never happened. A non-restricted denial records nothing (still "someone
    else's pipe"). First reason wins; never overwrites."""
    global _cold_reason
    if _cold_reason is not None:
        return
    if sys.platform == "darwin" and exc.errno == errno.EPERM:
        _cold_reason = "warm Unix socket connect denied (EPERM)"
        return
    if getattr(exc, "winerror", None) != 5:
        return
    if not _process_token_is_restricted():
        return
    _cold_reason = (
        "pipe open denied (winerror 5): caller holds a restricted (sandboxed) "
        "token the warm pipe DACL does not admit"
    )


def _record_cold_fallback(op: "str | None" = None) -> None:
    """Record one cold fallback -- the instrument W6+W7 found dead: only
    THIS process (the client) ever observes a cold fallback, so this is
    the sole call site across the whole warm engine that can ever
    increment it. Lazily imported, matching `_op_may_mutate`'s own
    import-budget-guarded pattern: this module is on every invocation's
    cold-start preamble, and every `try_warm_dispatch` call that returns a
    served warm response must never pay this import. Never raises --
    `record_client_cold_fallback` is itself best-effort, and an import
    failure here is swallowed the same way (Backstop 2: nothing in the
    preamble may fail in a way that fails the op).

    `op` and the pid are carried so a BURST can be attributed. A row used to
    be a bare timestamp, and on 2026-08-25 this file recorded 1600 of them
    in 13 seconds (~123/s) with no way to say which process or which op
    produced any of them -- an unattributable defect report
    (state/bug-backlog/2026-08-26-sixteen-hundred-warm-misses-in-thirteen-
    seconds.yaml). Both values are already in hand here: `os` is imported
    inside this function rather than at module scope, matching this
    module's import budget (`is_warm_enabled`'s own note on why there is no
    top-level `import os`), and the cost lands only on a path that was
    already about to import `telemetry`."""
    try:
        import os

        from coordinator_core.warm.telemetry import record_client_cold_fallback

        record_client_cold_fallback(
            engine_root=_engine_clone_root(),
            op=op,
            pid=os.getpid(),
            reason=_cold_bucket_for_row(),
        )
    except Exception:  # noqa: BLE001 -- Backstop 2, see docstring
        return


def _try_warm_dispatch_inner(
    msg: dict, read_deadline_secs: Optional[float] = None, hook_path: bool = False
) -> Optional[dict]:
    global _foreign_root_reason, _last_cold_bucket

    _foreign_root_reason = None
    # AC3: a per-call classification, reset every call -- never a permanent,
    # first-wins value like `_cold_reason`. Left `None` if this call raises
    # before reaching any of the return sites below (`_cold_bucket_for_row()`
    # falls back to `_cold_reason` in that case).
    _last_cold_bucket = None

    if not is_warm_enabled():
        _last_cold_bucket = COLD_BUCKET_SPAWN_TRIGGERING_MISS
        return None

    # Test traffic -- pytest itself or a CLI subprocess it spawned -- must neither
    # reach nor (via `_spawn_once` below) spawn the box-shared server: a server
    # spawned here keeps the test's env for life. A test-isolated runtime base
    # (a warm-suite test's own server) is exempt.
    if process_is_test_marked() and not os.environ.get("COORDINATOR_WARM_RUNTIME_BASE"):
        _last_cold_bucket = COLD_BUCKET_SPAWN_TRIGGERING_MISS
        return None

    _await_stage_admission(msg, hook_path)

    # P2 (docs/plans/2026-08-19-the-fired-path-reaches-the-engine.md § C3):
    # `engine_token()` was called TWICE per dispatch -- once to build the
    # pipe name, once to stamp the request -- paying `skew.compute_client_token()`
    # (two file stats) a second time for a value that cannot have changed
    # between the two call sites within one preamble invocation. Computed
    # once and reused below.
    token = engine_token()
    if _live_tree_cold and token == "unversioned":
        # Unstamped clone: no server can exist for it and `_spawn_once` is
        # gated off, so everything below (identity, env, pipe open) is wasted.
        _last_cold_bucket = COLD_BUCKET_SPAWN_TRIGGERING_MISS
        return None
    if _cold_direct_while_unhealthy(token, msg):
        _last_cold_bucket = COLD_BUCKET_DRAIN_WINDOW_ZERO_BYTE_CLOSE
        return None
    if _configured_root_is_foreign():
        # Decided before any connect: a foreign server has already executed
        # the op by the time a response could name its root.
        _last_cold_bucket = COLD_BUCKET_FOREIGN_ROOT
        _foreign_root_reason = _describe_foreign_root()
        return None
    pipe = _endpoint_name(token)
    request = {**msg, "_engine_token": token}
    # THE DISPATCH KEY (D1, contract § 1). Minted once per request, here --
    # never at module scope, matching every other per-call seam below (`_caller`,
    # publish-lane, settings-home) -- and sent as the `_dispatch_key`
    # side-channel field `_serve_line` pops before dispatch. The shared minter
    # `dispatch_ack.mint_key` is the only one: its monotonic_ns clock is the one
    # `AckStore.boot_ns`/`low_water_ns` use, and its per-process sequence keeps
    # a coarse clock from repeating a key.
    dispatch_key = dispatch_ack.mint_key()
    request["_dispatch_key"] = dispatch_key
    # Caller-identity seam (module docstring): one top-level `_caller` object, ADDED
    # 2026-08-30 (docs/plans/2026-08-30-every-op-runs-in-the-callers-environment.md
    # § C1b), replacing the bare `_session_id` string this leg used to send. Fields ARE
    # `warm.caller_context.CallerContext`, serialised directly -- `plugin_root`/`cwd`/`pid`
    # resolve via that accessor's own ambient fallback rungs (this call site IS the true
    # caller, with no wire in between, which is the one case those rungs exist for);
    # `session_id` is supplied from THIS process's own resolution (`_caller_session_id()`,
    # cold, in this client's own environment) because `resolve_caller_context` never
    # substitutes an ambient guess for that field. No deprecated `_session_id` alias is
    # kept alive alongside it: door.c and this module publish and install in lockstep
    # (`state/lessons/a-door-fix-is-inert-until-the-installed-exe-images-are-rewritten.md`),
    # so the mixed-version state an alias would defend against does not occur.
    from coordinator_core.warm import caller_context as _caller_context

    caller_sid = _caller_session_id()
    from coordinator_core.subagent_sandbox.plugin_root import resolve_plugin_root as _plugin_root

    caller_payload = {"plugin_root": _plugin_root()}
    if caller_sid:
        caller_payload["session_id"] = caller_sid
    caller = _caller_context.resolve_caller_context(caller_payload)
    request["_caller"] = {
        "plugin_root": caller.plugin_root,
        "cwd": caller.cwd,
        "session_id": caller.session_id,
        "agent_id": caller.agent_id,
        "pid": caller.pid,
    }
    # Settings-home seam, the same shape as `_caller` directly above and stamped for
    # the same reason: the warm server
    # resolved `settings_home()` once, from the environment of whoever SPAWNED it, and is
    # keyed on (user, engine-clone, engine-token) -- never on the settings home. Without
    # this field a caller that set `COORDINATOR_SETTINGS_HOME` is answered against a home
    # it did not name, with no error and no warning, and the settings home is where
    # guard-DISARMING state lives (`bash_guards/_blanket_disarm.py :: marker_path`,
    # `authz/classification.py`, `secrets/`) -- a wrong answer there answers in the
    # direction that disarms. See `warm/settings_home_claim.py` for the full defect and
    # for why absence is not a mismatch: `caller_claim()` returns None unless THIS process
    # explicitly set the variable, so the ordinary no-override invocation stamps nothing
    # and is unchanged byte-for-byte.
    #
    # Imported inside the function on the same import-budget grounds as `_caller`
    # above: this module sits on every invocation's cold-start preamble. The module is
    # stdlib-only and its own `_settings_home` import is deferred behind the
    # variable-is-set check, so an ordinary call pays one `os.environ.get`.
    from coordinator_core.warm import settings_home_claim

    claimed_home = settings_home_claim.caller_claim()
    if claimed_home:
        request[settings_home_claim.SETTINGS_HOME_FIELD] = claimed_home

    # Per-session guard overrides (`env_forwarding.CALLER_PREFIXES`), the same
    # prefix rule both native doors walk their environment for, and for the same
    # reason as every seam above: the server's own values are its spawner's, and
    # it scrubs them at boot. Carried in `_env`, the door's own envelope object,
    # and only when one is set -- an ordinary call is unchanged byte-for-byte.
    # The declared `FORWARDING_SET` names ride the same object, set and non-empty
    # only, exactly as the doors stamp them: without them a CALLER-mode name pops
    # on the server and the op reads the server's cwd/env instead of the caller's.
    from coordinator_core.warm.env_forwarding import FORWARDING_SET, is_caller_prefixed

    overrides = {k: v for k, v in os.environ.items() if v and is_caller_prefixed(k)}
    for entry in FORWARDING_SET:
        value = os.environ.get(entry.name)
        if value:
            overrides[entry.name] = value
    if overrides:
        request["_env"] = overrides

    payload = json.dumps(request, ensure_ascii=False).encode("utf-8") + b"\n"

    # At most 2 attempts: the original open, plus the table's single
    # "BrokenPipeError mid-request -> one re-open" retry. Anything else
    # returns (cold) without looping.
    drained = False
    retokened = False

    def _retoken(current: str):
        """Re-read the engine token; on a flip, rebuild (token, pipe, payload), else None."""
        fresh = engine_token()
        if fresh == current:
            return None
        request["_engine_token"] = fresh
        return (
            fresh,
            _endpoint_name(fresh),
            json.dumps(request, ensure_ascii=False).encode("utf-8") + b"\n",
        )

    def _resend_once() -> Optional[dict]:
        """The one warm-pipe re-send of `_RESTART_RESEND_SAFE` op to the restarted engine under a
        fresh dispatch key; None on any failure, so the indeterminate envelope stands."""
        fresh = engine_token()
        request["_engine_token"] = fresh
        request["_dispatch_key"] = dispatch_ack.mint_key()
        frame = json.dumps(request, ensure_ascii=False).encode("utf-8") + b"\n"
        resend_fh = None
        try:
            resend_fh = _open_pipe_waiting(_endpoint_name(fresh))
            resend_fh.write(frame)
            resend_fh.flush()
            answer = _PendingRead(resend_fh).wait(_mutation_deadline_for(msg.get("method")))
            if answer is _TIMED_OUT or not answer or not answer.strip():
                return None
            reply = json.loads(answer)
        except Exception as exc:  # noqa: BLE001 -- a failed re-send leaves the indeterminate envelope
            print(f"[warm-client] restart re-send failed: {type(exc).__name__}: {exc}", file=sys.stderr)
            return None
        finally:
            if resend_fh is not None:
                try:
                    resend_fh.close()
                except OSError:
                    pass
        if not isinstance(reply, dict) or "jsonrpc" not in reply:
            return None
        reply_error = reply.get("error")
        if isinstance(reply_error, dict) and reply_error.get("code") in (
            ENGINE_SKEW, ENGINE_TOKEN_SKEW, RUNS_COLD, WARM_DISPATCH_INDETERMINATE
        ):
            return None
        resent_stderr = reply.pop("_stderr", None)
        if isinstance(resent_stderr, str) and resent_stderr.strip():
            print(resent_stderr, file=sys.stderr, flush=True)
        _clear_unanswered()
        return reply

    call_started = time.time()
    for attempt in range(2):
        if attempt:
            rebuilt = _retoken(token)
            if rebuilt:
                token, pipe, payload = rebuilt
        try:
            fh = _open_pipe_waiting(pipe)
        except (FileNotFoundError, ConnectionRefusedError) as exc:
            miss: OSError = exc
            # The engine stamp can flip between this call's token read and its open (a publish
            # handover): the pipe named for the old token is gone and the successor serves the new
            # one. One re-resolved open, ahead of the drain wait, reaches it.
            fh = None
            if not retokened and token != "unversioned":
                retokened = True
                rebuilt = _retoken(token)
                if rebuilt:
                    token, pipe, payload = rebuilt
                    try:
                        fh = _open_pipe(pipe)
                    except (FileNotFoundError, ConnectionRefusedError) as again:
                        miss = again
                        fh = None
            if fh is None and isinstance(miss, ForeignPipeOwner):
                _note_foreign_pipe(miss)
                _last_cold_bucket = COLD_BUCKET_SPAWN_TRIGGERING_MISS
                return None
            if fh is None:
                # ECONNREFUSED joins ENOENT because on POSIX the two are one
                # outcome wearing two shapes: "no server". A unix socket's path
                # OUTLIVES the process that bound it, so a hard-killed server
                # leaves a corpse file that exists and refuses -- the same
                # condition a missing named pipe reports as ENOENT on Windows.
                # Reclaiming that corpse is the ELECTION's job under its flock
                # (`election.reclaim_stale_socket`), never this client's: a
                # client that unlinked on refusal would race a peer's live
                # socket. Spawning is the correct and sufficient response, and
                # `should_spawn` still rate-limits it.
                if not drained:
                    drained = True
                    outcome = _drain_publish_hold(hook_path)
                    if outcome is True and attempt == 0:
                        continue
                    if outcome is False:
                        _last_cold_bucket = COLD_BUCKET_SPAWN_TRIGGERING_MISS
                        return None
                _warm_attempt.spawn_wanted = True
                _last_cold_bucket = COLD_BUCKET_SPAWN_TRIGGERING_MISS
                return None
        except PermissionError as exc:
            _record_restricted_token_denial(exc)
            _last_cold_bucket = COLD_BUCKET_SPAWN_TRIGGERING_MISS
            return None
        except TimeoutError:
            # `CONNECT_DEADLINE_SECS` expired -- the POSIX counterpart of
            # ERROR_PIPE_BUSY below. A listening socket accepts immediately,
            # so this is a full backlog: server up, contended. Go cold,
            # never spawn (spawning here is the storm the table forbids).
            # Raised by `settimeout`, which sets NO errno, so it cannot be
            # classified by the `exc.errno` tests below.
            _note_unanswered(token, call_started)
            _last_cold_bucket = COLD_BUCKET_SPAWN_TRIGGERING_MISS
            return None
        except OSError as exc:
            if getattr(exc, "winerror", None) == ERROR_PIPE_BUSY:
                # Busy after the bounded wait: a contended server, not evidence of a hung one, so it
                # never counts toward UNANSWERED_RESTART_K.
                _last_cold_bucket = COLD_BUCKET_SPAWN_TRIGGERING_MISS
                return None
            if exc.errno in _CONTENDED_ERRNOS:
                _note_unanswered(token, call_started)
                # The same contended-server outcome reached without the
                # deadline firing: a non-blocking-ish refusal from the
                # accept queue (EAGAIN), or a connection the kernel set up
                # and then dropped for backlog pressure (ECONNABORTED,
                # ECONNRESET). Cold, never spawn -- same row as the two
                # branches above.
                _last_cold_bucket = COLD_BUCKET_SPAWN_TRIGGERING_MISS
                return None
            if exc.errno == errno.EINVAL:
                # A second, distinct contended-pipe outcome -- see the
                # module docstring's anti-storm table row for this branch
                # (problem 4 of the 2026-08-19 concurrency problem set).
                # Never a named winerror==231 case (that branch above would
                # already have caught it), but empirically just as much
                # "server up, contended" as ERROR_PIPE_BUSY is (so, like it, never
                # counted toward UNANSWERED_RESTART_K) -- go cold,
                # never spawn, and never fall through to Backstop 2's
                # generic stderr write for a classified outcome.
                _last_cold_bucket = COLD_BUCKET_SPAWN_TRIGGERING_MISS
                return None
            raise

        # THE INVARIANT THIS BLOCK EXISTS TO HOLD: once a MUTATING request has
        # been DELIVERED, this client never re-sends it and never goes cold.
        # Every "go cold" exit below re-runs the op in a fresh cold spawn, and
        # every `continue` re-sends it -- both of which are correct only while
        # the server cannot have executed the request. After a successful
        # flush that is no longer true, and treating it as true is the
        # 2026-08-19 defect: a `git commit` outran the 2s liveness deadline,
        # the client went cold, the cold engine committed nothing (the paths
        # were already committed by the warm server, still finishing), and the
        # operator was told "no commit landed" about a commit that exists --
        # under a DIFFERENT Commit-Token, because the second execution minted
        # its own. Evidence: peer session 30008a4b, e527554b8/b330d767d.
        #
        # `delivered` is set only after `flush()` returns: a write that fails
        # part-way leaves a partial frame, which the server cannot parse as a
        # request and therefore never dispatches -- safe to re-open.
        delivered = False
        try:
            fh.write(payload)
            fh.flush()
            delivered = True
            delivered_at = time.monotonic()
            pending = _PendingRead(fh)
            liveness_secs = READ_DEADLINE_SECS
            if read_deadline_secs is not None:
                liveness_secs = max(0.0, min(READ_DEADLINE_SECS, read_deadline_secs))
            ml_secs = _machine_local_read_deadline(msg)
            if ml_secs is not None:
                line = pending.wait(ml_secs)
                if line is _TIMED_OUT:
                    _note_unanswered(token, call_started)
                    return _machine_local_timeout_response(msg, ml_secs)
            else:
                line = pending.wait(liveness_secs)
            if line is _TIMED_OUT:
                # The liveness probe expired. For a compute-only op that is the
                # table's own "wedged server -> go cold" row, unchanged. For a
                # mutation it asks the wrong question: the server is not wedged,
                # it is WORKING. Keep waiting on the SAME read (never a second
                # request) up to the mutation's own deadline.
                if not _op_may_mutate(_classified_op_name(msg)):
                    _note_unanswered(token, call_started)
                    _last_cold_bucket = COLD_BUCKET_DRAIN_WINDOW_ZERO_BYTE_CLOSE
                    return None
                mutation_deadline = _mutation_deadline_for(msg.get("method"))
                line = pending.wait(max(0.0, mutation_deadline - liveness_secs))
                if line is _TIMED_OUT:
                    restart_note = _note_unanswered(token, call_started)
                    if _frame_is_replay_safe(msg):
                        _last_cold_bucket = COLD_BUCKET_MUTATION_DEADLINE_COLD_REPLAY
                        _params = msg.get("params")
                        _label = (
                            f"{_params['entrypoint']} {_params['argv'][0]}"
                            if _replay_op_name(msg) not in _COLD_REPLAY_SAFE
                            else _replay_op_name(msg)
                        )
                        print(
                            f"[warm-client] {_label} got no warm response within "
                            f"{mutation_deadline}s; re-running cold once (replay-safe op)",
                            file=sys.stderr,
                        )
                        return None
                    return _reconcile_or_indeterminate(
                        msg,
                        f"no response within {mutation_deadline}s" + (f"; {restart_note}" if restart_note else ""),
                        dispatch_key,
                        pipe,
                        token,
                        waited_secs=time.monotonic() - delivered_at,
                        resend=_resend_once,
                    )
                if not line or not line.strip():
                    # Held past the probe, then closed silently: engaged, not
                    # unserviced -- see the zero-byte branch below. -> warm-pool P0 (e).
                    return _reconcile_or_indeterminate(
                        msg,
                        "closed without a response after delivery",
                        dispatch_key,
                        pipe,
                        token,
                        waited_secs=time.monotonic() - delivered_at,
                        resend=_resend_once,
                    )
        except BrokenPipeError:
            if delivered and _op_may_mutate(_classified_op_name(msg)):
                return _reconcile_or_indeterminate(
                    msg,
                    "pipe broke after delivery",
                    dispatch_key,
                    pipe,
                    token,
                    waited_secs=time.monotonic() - delivered_at,
                    resend=_resend_once,
                )
            if attempt == 0:
                continue  # the table's one re-open
            _last_cold_bucket = COLD_BUCKET_DRAIN_WINDOW_ZERO_BYTE_CLOSE
            return None
        finally:
            try:
                fh.close()
            except OSError:
                pass

        # From here on the server ANSWERED -- bytes came back -- but the answer
        # is unusable. Bytes back means it read and dispatched the request, so
        # for a mutation the work may well have been performed and re-running
        # it cold could double-execute. These collapse onto the honest refusal.
        # The zero-byte case is deliberately NOT one of them; see its own
        # branch below for the evidence that separates them.
        def _cold_or_indeterminate(detail: str) -> Optional[dict]:
            global _last_cold_bucket
            if _op_may_mutate(_classified_op_name(msg)):
                return _reconcile_or_indeterminate(msg, detail, dispatch_key, pipe, token, resend=_resend_once)
            _last_cold_bucket = COLD_BUCKET_DRAIN_WINDOW_ZERO_BYTE_CLOSE
            return None

        if not line or not line.strip():
            # EOF with NOT ONE BYTE back. This is the one post-delivery shape
            # that goes cold even for a mutation, and the distinction is
            # evidence, not convenience: every other shape here has the server
            # demonstrably ENGAGED with this request (it answered slowly, or it
            # answered with something), whereas a zero-byte close is what a
            # server that never serviced the connection at all looks like.
            # That is the common case on this box, not a corner: the warm
            # server keeps a single pending listener
            # (docs/problems/2026-08-19-the-warm-engine-serves-one-caller-at-a-
            # t.md), so under the stated load norm a connection routinely dies
            # unserviced. `flush()` returning proves the bytes left THIS
            # process into the pipe buffer -- it never proved the server read
            # them, and treating it as proof is what made a large-pathspec
            # commit fail outright here instead of taking the cold path it has
            # always taken (caught by
            # `test_large_pathspec_round_trips_end_to_end`).
            #
            # Never-worse check, which is what settles it: a server that read,
            # dispatched, and died before answering ALSO produces this shape,
            # and for that one going cold can double-execute. But that was
            # equally true before this change -- cold is what it already did --
            # so this branch is the pre-existing behaviour preserved, not a
            # hole this change opens. The defect this change exists to close
            # (a WORKING server outrunning a 2s liveness probe) lands on the
            # deadline branch above, which stays strict.
            #
            # An op whose engine token moved while it was in flight reached the
            # generation that was draining; the successor answers under the new token, so it is
            # re-sent once there, ahead of the cold fallback.
            # A mutation is re-sent too: this shape already went cold for it, which double-executes
            # exactly as a re-send would, and the new token's successor answers where cold spawns.
            if attempt == 0 and engine_token() != token:
                continue
            _last_cold_bucket = COLD_BUCKET_DRAIN_WINDOW_ZERO_BYTE_CLOSE
            return None

        try:
            response = json.loads(line)
        except json.JSONDecodeError:
            return _cold_or_indeterminate("malformed response frame")
        if not isinstance(response, dict) or "jsonrpc" not in response:
            return _cold_or_indeterminate("response is not a JSON-RPC envelope")

        # An answer of any shape ends the unanswered run.
        _clear_unanswered()

        # Re-emit the op's diagnostics on THIS process's stderr, which is where
        # a cold spawn would have put them and therefore the only stream the
        # caller reads. Popped, not passed through: nothing downstream may see
        # a response shape that differs between warm and cold. See
        # `warm.entry_seam`'s DIAGNOSTIC-axis note.
        op_stderr = response.pop("_stderr", None)
        if isinstance(op_stderr, str) and op_stderr.strip():
            print(op_stderr, file=sys.stderr, flush=True)

        error = response.get("error")
        if isinstance(error, dict) and error.get("code") in (ENGINE_SKEW, ENGINE_TOKEN_SKEW):
            # The ONE post-delivery cold fallback that stays safe for a
            # mutation, and it is safe by the server's own construction, not by
            # assumption: `server.py::_serve_one` performs its skew check and
            # returns BEFORE it calls `dispatch(msg)`. A skewed server has
            # provably not executed the op, so re-running it cold cannot
            # duplicate anything. When the token moved while the request was in flight, the
            # refusing server is the generation a publish handover just retired: the successor
            # serves the new token, so the request is re-sent there once, ahead of the cold spawn.
            if attempt == 0 and engine_token() != token:
                continue
            _last_cold_bucket = COLD_BUCKET_SPAWN_TRIGGERING_MISS
            return None
        if isinstance(error, dict) and error.get("code") == RUNS_COLD:
            # The server is alive, so this is no miss and starts none.
            _last_cold_bucket = COLD_BUCKET_SERVER_ASKED
            return None
        return _with_reconcile_poll(response, dispatch_key)

    _last_cold_bucket = COLD_BUCKET_DRAIN_WINDOW_ZERO_BYTE_CLOSE
    return None


# ---------------------------------------------------------------------------
# AC3: a stdlib-only, `-S -E`-runnable CLI fast path.
#
# Everything above this line is `try_warm_dispatch` -- the in-process API
# `invoke/__main__.py` and `scripts/setup.py` call today, imported as
# `coordinator_core.warm.client`. That import path pays whatever
# `sys.path`/`site` machinery got this process to `coordinator_core` in the
# first place; it is not itself `-S -E`-runnable, because `-S -E` skips site
# initialization and this file's own directory is not the repo root, so
# `import coordinator_core...` cannot resolve under those flags.
#
# `_cli_main` below is the OTHER shape AC3 asks for: this file run DIRECTLY
# (`python -S -E coordinator_core/warm/client.py '<json-request>'`), never
# `import`ed as part of `coordinator_core`. Executing a `.py` file as a
# script does not import its parent packages -- only an explicit
# `import coordinator_core....` statement would, and this section is
# deliberately written to never issue one. Every name `_cli_main` needs
# (pipe name, warm-enabled check, engine token) is a small, INLINED
# duplicate of the equivalent logic in `election.py` / `settings.py` /
# `skew.py`, not a call into them -- that duplication is the point: it is
# what makes `python -S -E client.py` avoid `coordinator_core`'s own
# `__init__.py` chain (and, transitively, `machine_resolver`'s
# `_settings_home` import) entirely, at the cost of tracking those three
# modules by hand if their logic changes.
#
# NEGATIVE SPEC -- this fast path only honors the `COORDINATOR_WARM` env-var
# rung of `settings.is_warm_enabled`'s three-rung precedence (module
# docstring, rung 1), not the `engine.warm.enabled` machine-local TOML
# registry rung (rung 2): reading that registry without importing
# `coordinator_core.machine_resolver` would mean re-deriving
# `registry_dir()`'s settings-home resolution ladder by hand, in a form that
# silently drifts from the real one the next time that ladder changes. A
# machine that opted into warmth ONLY via the registry key (no
# `COORDINATOR_WARM` env var set) is UNROUTED by this fast path and falls to
# `False` -- i.e. this path degrades to "warmth disabled", never to a wrong
# answer, matching `is_warm_enabled()`'s own unset-default. Not general
# routing (that is C4's job for the fired path); this is the CLI-scoped
# artifact AC3 asks for.
#
# Never called from `try_warm_dispatch` or `_try_warm_dispatch_inner` above,
# and nothing above this line calls into it -- the two paths are siblings,
# not layers.
# ---------------------------------------------------------------------------

CLI_TRUTHY = frozenset({"1", "true", "yes", "on"})
CLI_FALSY = frozenset({"0", "false", "no", "off"})


def _cli_is_warm_enabled() -> bool:
    """`COORDINATOR_WARM`-only re-derivation of `settings.is_warm_enabled`'s
    rung 1 -- see this section's own negative-spec above for why rung 2 (the
    TOML registry) is deliberately not consulted here."""
    import os

    value = os.environ.get("COORDINATOR_WARM", "").strip().lower()
    return value in CLI_TRUTHY


def _cli_user_sid() -> str:
    """Re-derivation of `election.current_user_sid()`, stdlib `ctypes` only
    -- see `election.py` for the annotated original this mirrors."""
    import ctypes
    from ctypes import wintypes

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    token_query = 0x0008
    token_user = 1

    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.GetCurrentProcess.argtypes = []
    advapi32.OpenProcessToken.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
    ]
    advapi32.OpenProcessToken.restype = wintypes.BOOL
    advapi32.ConvertSidToStringSidW.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.LPWSTR),
    ]
    advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL

    htoken = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(
        kernel32.GetCurrentProcess(), token_query, ctypes.byref(htoken)
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        size = wintypes.DWORD(0)
        advapi32.GetTokenInformation(htoken, token_user, None, 0, ctypes.byref(size))
        buf = ctypes.create_string_buffer(size.value)
        if not advapi32.GetTokenInformation(
            htoken, token_user, buf, size.value, ctypes.byref(size)
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        sid_ptr = ctypes.cast(buf, ctypes.POINTER(ctypes.c_void_p))[0]
        str_sid = wintypes.LPWSTR()
        if not advapi32.ConvertSidToStringSidW(sid_ptr, ctypes.byref(str_sid)):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            return str_sid.value
        finally:
            kernel32.LocalFree(str_sid)
    finally:
        kernel32.CloseHandle(htoken)


def _cli_installed_record() -> "Path | None":
    """The installed door's owner-SID record under the home `_settings_home.settings_home()` picks;
    None where that raises ValueError. Strips nothing. Mirrored in both session bridges."""
    try:
        claude_home = os.environ.get("CLAUDE_HOME", "")
        if claude_home:
            trimmed = claude_home.rstrip("/\\")
            leaf = trimmed[max(trimmed.rfind("/"), trimmed.rfind("\\")) + 1:]
            refused = leaf.casefold() == ".claude" or not Path(claude_home).root
            base = None if refused else Path(claude_home)
        else:
            base = Path.home()
        override = os.environ.get("COORDINATOR_SETTINGS_HOME", "")
        if override:
            home = Path(override)
            if not home.root:
                return None
            if base is not None:
                legacy = base / ".coordinator-claude-settings"
                stale = os.path.normcase(os.path.normpath(override)) == os.path.normcase(os.path.normpath(str(legacy)))
                if stale and (base / ".agent-coordinator-settings").exists():
                    home = base / ".agent-coordinator-settings"
        elif base is None:
            return None
        else:
            home = base / ".agent-coordinator-settings"
            if not home.exists() and (base / ".coordinator-claude-settings").exists():
                home = base / ".coordinator-claude-settings"
    except (OSError, ValueError, RuntimeError):
        return None
    return home / "bin" / "door.owner-sid.txt"


def _cli_beside_program_record() -> "Path | None":
    """Mirrors `election.beside_program_owner_sid_record_path`."""
    program = getattr(sys.modules.get("__main__"), "__file__", None)
    if not program:
        return None
    home = Path(os.path.abspath(program)).parent.parent
    if home.name.lower() not in (".agent-coordinator-settings", ".coordinator-claude-settings"):
        return None
    return home / "bin" / "door.owner-sid.txt"


def _cli_owner_sid(repo_root) -> str:
    """Re-derivation of `election.engine_owner_sid(repo_root)`: the first well-formed
    owner-SID record among the installed door's (settings-home `bin/`), the one of the
    settings home this program is installed in and that checkout's, else the caller's own SID. Stdlib only (no `re`) -- this path
    runs under `python -S -E`."""
    records = (
        _cli_installed_record(),
        _cli_beside_program_record(),
        Path(repo_root) / "coordinator_core" / "warm" / "door" / "door.owner-sid.txt",
    )
    for record in records:
        if record is None:
            continue
        try:
            with open(record, "rb") as fh:
                raw = fh.read(4097)
        except OSError:
            continue
        text = raw.rstrip(b" \t\r\n")
        if (
            len(raw) <= 4096
            and 4 < len(text) < 256
            and text.startswith(b"S-1-")
            and not text[4:].strip(b"0123456789-")
        ):
            return text.decode("ascii")
    return _cli_user_sid()


def _cli_engine_token(repo_root) -> str:
    """Re-derivation of `skew.compute_client_token`'s LIVE-WORKING-TREE
    branch only (stat pair of `.git/HEAD` and the ref it names) -- the
    PUBLISHED-tree `_engine_stamp` branch is not duplicated here because
    reading it needs no more than a `read_bytes()`, so this fast path reads
    it the same way `skew.py` does, inline, rather than skip it."""
    import hashlib

    root = Path(repo_root)
    stamp = root / "coordinator_core" / "_engine_stamp"
    try:
        stamp_bytes = stamp.read_bytes()
    except OSError:
        stamp_bytes = None
    if stamp_bytes is not None:
        return hashlib.sha1(b"engine-stamp:" + stamp_bytes).hexdigest()[:16]

    git_dir = root / ".git"

    def _stat_pair(p: Path):
        try:
            st = p.stat()
            return (st.st_mtime_ns, st.st_size)
        except OSError:
            return (0, 0)

    head = git_dir / "HEAD"
    ref_path = None
    try:
        content = head.read_text(encoding="utf-8").strip()
        if content.startswith("ref:"):
            ref_path = git_dir / content[len("ref:"):].strip()
    except OSError:
        pass
    signal = (_stat_pair(head), _stat_pair(ref_path) if ref_path is not None else (0, 0))
    return hashlib.sha1(repr(signal).encode("utf-8")).hexdigest()[:16]


def _cli_pipe_name(repo_root) -> str:
    """Re-derivation of `election.pipe_name` -- see that function's own
    docstring for the pipe-name shape this reproduces."""
    import hashlib

    clone_hash = hashlib.sha1(str(Path(repo_root).resolve()).encode("utf-8")).hexdigest()[:16]
    sid = _cli_owner_sid(repo_root)
    token = _cli_engine_token(repo_root)
    return f"\\\\.\\pipe\\coordinator-core.{sid}.{clone_hash}.{token}"


def _cli_main(argv) -> int:
    """Entry point when this file is run directly (`python -S -E
    coordinator_core/warm/client.py '<json-request>'`). Reads the JSON-RPC
    request from argv[0] (or stdin if argv is empty), attempts ONE pipe
    round trip with no retry and no server-spawn (this fast path never
    spawns -- see the module docstring's anti-storm table; a
    `FileNotFoundError` here is simply "no warm server", printed as `null`),
    and prints the response (or `null` on any non-response outcome) as
    compact JSON to stdout. Never raises: any unanticipated exception is
    caught, `null` is printed, and 0 is still returned -- this fast path
    exists to be cheap, not to replace `try_warm_dispatch`'s full anti-storm
    and fail-open discipline, which stays the in-process API's job."""
    try:
        raw = argv[0] if argv else sys.stdin.buffer.read().decode("utf-8")
        msg = json.loads(raw)

        if not _cli_is_warm_enabled():
            print("null")
            return 0

        repo_root = _engine_clone_root()
        pipe = _cli_pipe_name(repo_root)
        payload = json.dumps(msg, ensure_ascii=False).encode("utf-8") + b"\n"

        try:
            fh = _open_owned_pipe(pipe)
        except OSError:
            print("null")
            return 0
        try:
            fh.write(payload)
            fh.flush()
            line = fh.readline()
        finally:
            try:
                fh.close()
            except OSError:
                pass

        if not line or not line.strip():
            print("null")
            return 0
        try:
            response = json.loads(line)
        except json.JSONDecodeError:
            print("null")
            return 0
        print(json.dumps(response, ensure_ascii=False))
        return 0
    except Exception:  # noqa: BLE001 -- never fail the caller, see docstring
        print("null")
        return 0


if __name__ == "__main__":
    raise SystemExit(_cli_main(sys.argv[1:]))
