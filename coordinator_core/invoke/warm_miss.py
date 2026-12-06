"""
coordinator_core.invoke.warm_miss -- the one warm-miss policy for the op/CLI door.

Purpose: after `try_warm_dispatch` returns None, `settle_warm_miss` waits once,
bounded, for the respawned warm server, and otherwise announces the cold run on
stderr. Only the cold `_dispatch_argv_body` calls it; cc_invoke's stamped
in-process rung serves the op itself, so neither the wait nor the cold notice
applies there.

Import safety: module-level imports are stdlib only; every coordinator_core
import is deferred into the function that needs it.
"""

from __future__ import annotations

import contextlib
import contextvars
import os
import sys
from typing import Iterator, Optional, Tuple

#: How long `_wait_for_warm_boot` may wait for a just-spawned warm server to
#: start answering, in seconds. `COORDINATOR_WARM_BOOT_WAIT_SECS` overrides it;
#: `0` disables the wait entirely (miss -> immediate refusal).
#:
#: SIZED FROM THE MEASURED BOOT, NOT A GUESS. `server-boot.jsonl`, 49 boots to
#: 2026-09-21: spawn-to-ready median 0.47s, p90 0.78s, max 1.04s. 2s is twice
#: the worst boot on record. A wait longer than that is not waiting on a boot:
#: `client-boot-wait.jsonl` showed the retired 15s bound serving 15 of 249 waits
#: inside 2s and nearly all the rest never or at ~30s -- a server already up
#: and not answering, which no boot wait can fix and a long one only hides.
#: If boots slow past this bound, that is the defect to find; do not widen it.
#:
#: NEVER REACHABLE FROM A HOOK. This wait is for the op/CLI door, where a
#: caller is already waiting on a result. `_warm_boot_wait_deadline` returns 0
#: on a hook entry (`is_hook_entry`) by construction, env or no env: hooks fire
#: on the session and commit hot path where blocking is never acceptable.
#: -> state/bug-backlog/2026-08-26-sixteen-hundred-warm-misses-in-thirteen-seconds.yaml
WARM_BOOT_WAIT_SECS = 2.0

#: First poll interval, and the cap it backs off to. Fast at the start because
#: the case this exists for is a server that is nearly up; capped at a second
#: because a tighter tail buys nothing and every poll is a pipe open. Polling
#: cannot storm the spawn path: `warm.client._spawn_once` is one-per-process
#: (`_spawned_this_process`) and cross-process debounced by
#: `breadcrumb.should_spawn`, so every poll after the first re-uses the spawn
#: already in flight rather than triggering another.
#:
#: That claim is about SPAWNS and answers only the spawn question. It says
#: nothing about MISSES, which are recorded per poll and per process -- and a
#: burst of them is a real observed shape on this box, not a hypothetical
#: (see `WARM_BOOT_WAIT_SECS` above). Do not read it as covering both.
_BOOT_POLL_MIN_SECS = 0.1
_BOOT_POLL_MAX_SECS = 1.0
_BOOT_POLL_GROWTH = 1.6


_HOOK_METHOD_PREFIX = "hooks."
_STDIN_MODE_ENV = "COORDINATOR_DOOR_STDIN_MODE"


def is_hook_entry(method: Optional[str] = None) -> bool:
    """True on the hook/cold-guard entry: a `hooks.*` method, or a process the
    door declared hook mode (`COORDINATOR_DOOR_STDIN_MODE=hook`). Keyed here so
    the zero wait never depends on the door exporting a knob."""
    if isinstance(method, str) and method.startswith(_HOOK_METHOD_PREFIX):
        return True
    return os.environ.get(_STDIN_MODE_ENV, "").strip() == "hook"


def _warm_boot_wait_deadline(method: Optional[str] = None) -> float:
    """The configured bound, in seconds. Unset -> `WARM_BOOT_WAIT_SECS`;
    unparseable or negative -> the same default, since a malformed knob must
    not silently turn the wait off -- that is what an explicit `0` is for.
    A hook entry (`is_hook_entry`) is always 0, whatever the env says: the cold
    guard returns its verdict at once and never sleeps on a respawn."""
    if is_hook_entry(method):
        return 0.0
    raw = os.environ.get("COORDINATOR_WARM_BOOT_WAIT_SECS")
    if raw is None or raw.strip() == "":
        return WARM_BOOT_WAIT_SECS
    try:
        value = float(raw)
    except ValueError:
        return WARM_BOOT_WAIT_SECS
    if value < 0:
        return WARM_BOOT_WAIT_SECS
    return value


def _warm_miss_wait_secs() -> float:
    """The most a warm miss spends before the op's own read begins: the missed
    attempt's liveness read (a zero-byte close or a compute-only probe expiry
    inside it goes on to the boot wait), then the boot wait. 0 when the wait is
    off, since a miss then fails at once and the first read was the only one.
    Connect deadlines (0.25s each) ride the caller's start margin."""
    boot = _warm_boot_wait_deadline()
    if boot <= 0:
        return 0.0
    from coordinator_core.warm.client import READ_DEADLINE_SECS

    return READ_DEADLINE_SECS + boot


def _wait_for_warm_boot(msg: dict) -> Tuple[Optional[dict], float]:
    """Poll `try_warm_dispatch` until a warm server serves `msg` or the bound
    expires. Returns `(response, waited_secs)`; `response` is None when nothing
    served the call before the deadline.

    THIS IS THE OP/CLI DOOR, NOT THE HOOK FAST PATH. `warm/client.py`'s
    negative-spec forbids a poll loop inside that module by contract -- it is
    imported on hook paths where blocking is never acceptable, and the value of
    its cold-signal return is that it is bounded by a single round trip. This
    function is the other side of that line: a human or a script invoked one op
    and is already waiting on its result, so waiting a bounded moment for the
    server that op needs beats handing back a refusal for a fault that is
    already healing. Before this existed, the retry interval was supplied by an
    operator guessing, and the guess was unbounded (four sessions lost an
    evening's memo traffic to it, 2026-08-25/26).

    WHY THIS IS NOT BACKSTOP 2. What the PM retired (2026-08-21) was a SILENT
    degrade to a full cold spawn on every miss. This waits for the WARM server,
    announces itself on stderr before it waits, and waits once; when the bound
    expires the caller runs cold LOUDLY (2026-09-21 ruling: an unreachable
    engine passes loudly, never denies).

    Aborts early on a PERMANENT reason established mid-wait
    (`last_cold_reason`): those recur identically on every poll, so waiting the
    deadline out would burn the bound to reach a conclusion already in hand.

    THE BOUND COVERS EACH ATTEMPT'S READ, NOT ONLY WHETHER ONE STARTS. Every
    poll passes what is left of `deadline_secs` down as its read deadline, so
    the wait cannot outrun its own bound by an attempt's blocking read (a
    retired shape: the 15s bound served at a median 30.11s, 2026-09-20). A
    MUTATING op is never the poll: a delivered mutation's read cannot be cut
    short without minting an indeterminate for an op that may merely be slow
    (`try_warm_dispatch`'s negative-spec). It polls with compute-only `ping`,
    and the mutation is dispatched once, after the server answers, on its own
    transport deadline -- outside this bound and outside `waited`.
    -> state/bug-backlog/2026-09-20-the-warm-pool-re-enters-the-engine-by-cold-subprocess.yaml (d)

    Negative-spec:
        - Does NOT retry a served error envelope. Anything well-formed coming
          back is the server answering, which is the condition this waits for.
        - Does NOT print an ETA or a countdown. Boot time is load-dependent,
          and an interval an operator can satisfy is one they will draw a wrong
          conclusion from.
    """
    import time as _time

    from coordinator_core.warm.client import (
        _op_may_mutate,
        last_cold_reason,
        try_warm_dispatch,
    )

    deadline_secs = _warm_boot_wait_deadline(msg.get("method"))
    if deadline_secs <= 0:
        return None, 0.0

    started = _time.monotonic()
    print(
        f"[warm-client] no warm engine answered {msg.get('method')}; one was started and this call "
        f"is waiting up to {deadline_secs:g}s for it. If none answers, the call runs here, slower.",
        file=sys.stderr,
    )
    sys.stderr.flush()

    mutating = _op_may_mutate(msg.get("method"))
    probe = (
        {"jsonrpc": "2.0", "id": msg.get("id"), "method": "ping", "params": {}}
        if mutating
        else msg
    )
    interval = _BOOT_POLL_MIN_SECS
    response = None
    while True:
        _time.sleep(max(0.0, min(interval, deadline_secs - (_time.monotonic() - started))))
        remaining = deadline_secs - (_time.monotonic() - started)
        if remaining <= 0:
            break
        response = try_warm_dispatch(probe, read_deadline_secs=remaining)
        if response is not None:
            break
        if last_cold_reason():
            break
        interval = min(interval * _BOOT_POLL_GROWTH, _BOOT_POLL_MAX_SECS)

    waited = _time.monotonic() - started
    try:
        from coordinator_core.warm.telemetry import record_client_boot_wait

        record_client_boot_wait(
            waited_secs=waited,
            served=response is not None,
            deadline_secs=deadline_secs,
        )
    except Exception:  # noqa: BLE001 -- an instrument may not be why an op fails
        pass
    if mutating and response is not None:
        response = try_warm_dispatch(msg)
    return response, waited


#: True while the caller will serve a miss in its own interpreter (cc_invoke
#: rung 3). The miss is then not a cold spawn, so the cold-spawn wording
#: would be false; a path=in-process notice replaces it. A context flag, not a parameter, so callers that patch
#: `settle_warm_miss` with a one-argument stand-in keep working.
_serving_in_process: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "warm_miss_serving_in_process", default=False
)


@contextlib.contextmanager
def serving_in_process() -> Iterator[None]:
    """Scope in which `settle_warm_miss` words a miss as an in-process serve."""
    token = _serving_in_process.set(True)
    try:
        yield
    finally:
        _serving_in_process.reset(token)


_COLD_BY_DESIGN_MARKER = "carries no engine build stamp"
_BOOT_DEATH_PREFIX = "warm server died at boot"
_STILL_RUNS_EFFECT = "The work still runs here, slower."


def _boot_death_where_to_look(reason: str) -> Optional[str]:
    """The record, stderr capture and next-respawn tail of a boot-death reason, else None."""
    _, sep, tail = reason.partition("); ")
    return f"The warm server died at boot: {tail}." if sep and tail else None


def _cold_notice(op: object, reason: str, *, extra: Optional[str] = None) -> str:
    """One stderr warning for a cold run that still serves the op; the raw reason goes to the log."""
    from coordinator_core import engine_failure

    lines = engine_failure.message(
        str(op), reason, effect=_STILL_RUNS_EFFECT, cause=engine_failure.RAN_SLOWER
    ).split("\n")
    if extra:
        lines.insert(1, extra)
    return "[warm-client] " + "\n".join(lines)


def _plain_notice(
    op: object, headline: str, effect: str, action: str, *, log_reason: Optional[str]
) -> str:
    """A by-design or in-process line in the same four parts; logs `log_reason` when given."""
    from coordinator_core import engine_failure

    lines = [f"{engine_failure.MARKER} {headline}.", effect, action]
    if log_reason is not None and engine_failure.write_log(
        str(op), engine_failure.RAN_SLOWER, log_reason
    ):
        lines.append(f"Detail: {engine_failure.LOG_NAME}")
    return "[warm-client] " + "\n".join(lines)


def settle_warm_miss(msg: dict) -> Optional[dict]:
    """Handle a warm miss for `msg`: wait once, bounded, then pass loudly.

    Call only after `try_warm_dispatch(msg)` returned None. Returns the warm
    server's response if one came up inside the bound, else None, meaning the
    caller runs the op cold. Returns None silently when
    `ipc.is_unstamped_dispatch_allowed()` (that caller asked for cold). A
    permanent `last_cold_reason` skips the wait. A configured root naming another
    engine skips it too and prints that reason instead. On None otherwise, prints
    one stderr notice (what ran slower, why, the effect, the log) once.

    `None` from `try_warm_dispatch` is never a delivered mutation (a delivered
    but unanswered mutation returns the -32004 indeterminate envelope), so
    running cold after this cannot execute an op twice.
    -> coordinator/docs/wiki/coordinator-tripwires/an-unreachable-engine-passes-loudly-never-denies.md (coordinator-content-repo)
    """
    from coordinator_core.ipc import is_unstamped_dispatch_allowed

    if is_unstamped_dispatch_allowed():
        return None

    from coordinator_core.warm.client import last_cold_reason, last_foreign_root_reason

    foreign = last_foreign_root_reason()
    if foreign:
        print(
            _cold_notice(
                msg.get("method"),
                foreign,
                extra="The configured engine root names another engine than this tree's.",
            ),
            file=sys.stderr,
        )
        sys.stderr.flush()
        return None

    reason = last_cold_reason()
    waited = 0.0
    response: Optional[dict] = None
    if not reason:
        response, waited = _wait_for_warm_boot(msg)
        reason = last_cold_reason()
    if response is None:
        why = reason or (
            f"no warm server answered within {waited:.1f}s of a respawn"
            if waited > 0
            else "no warm server answered, and a hook entry never waits "
            "on the respawn"
            if is_hook_entry(msg.get("method"))
            else "no warm server answered, and the boot wait is off "
            "in this process"
        )
        op = msg.get("method")
        if _serving_in_process.get():
            print(
                _plain_notice(
                    op,
                    f"{op} path=in-process because no warm engine answered",
                    "The work runs in this process, slower than a warm engine.",
                    "No action needed; if it repeats, restart the warm engine.",
                    log_reason=why,
                ),
                file=sys.stderr,
            )
        elif _COLD_BY_DESIGN_MARKER in why:
            print(
                _plain_notice(
                    op,
                    f"{op} runs here, not in a warm engine, because this tree carries no engine build stamp",
                    "The work still runs here, slower.",
                    "No action needed; an unstamped tree is cold by design.",
                    log_reason=None,
                ),
                file=sys.stderr,
            )
        elif why.startswith(_BOOT_DEATH_PREFIX):
            print(_cold_notice(op, why, extra=_boot_death_where_to_look(why)), file=sys.stderr)
        else:
            print(_cold_notice(op, why), file=sys.stderr)
        sys.stderr.flush()
    return response
