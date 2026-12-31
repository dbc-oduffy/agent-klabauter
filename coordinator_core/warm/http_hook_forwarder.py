"""
coordinator_core.warm.http_hook_forwarder -- the fixed-port front door Claude Code's `type: "http"`
hook registration dials, forwarding each POST to whatever ephemeral port the engine's own
`port=0` warm-http listener currently publishes.

WHY THIS EXISTS. A static `hooks.json` `type: "http"` entry can only carry a URL known before
session boot, but the engine's real listener binds `port=0` on purpose -- two engines on one box
must not collide on a hardcoded number (`coordinator_core/warm/http_listener.py:187`). This
module is the stable, fixed-port thing the harness actually dials; it moves bytes and resolves a
port, nothing more.
`docs/plans/2026-08-25-route-the-bash-guard-onto-the-native-htt.md`'s "mechanism question"
section names this shape 3, selected over a boot-time registration rewrite (shape 2, refused --
reinstates the class `fail_open_launcher.py` exists to prevent) and a bare fixed engine port
(shape 1, discards `port=0`'s anti-collision rationale wholesale).

WHAT THIS MODULE DOES NOT DO. It holds no guard *policy* and never authors an allow -- every
allow it relays is a verdict the engine's own `_serve_line` actually returned. It does not decide
who binds the fixed port first, how a machine-wide binder election resolves, or how a fired hook
is routed to the correct engine clone on a multi-clone box -- those are
`docs/decisions/DR-http-hook-forwarder-fixed-port.md`'s Decisions 1 and 3, consumed by whichever
lifecycle owner (C0b) starts this process; this module is the forwarding body they start, not
the supervision around it. It mints no `_engine_token` and forwards none: the backend's own
supervisor self-stamps that token from `skew.compute_client_token` before invoking `_serve_line`
(`supervisor.py:567`, `_ServerContext._compute_engine_token`), because `hooks.json`'s `type:
"http"` caller has no notion of the token and sends none -- inventing a second scheme here would
be exactly the auth duplication `http_listener.py`'s module docstring forbids.

NEGATIVE SPEC -- properties that are deliberately asymmetric with `http_listener.py`, and why a
future edit must not "fix" the asymmetry by copy-paste:

  - **Exclusive bind, not `SO_REUSEADDR`.** `http_listener._Server` sets
    `allow_reuse_address = True` (http_listener.py:180) because the engine's own listener binds
    an ephemeral port nobody else contends for. This forwarder binds a FIXED, well-known port
    that anything on the box could attempt to bind too. Two `SO_REUSEADDR` sockets both bind the
    same fixed port on this host, silently, both succeeding, with indeterminate delivery --
    measured, not theorised (`DR-http-hook-forwarder-fixed-port.md` Decision 4). This class binds
    with `allow_reuse_address = False` and additionally asserts `SO_EXCLUSIVEADDRUSE` where the
    platform has it (Windows), so a losing second bind attempt fails loudly rather than silently
    coexisting. The DR names the machine-wide binder election as the portable floor across every
    OS; this module's exclusivity is a hardening layer on top of that, not a substitute for it.
  - **Re-reads discovery on every fire, never caches the backend port.** LOAD-BEARING, not
    hygiene -- the listener is ephemeral by design and its port changes across generations, and
    the discovery record is REWRITTEN on every token rotation (five in one 213-minute observation
    window). A forwarder that resolved the backend port once at startup would be stale from the
    first respawn while still answering the harness -- looking healthy while pointing at nothing.
    The record-rewrite window this property has to survive (`read_discovery` landing mid-rewrite)
    is closed as of the engine plane's `dcf4f83a1`; an older engine clone reintroduces it beneath a
    forwarder that looks correct. Every request calls `supervisor.read_discovery()` fresh.
  - **Dials the `127.0.0.1` literal, never `localhost`.** Dialling the name costs ~2s per call on
    this host (IPv6-first dual-stack resolution racing an IPv4-only listener). The literal comes
    from `http_listener.bind_host()` -- one place decides it so no caller here re-derives it.
  - **Distinguishes "no backend" from "backend said no," and runs the THREE-RUNG LADDER on the
    first.** This is the load-bearing property, and its bottom rung lets the act proceed. DR-402
    (`DR-402-a-guard-that-cannot-run-allows-and-says-so.md`, on the engine plane's decisions
    surface) settles the classification these guards are built on: they are PERFORMANCE AND
    ERGONOMICS instruments, never security controls. Nothing on this seam is a trust boundary. A
    security control may correctly fail closed because wrongly permitting costs more than wrongly
    denying; that calculus does not hold here and never did. Wrongly denying costs every session
    on a ~50-LLM box its shell for the length of an infrastructure flap; wrongly permitting costs
    one unlinted command. So an unreachable or undiscoverable backend does NOT deny. It descends:

      1. **Warm** -- the listener answered. Relayed verbatim, silent. Unchanged.
      2. **Cold** -- nothing reachable, so the guard chain runs IN PROCESS via the engine's
         `warm.hook_http.evaluate_cold` and returns its REAL verdict, which may legitimately be a
         deny because the guard actually evaluated. Loud and durable: `evaluate_cold` writes its
         own `record_degrade(kind="cold_run")` row, so rung 2's durability is the engine's, not
         ours.
      3. **Proceed** -- cold itself failed (engine unimportable, unstamped root, crash, anything).
         The act proceeds, loudly and durably, never silently.

    A DENY MUST BE A VERDICT, NEVER AN ABSENCE OF ONE. The retired message
    ("...the Bash guard did not run, denying rather than permitting a command it never evaluated")
    stated its own defect in its own text: a guard that never evaluated holds no verdict to
    report, and emitting a deny in place of one is the bug rather than the safe default. The
    earlier reasoning this replaces -- that the harness fails open on an unreachable endpoint
    (2026-08-19 spike, arm C), so the forwarder had to author the refusal itself -- was
    mechanically correct and is now beside the point: falling open is the DESIRED outcome on this
    seam, and the ladder reaches it deliberately and loudly instead of silently.

    Every OTHER response -- any status/body the backend itself returned, allow included -- is
    relayed verbatim. The permission decisions this module authors itself are now only the ones
    the ladder cannot cover (see `VETOED_ENV_REASON`).

    NOT LICENSED BY THE ABOVE, per DR-402's own limits: not silence (every rung below warm writes
    a durable attributable row); not a bypass for a guard that RAN and said no; not a wider
    timeout or wait; and not extended to any guard whose purpose is preventing unrecoverable
    loss rather than performance -- such a guard claims exemption explicitly at its own site,
    never by inference from its importance.

Reference: `hookSpecificOutput.permissionDecision: "deny"` is the documented and measured block
channel for a `type: "http"` hook response
(`docs/research/spike-verdicts/2026-08-19-http-hook-transport.md`), not invented here.
"""
from __future__ import annotations

import hashlib
import json
import os
import socket
import sys
import threading
import time
import uuid
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

__all__ = [
    "DENY_REASON",
    "REFUSED_REASON",
    "UNREACHABLE_REASON",
    "VETOED_ENV_REASON",
    "RUNG_COLD",
    "RUNG_PROCEED",
    "DEGRADE_LOG_PATH_ENV",
    "degrade_log_path",
    "DIAL_COUNT_PATH_ENV",
    "FIXED_PORT",
    "HEALTH_PATH",
    "DOOR_PROTOCOL_VERSION_KEY",
    "PUBLISHED_DOOR_PROTOCOL_VERSION",
    "HOLDER_NAME",
    "ROUTING_HEADER_NAME",
    "COOKIE_HEADER_NAME",
    "DialCounter",
    "dial_count_path",
    "module_fingerprint",
    "publish_door_discovery",
    "retract_door_discovery",
    "make_server",
    "serve_forever",
    "main",
]

#: RETIRED AS A VERDICT BY DR-402, KEPT AS A CAUSE LABEL. This text was the deny this module
#: emitted when discovery resolved no backend, and emitting it is now the defect: a guard that
#: never evaluated holds no verdict to report. It survives ONLY as the `cause` string the ladder
#: stamps into its durable rung records and its loud proceed message, where "no live engine
#: backend reachable" is a true statement of fact rather than a permission decision.
#:
#: DO NOT REATTACH THIS TO A `permissionDecision`. A successor reading a deny storm and reaching
#: for the "safe default" is exactly the misunderstanding DR-402 names -- see the module
#: docstring's ladder.
DENY_REASON = (
    "http-hook-forwarder: no live engine backend reachable. Retrying does not start a "
    "backend sooner. Wait for a call to succeed; do not probe."
)

#: Reason text for the OTHER case this module must author a decision for: a backend that was
#: reached and answered, but answered with a transport-level refusal rather than a verdict.
#:
#: WHY THIS IS A DENY AND NOT A RELAY, MEASURED. Relaying the raw status was this module's
#: original behaviour and it is a guard-bypass hole: the harness FAILS OPEN on a non-2xx from a
#: hook, and on `PreToolUse` it does so SILENTLY -- nothing surfaces in the tool result at all.
#: Measured 2026-08-27 with a receiver answering every POST with a bare 401 registered as
#: `PreToolUse`: the harness dialled, took the 401, and ran the tool anyway
#: (`docs/research/evidence/2026-08-27-transport-error-fail-open/`). A transport error is NOT a
#: verdict, and this module must never hand the harness one where a verdict was required.
#: DIAGNOSTIC LIMIT, worth knowing before this text is trusted as a diagnosis. `cookie.read`
#: collapses "no cookie exists" and "the cookie exists and could not be read" to `None` by
#: design -- the engine keeps `CookieUnreadableError` for the boot paths that must NOT collapse
#: them. So this module cannot distinguish an ungated backend from a gated one whose credential
#: it failed to read, and under a deny storm those have entirely different diagnoses. Reading
#: the cookie a second way to tell them apart is deliberately NOT done here: it would add a
#: failure path to the hot path of every Bash call on the box to improve a log line.
#: RETIRED AS A VERDICT BY DR-402, KEPT AS A CAUSE LABEL -- see `DENY_REASON`'s note; same
#: disposition applies here. A backend that answered with a transport error still did not
#: evaluate the guard, so this is a ladder entry (rung 2, then 3), never a deny.
REFUSED_REASON = "http-hook-forwarder: engine backend refused the request"

#: Reason text for the third deny this module authors: the override channel was DECLARED and then
#: VETOED (`_env_from_request_headers` found an `httpHookAllowedEnvVars` setting vetoing the
#: registration's own `allowedEnvVars`). Its own branch because it has NOTHING to do with backend
#: reachability and fires against a live, healthy, unskewed backend -- a caller told the backend
#: was unreachable will probe the listener, read the discovery record, and test skew, and every
#: one of those steps is wasted. A deny whose stated cause is false costs more than a silent one,
#: because it is acted upon.
#: NAMES ITS OWN RECOVERY, because this is the one deny in this module an actor cannot act on
#: with the tool it just lost. It fires on the Bash matcher, so every documented recovery --
#: `claude plugin disable`, the unlock sentinel, killing the resident forwarder -- is itself a
#: Bash call, and the deny stands for the life of the session (hook registrations are read at
#: session start). `guard-proportionality.md`'s outlet test is exactly this: the denied actor
#: must be able to state what it does next WITHOUT a human. So the text names the file edit,
#: which file tools alone can make: the `enabledPlugins` entry in `~/.claude/settings.json`,
#: which takes effect in the next session. It does not assert the veto as fact: an empty canary
#: also results from a harness process with neither canary variable set, and this module cannot
#: see which, so claiming one is the false-cause deny the `DENY_REASON` note warns costs more
#: than a silent one.
VETOED_ENV_REASON = (
    "http-hook-forwarder: the override channel is declared but its canary header (HOME / "
    "USERPROFILE) arrived empty, so no caller override reached the guard and the Bash guard "
    "did not run. Two causes are indistinguishable from here: an httpHookAllowedEnvVars "
    "setting that names neither HOME nor USERPROFILE, or a Claude Code process started with "
    "both unset. "
    'Instead: add HOME and USERPROFILE to that setting, or set "coordinator@<marketplace>" '
    'to false under "enabledPlugins" in ~/.claude/settings.json -- file tools suffice, and '
    "both take effect in the next session. The backend is not implicated"
)


def _vetoed_env_reason() -> str:
    """`VETOED_ENV_REASON` with `<marketplace>` replaced by the registered coordinator marketplace's
    name, unchanged when none resolves."""
    try:
        from coordinator_core._settings_home import claude_config_dir
        from coordinator_core.install.hook_plane_verdict import registered_coordinator_marketplace

        registered = registered_coordinator_marketplace(claude_config_dir())
    except Exception:  # noqa: BLE001 -- invariant: this deny is answered whether or not the name resolves
        return VETOED_ENV_REASON
    return VETOED_ENV_REASON.replace("<marketplace>", registered[0]) if registered else VETOED_ENV_REASON

#: Discovery resolved a backend and it could not be reached -- distinct from `DENY_REASON`'s
#: "nothing resolved at all". A stale record pointing at a dead process denies exactly like an
#: absent one, but the two want different first moves: this one names the address that failed.
#: RETIRED AS A VERDICT BY DR-402, KEPT AS A CAUSE LABEL -- see `DENY_REASON`'s note; same
#: disposition applies here.
UNREACHABLE_REASON = (
    "http-hook-forwarder: discovery named an engine backend but it could not be reached "
    "(refused, timed out, or reset mid-response); the discovery record may be stale"
)

MAX_BODY_BYTES = 1 << 20

_FORWARD_CONNECT_TIMEOUT_SECS = 2.0

#: How long the backend may spend RESPONDING once the socket is established. Deliberately an
#: order of magnitude above the connect bound, and above the engine's own per-op dispatch budget
#: (30 s at the time of writing), because this leg measures guard EXECUTION, not transport.
#:
#: WHY THE TWO LEGS CANNOT SHARE ONE NUMBER. `HTTPConnection(timeout=N)` applies N to the socket
#: for its whole lifetime -- connect, send, AND response read -- so a single small value caps how
#: long the engine may take to *evaluate a guard*, and a `socket.timeout` on that read is an
#: `OSError` that lands in `do_POST`'s unreachable branch. A live backend still legitimately
#: serving an expensive guard (a commit guard's cwd-sensitive git reads plus a delegate spawn, on
#: a large index under fleet load) is then reported as no-backend and the command is denied.
#: Reachability must never be adjudicated on a call the backend is still answering.
#:
#: Sized ABOVE the engine's own budget on purpose: the engine is the component that owns giving
#: up on a slow op, and it already does. This module's job is to not pre-empt that decision.
_FORWARD_READ_TIMEOUT_SECS = 45.0

#: A backend that has not answered by this deadline is treated as wedged for THIS request: the
#: forwarder runs the cold guard chain in process and returns its verdict instead of waiting out
#: `_FORWARD_READ_TIMEOUT_SECS`, which exceeds the harness hook timeout. Must stay well below the
#: hook timeout, with room for `_evaluate_cold`.
_HEDGE_DEADLINE_SECS = 8.0

#: The one fixed, machine-global loopback port this module ever binds or dials -- named here so
#: exactly one place in the tree commits the number (module docstring, "WHAT THIS MODULE DOES
#: NOT DO"; `DR-http-hook-forwarder-fixed-port.md` Decision 3 assigns *ownership* of the port,
#: not its value). It carries no clone identity -- routing rides the `COORDINATOR_CLONE_ROOT`
#: header per that DR's Decision 1 -- so one number serves every clone on the box.
#:
#: Checked against, before picking 47623:
#:   - IANA registered ports (0-49151, both the "well known" 0-1023 and "user/registered"
#:     1024-49151 ranges as of the IANA Service Name and Transport Protocol Port Number
#:     Registry) -- 47623 is unassigned in that registry.
#:   - Windows' default dynamic/ephemeral client port range, `49152-65535`
#:     (`netsh int ipv4 show dynamicport tcp`, Windows default since Vista) -- 47623 sits below
#:     that range, so the OS will never hand it out to an outbound client socket and collide
#:     with this module's own listener.
#:   - Common dev-tool defaults in this environment (Node/Vite 5173, common debug ports
#:     8000/8080/9000-series, Postgres 5432, Redis 6379, etc.) -- no overlap.
FIXED_PORT = 47623

#: THE FIXED-PORT SUCCESSION -- the four literals that let this module keep the seat.
#:
#: `coordinator_core.warm.front_door` binds this same 47623 (it took the value FROM here, per its
#: own module docstring), so a spawned front door takes EADDRINUSE against this process and must
#: then discriminate an ordinary lost election from a foreign squatter. It does that by
#: `probe_existing_holder`: GET `<HEALTH_PATH>` on the bound port, and a 2xx UTF-8 JSON object
#: carrying `DOOR_PROTOCOL_VERSION_KEY` as an int. Anything else -- refused, timed out, non-2xx,
#: malformed, or missing the marker -- is `ForeignHolderError`, which its AC4 branch says must
#: never be read as "no listener" nor as an ordinary defer.
#:
#: The marker is what lets `ensure_front_door` have a useful production caller: without it,
#: registering one would spawn a front-door process per session that can never win the seat --
#: ~30 concurrently on this box -- restoring nothing.
#:
#: THE MARKER IS A CONFORMANCE CLAIM, NOT AN IDENTITY CLAIM. It asserts "this holder speaks the
#: front-door hook transport", never "I am a process running front_door.py". This module is not
#: one and never becomes one; it is a legitimate ordinary-defer holder. The full holder contract
#: -- route, status, body, version, budget, and the `POST /hook` obligation the marker also
#: claims -- is written down at `hook-seam-warm-reach-contract.md` § The fixed-port succession
#: (engine repo `fa736c9dba`), and is pinned engine-side by
#: `coordinator_core/warm/tests/test_front_door_succession_contract.py`.
#:
#: SPELT AS LITERALS, NOT IMPORTED, for the identical reason `COOKIE_HEADER_NAME` below is: this
#: module must keep serving when `coordinator_core` is unimportable, and the health answer in
#: particular must not depend on an engine root resolving -- an engine-gated `/health` would 501
#: on exactly the cold box where the succession has to work. Pinned against the engine's own
#: constants by `test_http_hook_forwarder_health.py`, the same way the cookie header is.
#:
#: DO NOT BUMP `PUBLISHED_DOOR_PROTOCOL_VERSION` TO FORCE A RE-ELECTION. It gates wire shape, and
#: `is_own_door_health_payload` accepts ANY int precisely so a bump is not a fleet restart.
HEALTH_PATH = "/health"
DOOR_PROTOCOL_VERSION_KEY = "door_protocol_version"
PUBLISHED_DOOR_PROTOCOL_VERSION = 1

HOLDER_NAME = "doe-http-hook-forwarder"

#: HTTP header the `type: "http"` registration carries `${COORDINATOR_CLONE_ROOT}` on, per
#: `DR-http-hook-forwarder-fixed-port.md` Decision 1's routing key. The DR names the env var but
#: leaves the on-the-wire header name unstated (the registration flip is itself deferred --
#: `coordinator/hooks/REGISTRATIONS.md`'s note on the folded Bash entry -- so no header has
#: been exercised end-to-end yet). Chosen here as a single module constant so the registration
#: chunk cites this name rather than inventing its own: `X-Coordinator-Clone-Root`.
ROUTING_HEADER_NAME = "X-Coordinator-Clone-Root"

#: Credential header the warm listener's cookie gate requires on every forwarded request
#: (`coordinator_core/warm/cookie.py` `COOKIE_HEADER`; enforced in `supervisor.py`
#: `_cookie_is_valid`, before routing, fail-closed).
#:
#: NOT the door key, and the two are routinely conflated. `X-Coordinator-Door-Key` is env-sourced
#: (`COORDINATOR_DOOR_KEY`, `door_credential.py`) and interpolates into a `type: "http"`
#: registration; THIS one is file-sourced per engine root and the harness cannot interpolate it,
#: which is why it is attached here at forward time rather than by the registration. A third
#: axis, the skew token, is neither -- it self-stamps and refuses with 409, not 401.
#:
#: Spelt as a literal rather than imported from the engine so this module keeps forwarding when
#: `coordinator_core` is unimportable; the value is pinned against the engine by
#: `test_http_hook_forwarder_cookie.py`.
COOKIE_HEADER_NAME = "X-Coordinator-Cookie"

DIAL_COUNT_PATH_ENV = "COORDINATOR_FORWARDER_DIAL_COUNT_PATH"

#: How many recent arrivals the counter keeps alongside the totals. A bare integer is
#: uninterpretable while a sweep varies one registration field at a time -- the tail is what says
#: WHICH variation dialled. Small: this is a breadcrumb, not a log.
#: Wall-clock ceiling on the bounded wait `_resolve_backend` and `do_POST`'s `OSError` arm
#: spend re-reading discovery before they deny. THREE SECONDS, NOT FIFTEEN, AND THE NUMBER IS
#: ARGUED RATHER THAN INHERITED.
#:
#: The shape is `warm.client`'s, whose ledger is 161/166 served against a 15s deadline, p50 wait
#: 1.30s, p90 3.05s, over a boot whose own `ready_secs` is p50 0.783s / p90 1.189s. That is prior
#: art, not authority: this module runs inside a `PreToolUse` hook on the hot path of every Bash
#: call on the box, and `coordinator.local.md`'s worst-host rule governs here -- the budget is set
#: by the slowest machine any peer is sitting at, and a per-call stall is never "not a hot path".
#: Against that text a 15s hold is not defensible; ~3s recovers 89% of the same population for a
#: fifth of the worst-case stall, which is the trade this repo's own governing text picks.
#:
#: WHY A BOUNDED WAIT IS CHEAPER THAN TODAY'S DENY, on both units. A hard deny costs the caller a
#: full model retry -- more wall clock AND more process time than any wait here. And a thread
#: blocked on `time.sleep` between discovery reads consumes ~0 process time, so this adds no
#: second process-time bar. That is the whole of the process-time claim; it is not a licence to
#: treat wall clock as free, which is why the deadline above is argued down rather than adopted.
_BACKEND_WAIT_DEADLINE_SECS = 3.0

_BACKEND_WAIT_TICK_SECS = 0.1

#: The three ways a dial that ARRIVED can still fail to reach a backend, counted separately.
#: `received_total - sum(forwarded_by_event)` collapses all three into one number, and that
#: collapse is why the incident this instrument exists for could not diagnose itself: "no record
#: was published", "a record named a backend that refused the connection", and "a record parsed
#: but was version-skewed and never resolved" have different owners and different fixes, and are
#: indistinguishable in a single gap figure. They are also what makes the wait above MEASURABLE
#: rather than merely asserted -- an effect size needs the arm it moved.
DENY_ARM_NO_BACKEND = "no_backend"
DENY_ARM_UNREACHABLE = "unreachable"
DENY_ARM_SKEW = "skew"

#: The two below-warm rungs of DR-402's ladder, as recorded in `degrade_log_path()` and counted
#: in `DialCounter.rungs`. Rung 1 (warm) is not named here because it is the absence of a rung
#: record -- a served call writes nothing, which is what keeps the degrade log readable as
#: "everything in this file is a departure from normal".
#:
#: THE ARMS ABOVE DID NOT BECOME REDUNDANT. `DENY_ARM_*` says WHY warmth was unavailable (whose
#: bug: no record published, a record naming a dead port, a version-skewed record); the rungs say
#: WHAT WE DID ABOUT IT. A box where every call is rung 2 is healthy-ish and slow; a box where
#: every call is rung 3 is running unguarded. Collapsing the two axes loses the second question.
RUNG_COLD = "cold"
RUNG_PROCEED = "proceed"

#: Not a rung of the ladder -- a lifecycle event recorded on the same surface, because a reader
#: chasing a degrade run needs to see that the process changed its mind about where the engine is
#: IN THE SAME TIMELINE as the denials around it. Filed here rather than in a second log for the
#: reason the rungs are: a fact split across two files is a fact nobody correlates.
RUNG_ENGINE_ROOT_INVALIDATED = "engine_root_invalidated"

#: WHY `no_backend` NEEDED SPLITTING, and this is the whole P1. On 2026-09-01 a forwarder denied
#: for ~38 minutes against a live, healthy listener, and its own dial file could not say why: the
#: `no_backend` arm collapses ELEVEN distinct return sites -- no routing key, a header naming no
#: real clone, no engine root resolvable, `coordinator_core` unimportable, a root that fails
#: `is_engine_root`, no discovery record, a malformed record, a bad port, an unresolvable bind
#: host -- into a single integer. Those have different owners and different first moves, and no
#: arithmetic over the other counters recovers which fired. This is the identical defect
#: `DENY_ARM_*` was introduced to fix one level up, repeated one level down; the incident could
#: not diagnose itself for exactly that reason.
#:
#: THE ARM IS UNCHANGED AND STAYS COARSE. `denied_by_arm` remains the three-way whose-bug-is-it
#: axis that existing readers and tests depend on; the cause is a strictly additive second
#: dimension recorded beside it. A cause is never a verdict and never changes one.
CAUSE_NO_ROUTING_KEY = "no_routing_key"
CAUSE_CLONE_UNRESOLVED = "clone_root_unresolvable"
CAUSE_NO_ENGINE_ROOT = "engine_root_unresolved"
CAUSE_ENGINE_UNIMPORTABLE = "coordinator_core_unimportable"
CAUSE_NOT_ENGINE_ROOT = "not_a_stamped_engine_root"
CAUSE_NO_DISCOVERY_RECORD = "no_discovery_record"
CAUSE_DISCOVERY_RAISED = "discovery_read_raised"
CAUSE_RECORD_MALFORMED = "record_not_a_dict"
CAUSE_RECORD_BAD_PORT = "record_port_missing_or_invalid"
CAUSE_NO_BIND_HOST = "bind_host_unresolvable"
CAUSE_SKEWED = "record_version_skewed"
CAUSE_BACKEND_WEDGED = "backend_wedged_hedged_to_cold"

#: Env var overriding where the rung records are persisted. Exists for tests, like
#: `DIAL_COUNT_PATH_ENV`; a deployment never sets it.
DEGRADE_LOG_PATH_ENV = "COORDINATOR_FORWARDER_DEGRADE_LOG_PATH"

_DEGRADE_LOG_MAX_BYTES = 2 << 20

_degrade_log_lock = threading.Lock()

_DIAL_RING_SIZE = 20

#: Bounded ladder for the counter's atomic replace. CPython's ``open()`` does not request
#: ``FILE_SHARE_DELETE``, so on Windows a replace of a file any reader currently holds open fails
#: with ``PermissionError`` (WinError 5) rather than blocking. Measured against one polling
#: reader, 2474 of 4000 single-attempt replaces failed that way; every one was swallowed by
#: ``persist``'s never-raise contract and lost the arrival it carried. The cap keeps a contended
#: write shorter than the response it already trails, and POSIX never enters the ladder at all.
_REPLACE_RETRY_ATTEMPTS = 50
_REPLACE_RETRY_SLEEP_SECONDS = 0.002


def _utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def module_fingerprint(path: Optional[Path] = None) -> Optional[str]:
    """Content fingerprint of the forwarder module THIS process is running, stamped into the
    dial-count file at bind time so a reader on the box can tell running code from on-disk code.

    THE GAP THIS CLOSES, MEASURED. `sessionstart-ensure-http-forwarder.py` decides the forwarder
    is healthy by whether it can win the fixed-port bind, and a bound port is "trusted as success
    without inspection". That probe cannot see a forwarder serving code that has since been fixed:
    this is a long-lived process, so a module edit is inert until it happens to die. Observed
    2026-08-30 -- `6b136a38d` split the connect and read bounds and the box kept denying at the
    old 2 s whole-socket bound for over an hour under a process bound 20 h earlier, 259/18357
    dials (1.41%) never forwarded, the rate still climbing while the fix sat committed.
    "The operator remembers to restart it" is not an artifact, so the fingerprint is.

    HASHED, NOT MTIME'D. A checkout, a branch switch, or a percolate rewrites mtime without
    changing a byte, and each spurious mismatch costs a real forwarder restart on a box carrying
    dozens of live sessions. Content is the thing that actually decides whether the running
    process differs from disk.

    Reads the module's own file, so it is the code that was LOADED only in the ordinary case
    where the file has not been edited since import. That is exactly the comparison wanted: a
    post-import edit is precisely the stale-code condition this reports.

    Returns `None` rather than raising if the file cannot be read -- an unreadable module must
    never take the forwarder's bind path down, and an absent fingerprint is read by the ensure
    script as "cannot tell", which is its do-not-restart case.
    """
    target = Path(path) if path is not None else Path(__file__).resolve()
    try:
        return hashlib.sha256(target.read_bytes()).hexdigest()[:16]
    except Exception:
        return None


def dial_count_path() -> Path:
    """Absolute path of the dial-count file.

    Machine-global, like the port -- one forwarder serves every clone on the box, so a per-clone
    location would split one process's counts across N files. Resolves through ``CLAUDE_HOME``
    and then ``Path.home()/".claude"``, the ladder every other coordinator hook uses.
    """
    override = os.environ.get(DIAL_COUNT_PATH_ENV)
    if override and override.strip():
        return Path(override.strip())
    base = os.environ.get("CLAUDE_HOME") or str(Path.home())
    return Path(base) / ".claude" / "http-hook-forwarder-dial-count.json"


class DialCounter:
    """Receiver-side count of inbound requests, answering "did the harness dial?" -- including,
    and especially, when the answer is *none*.

    NEGATIVE SPEC -- the properties below are the whole point of this class, and an edit that
    drops any one of them returns it to being an instrument that cannot report the fact it exists
    to report. ``AN-UNDIALED-HOOK-IS-NOT-A-PASSING-GUARD`` in the tripwire registry is the
    incident this discharges: a ``type: "http"`` registration was silently inert, and nothing on
    the box could say so, because a guard that never fires and a guard that fires and allows are
    the same observable.

      - **Read off disk, never over the wire.** No endpoint exposes this count. A read that is
        itself a request perturbs the number by exactly the amount that makes zero unreadable,
        and conflates the instrument with the thing being measured.

      - **The file is created at bind time with the counts already at zero.** This is what makes
        ZERO discriminating. Three states must read differently: file ABSENT (no forwarder ever
        bound -- says nothing about dialling); ``received_total: 0`` beside a ``bound_at``
        (a forwarder has been up since that moment and *nothing dialled it*); and a nonzero
        count. Persisting on first request instead would collapse the first two into identical
        bytes, rebuilding the original bug inside the instrument.

      - **Counted before parsing, not after routing.** ``received_total`` increments at the top
        of ``do_POST``, ahead of the Content-Length check and any body read, so "dialled but sent
        a shape we rejected" stays distinct from "never dialled". ``received_by_event`` is keyed
        after the body parses; ``received_total`` minus the sum over ``received_by_event`` is
        precisely the arrived-but-unparseable population.

      - **``boot_id`` accompanies every count.** Counts are monotonic within one process lifetime
        only. A reader compares ``(boot_id, count)`` pairs, so a restart reads as a new series
        rather than as a decrement.

      - **``module_fingerprint`` and ``pid`` accompany every count, for a reader that is not
        this process.** The bind probe in ``sessionstart-ensure-http-forwarder.py`` can only ask
        "is the port held", which a forwarder running superseded code answers exactly like a
        healthy one. These two fields are what let that script tell those apart and act: the
        fingerprint says whether the running code is the code on disk, and the pid says what to
        restart if it is not. Stamped at bind, never refreshed -- a value that tracked disk would
        describe the file rather than the process and report every stale forwarder as current.

      - **Persisted off the latency path.** ``record_*`` mutates memory; the file is rewritten
        after the response has been sent. This process sits on the hot path of every Bash call on
        the box.

      - **Whole-file atomic rewrite, no reader lock.** Written to a temp sibling and
        ``os.replace``d, so a concurrent read sees either the previous complete file or the next
        one, never a torn one. On Windows the replace is itself what the reader contends with --
        see ``_REPLACE_RETRY_ATTEMPTS``.
    """

    def __init__(self, path: Optional[Path] = None) -> None:
        self._path = Path(path) if path is not None else dial_count_path()
        self._lock = threading.Lock()
        self._boot_id = "{0}-{1}".format(os.getpid(), uuid.uuid4().hex[:12])
        self._pid = os.getpid()
        self._module_fingerprint = module_fingerprint()
        self._bound_at = _utc_now()
        self._received_total = 0
        self._received_by_event: dict = {}
        self._forwarded_by_event: dict = {}
        self._denied_by_arm: dict = {}
        self._denied_by_cause: dict = {}
        self._rungs: dict = {}
        self._last_received_at: Optional[str] = None
        self._recent: list = []

    @property
    def path(self) -> Path:
        return self._path

    @property
    def boot_id(self) -> str:
        return self._boot_id

    def snapshot(self) -> dict:
        with self._lock:
            return self._snapshot_locked()

    def _snapshot_locked(self) -> dict:
        return {
            "schema": 5,
            "boot_id": self._boot_id,
            "pid": self._pid,
            "module_fingerprint": self._module_fingerprint,
            "bound_at": self._bound_at,
            "received_total": self._received_total,
            "received_by_event": dict(self._received_by_event),
            "forwarded_by_event": dict(self._forwarded_by_event),
            "denied_by_arm": dict(self._denied_by_arm),
            "denied_by_cause": dict(self._denied_by_cause),
            "rungs": dict(self._rungs),
            "engine": engine_root_snapshot(),
            "last_received_at": self._last_received_at,
            "recent": list(self._recent),
        }

    def record_arrival(self) -> str:
        """One request reached ``do_POST``. Called before anything about it is validated.

        RETURNS ITS OWN ARRIVAL TIMESTAMP, and the caller must carry it to `record_event`. The
        two calls take the lock separately -- they have to, since the body is parsed between
        them -- so `_last_received_at` is shared mutable state that a second request can
        overwrite in the gap. Reading it back in `record_event` stamped one request's ring entry
        with another request's arrival time under concurrency. The ring is what says WHICH
        variation dialled during a sweep, and a sweep is a concurrent population by construction,
        so a misattributed timestamp there is a wrong answer to the question this file exists to
        answer.
        """
        at = _utc_now()
        with self._lock:
            self._received_total += 1
            self._last_received_at = at
        return at

    def record_event(self, hook_event_name: Optional[str], at: Optional[str] = None) -> None:
        key = hook_event_name or "<unnamed>"
        stamped = at or _utc_now()
        with self._lock:
            self._received_by_event[key] = self._received_by_event.get(key, 0) + 1
            self._recent.append({"at": stamped, "event": key})
            if len(self._recent) > _DIAL_RING_SIZE:
                del self._recent[: len(self._recent) - _DIAL_RING_SIZE]

    def record_forwarded(self, hook_event_name: Optional[str]) -> None:
        key = hook_event_name or "<unnamed>"
        with self._lock:
            self._forwarded_by_event[key] = self._forwarded_by_event.get(key, 0) + 1

    def record_denied(self, arm: str) -> None:
        """The arrival did not reach a backend, and THIS is the arm it died on.

        One of `DENY_ARM_NO_BACKEND` / `DENY_ARM_UNREACHABLE` / `DENY_ARM_SKEW` -- see their
        definitions for why the split is the point. Keyed by arm and NOT by event: the arm is the
        diagnostic axis (whose bug is it), and crossing it with the event name would spread a
        already-small population across a sparse grid nobody can read at a glance.

        NOT DERIVABLE FROM THE OTHER COUNTERS, which is the whole reason it is recorded rather
        than computed. `received_total - sum(forwarded_by_event)` is a single scalar that already
        conflates these three with the arrived-but-unparseable population; no arithmetic over the
        existing fields recovers which arm fired.
        """
        with self._lock:
            self._denied_by_arm[arm] = self._denied_by_arm.get(arm, 0) + 1

    def record_cause(self, cause: Optional[str]) -> None:
        key = cause or "<unattributed>"
        with self._lock:
            self._denied_by_cause[key] = self._denied_by_cause.get(key, 0) + 1

    def record_rung(self, rung: str) -> None:
        """Which of DR-402's below-warm rungs this arrival ended on.

        A SECOND AXIS OVER `record_denied`, not a replacement -- see `RUNG_COLD`'s own note. The
        arm says why warmth was unavailable; this says what happened instead. The pair is what
        lets a reader distinguish a box that is merely slow (every call rung 2, guards still
        evaluating) from one that is running unguarded (every call rung 3), which are the same
        number of non-forwarded dials and completely different situations.
        """
        with self._lock:
            self._rungs[rung] = self._rungs.get(rung, 0) + 1

    def persist(self) -> None:
        try:
            with self._lock:
                payload = json.dumps(self._snapshot_locked(), indent=2, sort_keys=True)
                self._path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self._path.with_name("{0}.{1}.tmp".format(self._path.name, self._boot_id))
                with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
                    handle.write(payload + "\n")
                self._replace_with_retry(tmp)
        except Exception:
            return

    def _replace_with_retry(self, tmp: Path) -> None:
        """``os.replace(tmp, self._path)``, retried while a reader still owns the destination.

        WHY THIS IS NOT DEFENSIVE PADDING. On Windows a replace of a file that any reader holds
        open fails outright -- see ``_REPLACE_RETRY_ATTEMPTS`` for the mechanism and the measured
        failure rate. Every such failure was swallowed by ``persist``'s never-raise contract, so
        the arrival stayed correct in memory and vanished from the only surface anyone reads: the
        counter under-reported by an amount set by how hard someone was reading it. A counter that
        loses arrivals when observed cannot be trusted to report a zero, which is the one thing it
        exists to do.

        THE READER CANNOT BE FIXED INSTEAD, and that is why the cost lands here. Reading this file
        off disk, with no endpoint and no perturbation of the count, is the counter's stated
        contract; the sweep does exactly that; and the writer cannot enumerate its readers. So the
        writer absorbs the contention.

        Bounded, never unbounded. Exhausting the cap re-raises into ``persist``'s handler, which is
        the pre-existing lost-write outcome -- no worse than before, and never a raise reaching the
        caller. Called with the lock HELD, which is what serializes this ladder against other
        handlers' persists; the cap is therefore also the bound on how long a contended write can
        hold up the next one, and every persist behind it has already sent its response.
        """
        for attempt in range(_REPLACE_RETRY_ATTEMPTS):
            try:
                os.replace(tmp, self._path)
                return
            except PermissionError:
                if attempt == _REPLACE_RETRY_ATTEMPTS - 1:
                    raise
                time.sleep(_REPLACE_RETRY_SLEEP_SECONDS)


#: This module now lives INSIDE coordinator_core (`coordinator_core/warm/http_hook_forwarder.py`),
#: not in a DoE hook script reaching for a sibling checkout, so the "where is the engine"
#: question that `_engine_root.resolve_agent_klabauter_root_with_provenance` used to answer via a
#: machine-local registry read collapses to the module's own tree -- exactly the "engine" path
#: class in docs/plans/2026-09-18-doe-holds-no-scripts.md § Path resolution:
#: `Path(__file__).parents[2]` **is** the engine root here, the same computation
#: `coordinator_core.ops.invoke_from_argv._ENGINE_ROOT` uses. Per that section, the
#: `_engine_root` import is DELETED, not ported.
#:
#: THIS IS WHY THE WHOLE RE-RESOLUTION LADDER BELOW IT DISAPPEARS TOO, not merely the import. The
#: retired `_ensure_engine_on_sys_path` / `invalidate_engine_root` machinery existed because a
#: REGISTRY-RESOLVED root is per-process state that can be wrong and, per the 2026-09-01 incident
#: this module's own history records, silently stay wrong for the life of the process. A root
#: computed from this file's own location cannot go stale that way -- there is nothing upstream of
#: it (a registry entry, a live-tree override, a moving working tree) that can change what
#: `Path(__file__).parents[2]` answers without this file itself moving, which is exactly the
#: `test_no_hardcoded_paths.py`-guarded class of defect the plan's arrival gate already checks
#: for. A cache with no way to go wrong needs no invalidation path.
_ENGINE_ROOT: Path = Path(__file__).resolve().parents[2]
if str(_ENGINE_ROOT) not in sys.path:
    sys.path.insert(0, str(_ENGINE_ROOT))

_ENGINE_ROOT_RESOLVED_AT: str = _utc_now()

_engine_root_lock = threading.Lock()
_engine_discovery_path: Optional[str] = None


def engine_root_snapshot() -> Dict[str, Optional[str]]:
    """What this process resolves as the engine, for the dial file.

    Fixed at import rather than cached-and-invalidated -- see `_ENGINE_ROOT`'s own note for why
    the registry-lookup failure mode this used to report (`engine_root` silently wrong for the
    life of the process) cannot occur once the root is the module's own tree. `discovery_path` is
    still the one field worth memoising here: see `_note_discovery_path`.
    """
    with _engine_root_lock:
        return {
            "engine_root": str(_ENGINE_ROOT),
            "resolution_class": "module-tree",
            "provenance": "Path(__file__).resolve().parents[2]",
            "resolved_at": _ENGINE_ROOT_RESOLVED_AT,
            "discovery_path": _engine_discovery_path,
        }


def _resolved_engine_root() -> Optional[str]:
    """The engine root this module resolves against -- always `_ENGINE_ROOT`, never `None`.

    DISCOVERY IS KEYED ON THE ENGINE ROOT, NEVER ON THE ROUTED CLONE. `supervisor.read_discovery`
    takes a *stamped engine build* (`is_engine_root`); a doctrine-repo clone is not one and never
    becomes one, so passing the routing key's value straight through returns `None` for every
    clone on every request -- an unconditional deny that no unit test catches, because the deny
    path is exactly what the tests assert. The routing key's job is to say WHICH CLONE IS ASKING
    (the deny gate above), not to name the backend's location.

    Still `Optional[str]` in signature, matching every caller's `if not engine_root:` guard below
    -- kept for call-site symmetry with `_resolve_backend`'s other resolution steps, even though
    this one never actually answers `None`.
    """
    return str(_ENGINE_ROOT)


def _parse_hook_event_name(body: bytes) -> Optional[str]:
    try:
        obj = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    if isinstance(obj, dict):
        name = obj.get("hook_event_name")
        if isinstance(name, str) and name.strip():
            return name
    return None


def _extract_hook_event_name(body: bytes) -> str:
    return _parse_hook_event_name(body) or "PreToolUse"


def _counted_event_name(body: bytes) -> Optional[str]:
    """The event name as ACTUALLY PRESENT on the wire, or `None` when the body did not carry one.

    Deliberately NOT `_extract_hook_event_name`, and the difference is load-bearing. That
    function defaults an unparsable body to `"PreToolUse"`, which is right for the deny it
    shapes -- a refusal has to name some event. It is wrong for counting: it would file an
    arrived-but-garbage request as an ordinary PreToolUse and erase the very distinction the
    counter exists to draw. `DialCounter`'s negative spec keeps "dialled but sent a shape we
    rejected" separate from "dialled normally", and that separation dies if this defaults.
    """
    return _parse_hook_event_name(body)


def _record_is_skewed(record: "dict", root: Path) -> bool:
    """True when `record` names a listener whose engine has since been republished.

    A skewed listener is ALIVE and answers `GET /health` 200 -- health never traverses
    `_serve_line`, so it never reaches the version check. Only the fire itself discovers the
    skew, by which time `_serve_line` has answered ENGINE_SKEW (-32002) and the guard has NOT
    run. Classifying at the read is what lets this be a no-backend case instead of a verdict.

    Resolved by name at call time, public alias preferred, private name as fallback. Both are
    present in the published mirror today. THE FALLBACK IS NOT VESTIGIAL AND MUST NOT BE
    COLLAPSED INTO A HARD CALL. Hooks and the engine are provisioned by separate layers, so a
    clone can resolve an engine older than this one -- version skew between those two halves is
    the very condition this function detects. A hard `record_is_skewed(...)` would raise
    `AttributeError` on such an engine, the enclosing handler would read that as "no backend",
    and every Bash call on that machine would DENY until someone noticed. Degrading to
    not-skewed is strictly better: an engine too old to answer the question cannot be one that
    republished under a running listener in the sense this guards against, and a hook must
    never brick a Bash call over a predicate it could not find.
    """
    mod = _sup_mod()
    fn = getattr(mod, "record_is_skewed", None) or getattr(mod, "_record_is_skewed", None)
    if fn is None:
        return False
    try:
        return bool(fn(record, root))
    except Exception:
        return False


def _sup_mod() -> "Any":
    from coordinator_core.warm import supervisor as _supervisor

    return _supervisor


def _deny_body(hook_event_name: str, reason: str = DENY_REASON) -> bytes:
    """The permission decisions this module authors -- see module docstring's "no backend"
    property. Shape matches the measured block channel
    (`docs/research/spike-verdicts/2026-08-19-http-hook-transport.md`).

    TWO REASONS, ONE SHAPE. `DENY_REASON` (the default) says the backend was never reached;
    `REFUSED_REASON` says it was reached and refused. Both are this module's own decision and
    neither is the engine guard's verdict -- the distinction exists so a transcript reader can
    tell which happened, exactly as `DENY_REASON`'s own note requires."""
    payload = {
        "hookSpecificOutput": {
            "hookEventName": hook_event_name,
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }
    return json.dumps(payload).encode("utf-8")


def degrade_log_path() -> Path:
    """Where THIS module writes its own durable rung records.

    DELIBERATELY NOT `warm/degrade.jsonl`, and the separation is the point rather than an
    oversight. The engine's `warm.telemetry.record_degrade` owns rung 2's row and writes it from
    inside `evaluate_cold` -- but rung 3 fires precisely when the engine could not be imported or
    could not run, which is the one condition under which reaching for its telemetry writer is
    guaranteed to fail. A durability mechanism that shares a failure mode with the thing it
    records is not durability. So rung 3's record lands here, on a path resolved exactly like
    `dial_count_path` (`CLAUDE_HOME`, then `~/.claude`) and needing nothing but the standard
    library.

    THE ARGUMENT ABOVE SETTLES "NOT THE ENGINE'S LOG", AND NOTHING MORE. It does NOT justify a
    file beside `dial_count_path`, and the first draft of this docstring wrongly implied it did.
    `DialCounter` is itself stdlib-only, writes atomically, and already carries `rungs` and
    `denied_by_cause`, so it shares none of the failure mode just described. The reason a second
    sink earns its place is different and narrower: COUNTERS HAVE NO TIMELINE. `denied_by_cause`
    can say a box took 162 no-backend calls and never when they started, and `DialCounter._recent`
    is a 20-entry ring of ARRIVALS, not degrades -- on a box doing a Bash call a second it spans
    about twenty seconds and cannot hold a degrade history at all. "Since when has this box been
    running unguarded" is the question a rung-3 reader actually arrives with, and no counter
    answers it. This file does.

    Rung 2 is ALSO recorded here, in addition to the engine's own row. Duplication is cheap and
    the alternative is a reader who has to have both surfaces to see one ladder.
    """
    override = os.environ.get(DEGRADE_LOG_PATH_ENV)
    if override and override.strip():
        return Path(override.strip())
    base = os.environ.get("CLAUDE_HOME") or str(Path.home())
    return Path(base) / ".claude" / "http-hook-forwarder-degrade.jsonl"


def _record_rung(
    rung: str,
    cause: str,
    hook_event_name: str,
    detail: str = "",
    kind: str = "rung",
) -> None:
    """Append one durable, attributable row for a below-warm rung, or for a same-surface
    lifecycle/marker event that shares this log for the reason `RUNG_ENGINE_ROOT_INVALIDATED`'s
    own note gives. Never raises.

    DR-402's "not silence" limit is what this discharges: a box running rung 2 or rung 3 for
    weeks with nobody noticing is the failure state that ruling most wants to avoid, and an allow
    nobody can later account for is explicitly non-compliant with it. One line per invocation,
    carrying which rung fired, why, and for which event.

    `kind` DISCRIMINATES THE ROW SHAPE (`rung` | `lifecycle` | `marker`) -- `rung` is a
    two-valued enum (`RUNG_COLD`/`RUNG_PROCEED`), and `RUNG_ENGINE_ROOT_INVALIDATED` was never
    a third value of it despite sharing the field, nor was the log-cap marker's literal
    `"truncated"`. The `rung` key is populated ONLY when `kind == "rung"`; the other two kinds
    carry their identifier under `event` instead, so a reader filtering on `rung` never has to
    know two other row shapes exist on the same field.

    `cause` IS THE MACHINE-READABLE TOKEN, NEVER PROSE. Callers pass a `CAUSE_*`/arm constant
    (or, where no finer-grained one exists yet, the same short reason string used elsewhere) --
    the human-facing sentence belongs only in `_proceed_body`'s loud message, never in this
    durable row (see `_ladder_response`).

    TRUNCATED, NEVER ROTATED. This sits on the hot path of every Bash call on the box, so it must
    not grow without bound and must not pay for a rotation dance. When the file exceeds the cap
    it is truncated and restarted with a marker row -- a bounded breadcrumb, like `DialCounter`'s
    ring, not a log anyone is expected to archive.
    """
    try:
        path = degrade_log_path()
        row = {
            "at": _utc_now(),
            "kind": kind,
            "cause": cause,
            "hook_event_name": hook_event_name,
            "pid": os.getpid(),
        }
        if kind == "rung":
            row["rung"] = rung
        else:
            row["event"] = rung
        if detail:
            row["detail"] = detail[:500]
        line = json.dumps(row, sort_keys=True) + "\n"
        path.parent.mkdir(parents=True, exist_ok=True)
        with _degrade_log_lock:
            try:
                if path.stat().st_size > _DEGRADE_LOG_MAX_BYTES:
                    path.write_text(
                        json.dumps(
                            {"at": _utc_now(), "kind": "marker", "cause": "degrade log capped"}
                        )
                        + "\n",
                        encoding="utf-8",
                        newline="\n",
                    )
            except OSError:
                pass
            with open(path, "a", encoding="utf-8", newline="\n") as handle:
                handle.write(line)
    except Exception:
        return


def _evaluate_cold(body: bytes) -> Optional[bytes]:
    """RUNG 2 -- run the guard chain IN PROCESS and return its real verdict body, or `None`.

    `None` means cold itself could not run (engine unimportable, unstamped root, a crash inside
    the chain, an unserializable answer) and the caller must descend to rung 3. It NEVER means
    "the guard allowed": a cold evaluation that returns a deny returns that deny, because the
    guard actually evaluated and holds a verdict -- which is the whole distinction DR-402 draws
    between a rung-2 deny (legitimate) and the retired no-backend deny (an absence of a verdict
    dressed as one).

    IMPORTED LAZILY, ON THIS PATH ONLY. A forwarder whose backend is healthy never imports
    `coordinator_core` for this purpose and pays nothing for the rung's existence -- matching the
    module's existing convention (`_import_supervisor`) and the engine's own hot-path rule.

    NO SUBPROCESS, DELIBERATELY. The engine publishes `evaluate_cold` precisely so a long-lived
    process that has already imported `coordinator_core` pays ~9.5 ms rather than the 0.4-2.3 s a
    `python -c` interpreter start costs on this box under load. Shelling out here would put a
    full interpreter start on the hot path of every Bash call during an outage -- turning a
    degraded box into an unusable one, which is the outcome the ladder exists to prevent.
    """
    try:
        event = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(event, dict):
        return None
    try:
        from coordinator_core.warm.hook_http import evaluate_cold

        result = evaluate_cold(event)
    except Exception:
        return None
    if not isinstance(result, dict):
        return None
    try:
        return json.dumps(result).encode("utf-8")
    except (TypeError, ValueError):
        return None


def _proceed_body(hook_event_name: str, cause: str, session_id: Optional[str] = None) -> bytes:
    """RUNG 3 -- the act proceeds, said out loud.

    NOT AN AFFIRMATIVE `permissionDecision: "allow"`, AND THE DIFFERENCE IS THE WHOLE CARE TAKEN
    HERE. An explicit allow does not merely decline to object: on `PreToolUse` it AUTO-APPROVES,
    suppressing the permission prompt the user's own settings would otherwise raise. That is
    strictly MORE permissive than the guard not existing, and the PM's ruling asks for exactly
    the opposite bound -- "better to have no guards at all", i.e. the harness's normal permission
    flow, untouched, as though this hook were absent. So this body carries a reason and no
    decision: the forwarder states why it could not evaluate, and declines to substitute its own
    judgement for the user's in either direction.

    A successor "fixing" this into `permissionDecision: "allow"` would be converting an
    availability fix into a permission bypass. Don't.

    The reason still rides `hookSpecificOutput` so it surfaces in the transcript rather than
    vanishing -- loudness is a DR-402 requirement, not a nicety, and the durable row in
    `degrade_log_path()` is its other half.
    """
    payload: Dict[str, Any] = {
        "systemMessage": _proceed_message(hook_event_name, cause, session_id),
        "suppressOutput": False,
    }
    if hook_event_name not in _CONTINUATION_EVENTS:
        payload["hookSpecificOutput"] = {
            "hookEventName": hook_event_name,
            "additionalContext": (
                "COORDINATOR GUARD DEGRADED (rung 3 of 3, proceeding): {0}, and the in-process "
                "cold evaluation could not run either. The command was NOT evaluated by any "
                "guard and is proceeding under the harness's normal permission flow, per DR-402 "
                "-- these guards are performance and ergonomics instruments, not security "
                "controls, and failing closed on an unreachable engine borks the fleet for no "
                "good reason. This is recorded at {1}. If you are seeing this repeatedly, the "
                "engine's warm listener is down and wants fixing.".format(cause, degrade_log_path())
            ),
        }
    return json.dumps(payload).encode("utf-8")


#: `hook_http._CONTINUATION_EVENTS`, inlined: this module must answer when `hook_http` cannot be imported.
_CONTINUATION_EVENTS = frozenset({"Stop", "SubagentStop"})


def _proceed_message(hook_event_name: str, reason: str, session_id: Optional[str]) -> str:
    """The plain `systemMessage` of a rung-3 answer: `hook_http.failure_message` when the engine
    imports, else the same wording for an unreachable engine naming this module's own log."""
    kind = "engine_error" if reason == REFUSED_REASON else "not_found"
    try:
        from coordinator_core.warm.hook_http import failure_message

        return failure_message(hook_event_name, kind, reason, session_id=session_id)
    except Exception:  # noqa: BLE001 -- the answer must not depend on the import that may have failed
        return (
            "coordinator: guard did not run -- the coordinator engine was not found or is not "
            "running. Nothing was blocked and your work is not affected; the check was skipped. "
            "To fix it, reinstall or update the coordinator plugin. Details: %s." % degrade_log_path()
        )


def _ladder_response(
    body: bytes,
    hook_event_name: str,
    reason: str,
    cause: Optional[str] = None,
) -> Tuple[bytes, str]:
    """Descend the ladder from rung 2 and return `(response_body, rung_recorded)`.

    The single place rungs 2 and 3 are sequenced, so all three of `do_POST`'s
    guard-did-not-run exits -- no backend, unreachable backend, backend refused -- take the
    identical path. They differ only in the `reason`/`cause` they carry.

    TWO AXES, NOT ONE DUPLICATED TWICE. `reason` is the coarse, human-facing sentence
    (`DENY_REASON`/`REFUSED_REASON`/`UNREACHABLE_REASON`) -- it reaches ONLY the loud proceed
    message `_proceed_body` writes into the transcript, never the durable row. `cause` is the
    machine-readable `CAUSE_*`/arm token where one exists -- it is what `_record_rung` stamps
    into the JSONL row's own `cause` field. A call site with no finer-grained token yet falls
    back to `reason` itself, which lands the prose sentence in the durable row's `cause` field
    at that site; that is not a bug in the fallback, only a gap still open at that one site.
    Recording the prose sentence in the durable row's `cause` field while ALSO burying the
    actual `CAUSE_*` token mid-string in `detail` was the defect this signature replaces --
    a site with no token yet stays honest about carrying none, rather than faking one.
    #
    # The unreachable call site
    # gained a real `CAUSE_*` token in this same diff, so today only the refused-backend call
    # site (no finer-grained token exists there yet) falls back to `reason`. The prior wording
    # both overclaimed ("cause is NEVER prose", contradicted by that same fallback) and was
    # stale (still listing "unreachable" among the sites with no token).
    """
    recorded_cause = cause if cause is not None else reason
    cold = _evaluate_cold(body)
    if cold is not None:
        _record_rung(RUNG_COLD, recorded_cause, hook_event_name)
        return cold, RUNG_COLD
    _record_rung(
        RUNG_PROCEED,
        recorded_cause,
        hook_event_name,
        detail="cold evaluation unavailable",
    )
    return _proceed_body(hook_event_name, reason, _session_id_of(body)), RUNG_PROCEED


def _session_id_of(body: bytes) -> Optional[str]:
    try:
        event = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    sid = event.get("session_id") if isinstance(event, dict) else None
    return sid if isinstance(sid, str) else None


def _extract_cwd(body: bytes) -> Optional[str]:
    """Second identity source for the routing key, read off the hook payload's own `cwd`.

    WHY THIS EXISTS, and why it is not a weakening of Decision 1's deny-on-absent. The routing
    key rides an HTTP header the `type: "http"` registration expands from
    `${COORDINATOR_CLONE_ROOT}`, which the launchers export. A session started BEFORE that export
    existed carries no such variable, so the header expands to the empty string -- the measured
    null -- and every Bash call in that session would be denied by a guard that is working
    exactly as designed. On a box running dozens of long-lived sessions that is not a transition
    cost, it is an outage, and it would have made the registration flip un-landable until every
    session on the machine had cycled.

    `cwd` is the same provenance as the rest of the payload: harness-authored, arriving on the
    same channel as `tool_input`, not attacker-supplied and not read from the environment of the
    process being guarded. It answers the same question the header answers -- WHICH CLONE IS
    ASKING -- so it is a fallback identity, never a fallback POLICY.

    NEGATIVE SPEC. This does not introduce an allow-on-absent path. When neither the header nor
    `cwd` resolves to a real clone, `_resolve_backend` still returns `None` and the caller still
    denies. The deny gate is unchanged; only the number of ways a legitimate caller can identify
    itself has gone from one to two.
    """
    try:
        obj = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(obj, dict):
        return None
    cwd = obj.get("cwd")
    if not isinstance(cwd, str) or not cwd.strip():
        return None
    return cwd


def _normalize_clone_root(raw: str) -> Optional[Path]:
    """Resolve the `ROUTING_HEADER_NAME` header value to a clone root `Path`, or `None` when it
    does not name a real clone -- never a prefix match, never a best-effort pick (see module
    docstring / CHUNK B2 brief).

    Chunk B's two Windows launchers (`claude-author-launcher.cmd.tmpl`, `.ps1.tmpl`) export the
    **repo root** (the doctrine repo's own clone directory), not the plan C1 body's "resolved
    coordinator dir" (`<repo root>/coordinator`) -- verified by reading the templates as they
    stand on disk, not the plan text. The POSIX leg exports from a different site,
    and the distinction matters to anyone reasoning about who arrives header-less.
    `claude-author-shim.sh.tmpl` itself exports NOTHING and must not -- it resolves no plugin dir,
    and DR-087 forbids promoting its content-root pointer to rung-1 authority (negative-spec
    pinned in `test_launcher_templates_export_clone_root.py`). It delegates instead, terminating
    in `claude-author`, and the engine's `coordinator/bin/claude-author.py:650` does the
    `setdefault` ABOVE its `os.name == "nt"` branch, so it runs on every platform. A
    shim-launched POSIX session therefore DOES carry the header, and `_extract_cwd` is its
    second identity source rather than its only one.

    The population that genuinely rests on `_extract_cwd` alone is narrower than "POSIX": a
    session that bypasses `claude-author` entirely -- a hand-run `claude --plugin-dir`, which
    `INSTALL.md` documents as supported. This resolver accepts
    either shape without favouring one: a header value whose final path segment is literally
    `coordinator` is treated as `<repo root>/coordinator` and folded back to its parent (the repo
    root), since both name the same clone unambiguously. This is a structural check on the
    value's own last segment, never a substring/prefix match against anything else.

    The resolved path must actually exist and be a directory -- a value that resolves to nothing
    on disk is "resolves to no clone", the DR's explicit deny case, not a best-effort forward.
    """
    value = raw.strip()
    if not value:
        return None
    try:
        candidate = Path(value)
    except (TypeError, ValueError):
        return None
    if candidate.name == "coordinator":
        candidate = candidate.parent
    try:
        if not candidate.is_dir():
            return None
    except OSError:
        return None
    return candidate


def _wait_for_discovery(
    supervisor,
    engine_root: Path,
    predicate,
    deadline_secs: float = _BACKEND_WAIT_DEADLINE_SECS,
    tick_secs: float = _BACKEND_WAIT_TICK_SECS,
):
    """Re-read the discovery record until `predicate(record)` accepts one, or the deadline lapses.

    Returns the accepted record, or the last record read (possibly `None`) when the deadline
    lapses -- the caller decides what a rejected record means, exactly as it did before this
    existed. Never raises: `read_discovery` is documented never to raise, and the belt-and-braces
    `except` mirrors the caller's.

    NEGATIVE SPEC -- A TICK RE-READS DISCOVERY AND NOTHING ELSE. No `ensure_listener`, no
    `check_health`, no skew recompute, no spawn. That restraint is the entire basis for calling
    this wait cheap: `ensure_listener` can carry a synchronous `check_health` urlopen (bounded by
    the engine's `HEALTH_CHECK_TIMEOUT_SECS`, 2.0s), a `compute_client_token` hash, and a
    `spawn_detached` interpreter start, so re-entering it per tick would turn a blocked wait into
    a spawn amplifier on the hottest path on the box -- the opposite of the fix, and precisely
    the shape `coordinator.local.md`'s worst-host rule forbids. EXACTLY ONE SPAWN TRIGGER PER
    REQUEST, at ladder entry, from the `ensure_listener` call the caller already makes.

    THE LADDER IS NOT GATED ON A PLATFORM CHECK, and that is a decision rather than an omission.
    The risk a gate would answer is a host where no listener can ever boot, which would convert
    today's fast deny into a universal stall. That cannot arise here, because every call site is
    downstream of four conditions that already establish a bootable transport: the routing header
    resolved to a real clone on disk, the engine root resolved, `coordinator_core` imported, and
    `is_engine_root` passed. A host with no engine returns `None` above this, at no cost. Nor is
    the transport Windows-only: read at `agent-klabauter` branch `candidate`, commit `32d80e15`,
    `warm/http_listener.py` and `warm/supervisor.py` carry no platform guard at all, and
    `warm/election.py` exposes TWO election doors rather than one branching function -- `elect`
    (Windows) at :282 and `elect_unix_socket` (POSIX, holding a real `fcntl.flock` across
    probe/unlink/bind) at :699. Stated precisely because the imprecise form sends a reader hunting
    for a `sys.platform` branch INSIDE `elect`, finding none, and concluding this note is stale.
    "No platform guard in the supervisor" and "the election is Windows-only" are also separate
    facts, and collapsing them is what produced the original Windows-only claim this decision
    declines to act on. A platform check here would deny POSIX callers a wait their transport can
    actually satisfy.
    """
    record = None
    deadline = time.monotonic() + max(0.0, deadline_secs)
    while True:
        try:
            record = supervisor.read_discovery(engine_root)
        except Exception:
            record = None
        if record is not None and predicate(record):
            return record
        if time.monotonic() >= deadline:
            return record
        time.sleep(tick_secs)


_ensure_listener_lock = threading.Lock()
_ensure_listener_last_at: float = 0.0

#: WHY A DEBOUNCE IS REQUIRED AND NOT A NICETY. `ensure_listener` health-checks and, when nothing
#: THE RECOVERY PROPERTY IS PRESERVED. The point of the trigger is that a listener exists for a
#: PROCESS-LOCAL, DELIBERATELY. This forwarder is the single machine-wide resident on the fixed
_ENSURE_LISTENER_MIN_GAP_SECS = 5.0


def _ensure_listener_debounced(supervisor, engine_root: Path) -> None:
    """`supervisor.ensure_listener(engine_root)`, at most once per `_ENSURE_LISTENER_MIN_GAP_SECS`.

    Never raises: the call it wraps is already best-effort, and a spawn trigger that could take
    down the forwarder would be a worse defect than the one it recovers from.
    """
    global _ensure_listener_last_at
    now = time.monotonic()
    with _ensure_listener_lock:
        if now - _ensure_listener_last_at < _ENSURE_LISTENER_MIN_GAP_SECS:
            return
        _ensure_listener_last_at = now
    try:
        supervisor.ensure_listener(engine_root)
    except Exception:
        return


def _import_supervisor():
    try:
        from coordinator_core.warm import supervisor as _supervisor

        return _supervisor
    except Exception:
        return None


def _retry_forward_after_wait(    host: str,
    port: int,
    hook_path: str,
    body_to_forward: bytes,
    cookie_value: Optional[str],
) -> Optional[Tuple[int, bytes]]:
    """One bounded wait for a SUCCESSOR listener after a dial was refused, then one re-dial.

    Returns `(status, body)` from the re-dial, or `None` when no successor appeared inside the
    window, when the re-dial refused too, or when anything about the wait could not be set up --
    every one of which leaves the caller on exactly the deny path it was already taking.

    THE PREDICATE IS A PORT CHANGE, NOT A PRESENT RECORD, and the distinction is the whole value.
    The record that produced the refused dial is still on disk and still parses; waiting for
    "a record exists" would return instantly with the same dead port and buy nothing but latency.
    A listener that has actually succeeded the dead one publishes a different port, so port
    inequality is the first moment a re-dial can succeed.

    ONE RE-DIAL, NOT A DIAL LOOP. The wait is on discovery reads (`_wait_for_discovery`'s
    negative spec); the socket is touched exactly once more, after the record changed. Dialling
    per tick would put a connect attempt on every tick of the hottest path on the box.

    NO `ensure_listener` HERE. The caller's `_resolve_backend` already fired the one spawn
    trigger this request gets; a refused dial against a published record is a succession in
    progress, not an absent listener, and re-triggering the spawn would amplify rather than wait.
    """
    engine_root = _resolved_engine_root()
    if not engine_root:
        return None
    _supervisor = _import_supervisor()
    if _supervisor is None:
        return None

    record = _wait_for_discovery(
        _supervisor,
        Path(engine_root),
        lambda rec: isinstance(rec.get("port"), int)
        and not isinstance(rec.get("port"), bool)
        and rec.get("port") > 0
        and rec.get("port") != port,
    )
    if not isinstance(record, dict):
        return None
    new_port = record.get("port")
    if not isinstance(new_port, int) or isinstance(new_port, bool) or new_port <= 0:
        return None
    if new_port == port:
        return None
    try:
        return _forward(host, new_port, hook_path, body_to_forward, cookie_value)
    except OSError:
        return None


def _resolve_backend(
    clone_root_header: Optional[str],
) -> Tuple[Optional[Tuple[str, int, str, Optional[str]]], Optional[str], Optional[str]]:
    """Fresh discovery read for THIS request -- never cached across requests (module docstring).

    `clone_root_header` is the raw `ROUTING_HEADER_NAME` header value off the incoming request
    (or `None`/empty when absent). Per `DR-http-hook-forwarder-fixed-port.md` Decision 1: header
    missing, blank/whitespace (the measured null for an unexpanded placeholder -- it arrives as
    an EMPTY STRING, not verbatim), or present but unresolvable to a real clone all return a
    `None` backend, and that `None` is the caller's DENY signal, same as every other "no backend"
    case below. This is the single most important branch in this module -- see CHUNK B2 brief.

    Returns `(backend, arm)`. `backend` is `(host, port, hook_path, cookie)` for a discovery
    record that names a plausible live listener, or `None` when there is nothing to forward to:
    no routing key, no engine root resolvable, the engine package itself unimportable, no
    discovery record published for the routed clone, or a record missing/malforming the fields a
    forward needs. Every one of those is "no backend", not "backend said no" -- the caller denies
    on a `None` backend, never treats it as a verdict. `arm` is `None` when `backend` resolved,
    and otherwise names which `DENY_ARM_*` the caller should record -- `DENY_ARM_NO_BACKEND` for
    every case above, `DENY_ARM_SKEW` only for the skewed-record case below.
    """
    if not clone_root_header or not clone_root_header.strip():
        return None, DENY_ARM_NO_BACKEND, CAUSE_NO_ROUTING_KEY
    clone_root = _normalize_clone_root(clone_root_header)
    if clone_root is None:
        return None, DENY_ARM_NO_BACKEND, CAUSE_CLONE_UNRESOLVED

    engine_root = _resolved_engine_root()
    if not engine_root:
        return None, DENY_ARM_NO_BACKEND, CAUSE_NO_ENGINE_ROOT
    try:
        from coordinator_core.warm import cookie as _cookie
        from coordinator_core.warm import http_listener as _http_listener
        from coordinator_core.warm import supervisor as _supervisor
    except Exception:
        return None, DENY_ARM_NO_BACKEND, CAUSE_ENGINE_UNIMPORTABLE

    try:
        stamped = _supervisor.is_engine_root(Path(engine_root))
    except Exception:
        stamped = False
    if not stamped:
        # `engine_root` is this module's own fixed tree (`_ENGINE_ROOT`), never a registry
        return None, DENY_ARM_NO_BACKEND, CAUSE_NOT_ENGINE_ROOT

    _note_discovery_path(_supervisor, engine_root)

    try:
        record = _supervisor.read_discovery(Path(engine_root))
        if record is None:
            # one for the next. Without it, a single engine republish is a PERMANENT box-wide
            # ORDERED AFTER THE READ, DELIBERATELY. `ensure_listener` health-checks and may spawn;
            # AND THE SPAWN IT TRIGGERS TAKES TIME, so a single re-read behind it asks the
            _ensure_listener_debounced(_supervisor, Path(engine_root))
            record = _wait_for_discovery(
                _supervisor, Path(engine_root), lambda rec: not _record_is_skewed(rec, Path(engine_root))
            )

        # Forwarding it buys ONE UNGUARDED BASH CALL PER REPUBLISH -- the guard does not run, the
        if record is not None and _record_is_skewed(record, Path(engine_root)):
            _ensure_listener_debounced(_supervisor, Path(engine_root))
            record = _wait_for_discovery(
                _supervisor, Path(engine_root), lambda rec: not _record_is_skewed(rec, Path(engine_root))
            )
            if record is not None and _record_is_skewed(record, Path(engine_root)):
                # COUNTED, BECAUSE IT WAS INVISIBLE. A skewed record that never resolves denied
                return None, DENY_ARM_SKEW, CAUSE_SKEWED
    except Exception:
        return None, DENY_ARM_NO_BACKEND, CAUSE_DISCOVERY_RAISED
    if not isinstance(record, dict):
        if record is None:
            # module used to run against, `engine_root` here is fixed (`_ENGINE_ROOT`), so there
            return None, DENY_ARM_NO_BACKEND, CAUSE_NO_DISCOVERY_RECORD
        return None, DENY_ARM_NO_BACKEND, CAUSE_RECORD_MALFORMED

    port = record.get("port")
    if not isinstance(port, int) or isinstance(port, bool) or port <= 0:
        return None, DENY_ARM_NO_BACKEND, CAUSE_RECORD_BAD_PORT

    hook_path = record.get("hook_path")
    if not isinstance(hook_path, str) or not hook_path:
        hook_path = "/hook"

    try:
        host = _http_listener.bind_host()
    except Exception:
        return None, DENY_ARM_NO_BACKEND, CAUSE_NO_BIND_HOST
    if not isinstance(host, str) or not host:
        return None, DENY_ARM_NO_BACKEND, CAUSE_NO_BIND_HOST

    # BEST-EFFORT, AND DELIBERATELY NOT A DENY ON ABSENCE. The listener's cookie gate
    # STATE THE GUARANTEE NARROWLY. A GATED backend plus an unreadable cookie still denies
    # this comment has: someone debugging a total deny storm, seeing `REFUSED_REASON` on every
    try:
        cookie_value = _cookie.read(Path(engine_root))
    except Exception:
        cookie_value = None

    return (host, port, hook_path, cookie_value), None, None


def _note_discovery_path(supervisor, engine_root: str) -> None:
    """Memoise WHICH FILE this process reads for discovery, once per resolved root.

    THE FIELD THAT DISCRIMINATES THE 2026-09-01 HYPOTHESIS. `svc_dir` is keyed by a hash of the
    resolved engine root, so two roots resolve two different `warm-http.json` files. A forwarder
    resolving a different root than the running listener reads a different file and reports a
    stable, self-consistent absence WHILE a healthy listener answers 200 on the port its own
    record names -- indefinitely, with no bug anywhere, and invisible to every counter. That is
    the exact shape of the incident, and `engine_root` alone does not settle it: a reader still
    has to recompute the hash by hand to compare. Recording the resolved path makes the
    comparison a diff of two strings.

    Memoised because it is a pure function of the root, and the root here (`_ENGINE_ROOT`) is
    fixed for the process's whole life -- unlike the registry-resolved root this module used to
    run against, nothing invalidates this memo, so it is computed at most once. Best-effort and
    silent: an engine too old to expose `discovery_path` must not take the hot path down over a
    log field.
    """
    global _engine_discovery_path
    if _engine_discovery_path is not None:
        return
    try:
        resolved = str(supervisor.discovery_path(Path(engine_root)))
    except Exception:
        return
    with _engine_root_lock:
        if _engine_discovery_path is not None:
            return
        _engine_discovery_path = resolved


def _compute_plugin_root(clone_root: Path) -> Optional[Path]:
    """Pick the plugin root under `clone_root`, probing for the `snippets/` ARTIFACT, never for
    bare directory existence.

    Two on-disk shapes, same two `provision_report.resolve_plugin_root`'s own rung 2 probes: a
    dev clone nests plugin content under `coordinator/` (`<clone_root>/coordinator`); a
    marketplace/OSS-mirror clone holds it directly (`<clone_root>`). Checked in that order. A
    bare `is_dir()` probe would return the first candidate that merely EXISTS -- on this fleet's
    dev-clone install that is a real directory holding only `bin`, composing empty contract
    blocks everywhere (see `resolve_plugin_root`'s own docstring). Probing for `snippets/`
    avoids that trap.
    """
    for candidate in (clone_root / "coordinator", clone_root):
        try:
            if (candidate / "snippets").is_dir():
                return candidate
        except OSError:
            continue
    return None


_ENV_HEADER_PREFIX = "x-coordinator-env-"
_ENV_CHANNEL_HEADER = "x-coordinator-env-channel"
_ENV_CANARY_HEADER = "x-coordinator-env-canary"

#: Exactly `hook_http.FORWARDED_ENV_PREFIXES`. A caller's environment is not forwarded
_FORWARDED_ENV_PREFIXES = (
    "COORDINATOR_ALLOW_",
    "COORDINATOR_OVERRIDE_",
    "COORDINATOR_PROBE_",
    "COORDINATOR_SCOPE_",
)


def _env_from_request_headers(headers) -> Tuple[Dict[str, str], Optional[str]]:
    """The caller's forwardable environment, read off THIS request's headers.

    WHY THE FORWARDER HAS TO DO THIS AT ALL -- the defect this closes. `_forward` builds a
    fresh header dict (Content-Type, Content-Length, cookie) and sends only that, so EVERY
    inbound `X-Coordinator-Env-*` header dies here. The engine's listener reads the override
    channel off request headers (`supervisor.py`, `hook_http.env_from_headers`), which works
    when the harness dials it directly and cannot work through this hop. Registering the Bash
    matcher as `type: "http"` without this makes every `COORDINATOR_OVERRIDE_*` /
    `COORDINATOR_ALLOW_*` silently inert -- measured, not theorised: with the flip live and 40
    override headers correctly declared, `COORDINATOR_OVERRIDE_NO_VERIFY=1` still denied, while
    the same override in `payload["env"]` allowed.

    Returns `(env, disarm_reason)`, mirroring `hook_http.env_from_headers`. A non-None
    `disarm_reason` means the channel is DECLARED BUT VETOED and the caller must refuse to
    report a verdict rather than forward an empty env -- an emptied override reads to the guard
    as "no override requested", which is the PERMISSIVE direction.

    The channel/canary pair is the mechanism and neither half is optional: the static channel
    header says the registration declares the channel at all (absent means an old-style
    registration -- `({}, None)`, today's behaviour, not a fault); the interpolated canary
    detects an `httpHookAllowedEnvVars` SETTING vetoing the registration's own `allowedEnvVars`,
    which empties every override header and is otherwise indistinguishable from a caller who set
    nothing.

    The canary is `${HOME}${USERPROFILE}`: variables the harness process carries on every entry
    point with no launcher or installer involved -- `HOME` on macOS and Linux, `USERPROFILE` on
    Windows -- so an empty canary means a veto, not a missing launch signal. Two names because no
    single variable is present on all three platforms; either one arriving non-empty proves the
    interpolation is live. A setting that allowlists `HOME` or `USERPROFILE` but vetoes the
    override names passes the canary undetected; a veto is detected only when the setting names
    neither.

    NOT a launcher export. A canary only the launcher sets interpolates empty under a bare
    `claude` -- a container, an OSS install, Claude Code on the web -- and reads as a permanent
    veto, denying every Bash call in a session whose every recovery is a Bash call.
    """
    lowered = {k.lower(): v for k, v in headers.items()}

    if not (lowered.get(_ENV_CHANNEL_HEADER) or "").strip():
        return {}, None

    if not (lowered.get(_ENV_CANARY_HEADER) or "").strip():
        return {}, (
            "override channel declared but the canary header (HOME / USERPROFILE) "
            "interpolated empty -- an httpHookAllowedEnvVars setting naming neither is vetoing "
            "this registration's allowedEnvVars, so no caller override reached the guard"
        )

    reserved = {_ENV_CHANNEL_HEADER, _ENV_CANARY_HEADER}
    out = {}
    for key, value in lowered.items():
        if not key.startswith(_ENV_HEADER_PREFIX) or key in reserved or value == "":
            continue
        name = key[len(_ENV_HEADER_PREFIX):].upper()
        if any(name.startswith(prefix) for prefix in _FORWARDED_ENV_PREFIXES):
            out[name] = value
    return out, None


def _with_injected_env(body: bytes, env: Dict[str, str]) -> bytes:
    if not env:
        return body
    try:
        parsed = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return body
    if not isinstance(parsed, dict) or isinstance(parsed.get("env"), dict):
        return body
    parsed["env"] = env
    try:
        out = json.dumps(parsed).encode("utf-8")
    except (TypeError, ValueError):
        return body
    return body if len(out) > MAX_BODY_BYTES else out


def _with_injected_plugin_root(body: bytes, clone_root_header: Optional[str]) -> bytes:
    """Inject a `plugin_root` this forwarder computed onto `body`, or hand `body` back byte-for-
    byte unchanged when it should not.

    WHY THIS EXISTS. The engine expects `plugin_root` as a body field the FORWARDER computes,
    never the resident engine itself -- the engine's own caller-context fallback reads this
    process's ambient environment, frozen to whichever session booted it, which is exactly the
    per-session hazard this plan exists to close. This function is the caller-side half: it has
    access to the per-request routing header the engine never sees.

    DEGRADE TO TODAY'S BEHAVIOUR, NEVER TO A WRONG VALUE. Every failure mode below returns
    `body` untouched, so a miss here falls through to the engine's existing fallback ladder --
    the current, non-regressed behaviour -- rather than injecting a value that could point the
    governed-surfaces manifest read at the wrong clone:

      - no routing header, or a blank one
      - `body` does not parse as a JSON object
      - `body` already carries a non-empty `plugin_root` -- this function is a fallback author,
        never an authority that overrides a caller-supplied value
      - the header does not normalize to a real clone root (`_normalize_clone_root`)
      - neither on-disk candidate under that clone root carries `snippets/`
      - the re-serialized body would exceed `MAX_BODY_BYTES`

    Reuses the ALREADY-NORMALIZED clone root the same way `_resolve_backend` does; never re-reads
    this process's own `os.environ` for it -- this forwarder is itself a long-lived resident, so
    its environment is no more the caller's than the engine's is.
    """
    if not clone_root_header or not clone_root_header.strip():
        return body
    try:
        obj = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return body
    if not isinstance(obj, dict):
        return body
    existing = obj.get("plugin_root")
    if isinstance(existing, str) and existing.strip():
        return body

    clone_root = _normalize_clone_root(clone_root_header)
    if clone_root is None:
        return body
    plugin_root = _compute_plugin_root(clone_root)
    if plugin_root is None:
        return body

    obj["plugin_root"] = str(plugin_root)
    try:
        new_body = json.dumps(obj).encode("utf-8")
    except (TypeError, ValueError):
        return body
    if len(new_body) > MAX_BODY_BYTES:
        return body
    return new_body


def _drain(rfile: Any, length: int) -> None:
    remaining = max(0, length)
    while remaining:
        chunk = rfile.read(min(remaining, 65536))
        if not chunk:
            break
        remaining -= len(chunk)


class _ForwarderHandler(BaseHTTPRequestHandler):

    server_version = "coordinator-http-hook-forwarder"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _respond(self, status: int, body: bytes, content_type: str = "application/json") -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    @property
    def _counter(self) -> "Optional[DialCounter]":
        return getattr(self.server, "dial_counter", None)

    def do_GET(self) -> None:  # noqa: N802
        """The succession health endpoint -- see `HEALTH_PATH` for the whole contract.

        DELIBERATELY THE CHEAPEST HANDLER IN THIS MODULE: a dict literal and a `json.dumps`. It
        resolves no engine root, reads no discovery record, opens no socket, and touches no
        file. Two reasons, both binding. (1) The probe is bounded at `PROBE_TIMEOUT_SECS` (2.0s)
        and a live-but-hung holder costs EVERY prober that full timeout, so anything that can
        block has no business on this path. (2) The marker claims transport conformance, not
        backend reachability -- a holder with a dead backend still speaks the transport, and
        still answers `POST /hook` with this module's own affirmative deny. Health-checking the
        backend here would answer a question the probe never asked and would hand the front door
        a foreign-holder verdict every time the engine was merely down.

        NOT COUNTED AS AN ARRIVAL. `DialCounter` answers "did the HARNESS dial the registration",
        and a front-door election probe is neither the harness nor a hook fire. Filing it would
        inflate `received_total` against a `forwarded_by_event` it can never appear in, and the
        gap between those two numbers is read as the no-backend deny rate.

        404, not 501, on any other path: 501 is the answer that made this module unrecognizable
        in the first place, and a holder that serves a real `/health` should not go on claiming
        the whole verb is unimplemented.
        """
        path = self.path.split("?", 1)[0].split("#", 1)[0]
        if path != HEALTH_PATH:
            self._respond(404, b'{"error":"not found"}')
            return
        payload = {
            DOOR_PROTOCOL_VERSION_KEY: PUBLISHED_DOOR_PROTOCOL_VERSION,
            "holder": HOLDER_NAME,
            "pid": os.getpid(),
        }
        self._respond(200, json.dumps(payload).encode("utf-8"))

    def do_POST(self) -> None:  # noqa: N802
        counter = self._counter
        arrived_at = counter.record_arrival() if counter is not None else None
        try:
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                self._respond(400, b'{"error":"bad content-length"}')
                return
            if length < 0 or length > MAX_BODY_BYTES:
                _drain(self.rfile, length)
                self._respond(413, b'{"error":"body too large"}')
                return

            body = self.rfile.read(length) if length else b""
            hook_event_name = _extract_hook_event_name(body)
            counted_event_name = _counted_event_name(body)
            if counter is not None:
                counter.record_event(counted_event_name, at=arrived_at)
                # PERSISTED HERE: after the arrival is classified, before anything that can
                # COST, MEASURED -- it stays. This executes on every Bash call on this box, ahead
                # _DIAL_RING_SIZE precisely so this write cannot grow without someone choosing it.
                counter.persist()

            clone_root_header = self.headers.get(ROUTING_HEADER_NAME)
            if not clone_root_header or not clone_root_header.strip():
                clone_root_header = _extract_cwd(body)

            # THE ENV CHANNEL AND THE BODY PREPARATION BOTH MOVED ABOVE BACKEND RESOLUTION, and
            # longer terminates the request -- it descends to a COLD IN-PROCESS evaluation, and
            # `plugin_root` and no `env`, so a `COORDINATOR_OVERRIDE_*` the caller really did set
            header_env, env_disarm = _env_from_request_headers(self.headers)
            if env_disarm is not None:
                # A DECLARED-BUT-VETOED CHANNEL IS AN UNRUN GUARD, NOT A CLEAN ONE -- the same
                # STILL A DENY UNDER DR-402, AND DELIBERATELY OUTSIDE THE LADDER. That record
                self._respond(200, _deny_body(hook_event_name, _vetoed_env_reason()))
                return
            body_to_forward = _with_injected_plugin_root(body, clone_root_header)
            body_to_forward = _with_injected_env(body_to_forward, header_env)

            backend, deny_arm, deny_cause = _resolve_backend(clone_root_header)
            if backend is None:
                if counter is not None:
                    counter.record_denied(deny_arm or DENY_ARM_NO_BACKEND)
                    counter.record_cause(deny_cause)
                ladder_body, rung = _ladder_response(
                    body_to_forward, hook_event_name, DENY_REASON, cause=deny_cause
                )
                if counter is not None:
                    counter.record_rung(rung)
                self._respond(200, ladder_body)
                return

            host, port, hook_path, cookie_value = backend
            hook_path = _apply_registration_op(hook_path, self.path)
            try:
                status, resp_body, hedged_cold = _forward_hedged(
                    host, port, hook_path, body_to_forward, cookie_value
                )
                if hedged_cold is not None:
                    if counter is not None:
                        counter.record_cause(CAUSE_BACKEND_WEDGED)
                        counter.record_rung(RUNG_COLD)
                    _record_rung(
                        RUNG_COLD,
                        CAUSE_BACKEND_WEDGED,
                        hook_event_name,
                        detail="backend silent past hedge deadline",
                    )
                    self._respond(200, hedged_cold)
                    return
            except OSError:
                retried = _retry_forward_after_wait(
                    host, port, hook_path, body_to_forward, cookie_value
                )
                if retried is None:
                    if counter is not None:
                        counter.record_denied(DENY_ARM_UNREACHABLE)
                        counter.record_cause(DENY_ARM_UNREACHABLE)
                    ladder_body, rung = _ladder_response(
                        body_to_forward,
                        hook_event_name,
                        UNREACHABLE_REASON,
                        cause=DENY_ARM_UNREACHABLE,
                    )
                    if counter is not None:
                        counter.record_rung(rung)
                    self._respond(200, ladder_body)
                    return
                status, resp_body = retried

            if counter is not None:
                counter.record_forwarded(counted_event_name)

            if not (200 <= status < 300):
                # A TRANSPORT ERROR IS NOT A VERDICT -- and the harness FAILS OPEN on one,
                # silently on `PreToolUse` (see `REFUSED_REASON`). Relaying the raw status here
                # MAPPED AS A CLASS, NOT PER-STATUS, DELIBERATELY. Today's live instance is the
                # DESCENDS RATHER THAN DENIES, PER DR-402, AND THE ORIGINAL MEASUREMENT SURVIVES
                # open on it SILENTLY, which is the guard-bypass hole this branch was built to
                ladder_body, rung = _ladder_response(
                    body_to_forward, hook_event_name, REFUSED_REASON
                )
                if counter is not None:
                    counter.record_rung(rung)
                self._respond(200, ladder_body)
                return

            # BACKEND SAID SOMETHING -- relayed verbatim, allow included. This module authors no
            self._respond(status, resp_body)
        finally:
            # PERSISTED AFTER THE RESPONSE, on every exit path including the early returns above.
            if counter is not None:
                counter.persist()


def _apply_registration_op(backend_hook_path: str, incoming_path: Optional[str]) -> str:
    """Carry the per-registration op from the INCOMING url onto the backend path.

    WHY THIS EXISTS, MEASURED 2026-08-27. Until this function, nothing in this module read
    `self.path` at all -- the string does not otherwise appear in the file. Every `type: "http"`
    registration, whatever url it declared, was posted to the backend's generic `hook_path` from
    the discovery record (`/hook`), where the listener routes on `hook_event_name` instead. So a
    registration written as `.../hook/hooks.agent_postuse_dispatch` reached a real backend and was
    dispatched BY EVENT, and `PostToolUse` has no event-level dispatch -- the listener answers
    "no dispatch for PostToolUse, the hook did not run". That is not a hypothesis about the
    2026-08-26 outage; it is the same answer, reproduced by hand at the live listener.

    THE BACKEND ALREADY SUPPORTS THE ROUTING; ONLY THIS SIDE WAS MISSING. Probed directly against
    the live listener on the discovery record's own port, one payload, three paths:

      /hook                                  -> "no dispatch for PostToolUse"      (event routing)
      /hook/hooks.agent_postuse_dispatch     -> engine error -32602                (REACHED the op)
      /hook/hooks.context_pressure_precompact-> 200, clean                         (REACHED and ran)

    An op-level error is proof of arrival AT THE OP: an unrouted event returns the "no dispatch"
    sentence instead, never an engine error code. So per-registration URL routing works end to
    end the moment this side stops discarding the path.

    NEGATIVE SPEC -- a bare or unrecognized path must change NOTHING. The op segment is taken only
    when the incoming path has one and it looks like an op (`<namespace>.<name>`); anything else
    falls through to the discovery record's own `hook_path` untouched. That keeps every existing
    registration, and the hand probes above that post to a bare `/hook`, on exactly the behaviour
    they have today. This function never invents a segment the caller did not send.
    """
    if not incoming_path:
        return backend_hook_path
    op = incoming_path.split("?", 1)[0].split("#", 1)[0].rstrip("/").rsplit("/", 1)[-1]
    if not op or "." not in op:
        return backend_hook_path
    return backend_hook_path.rstrip("/") + "/" + op


def _forward(
    host: str, port: int, hook_path: str, body: bytes, cookie_value: Optional[str] = None
) -> Tuple[int, bytes]:
    headers = {"Content-Type": "application/json", "Content-Length": str(len(body))}
    if cookie_value:
        headers[COOKIE_HEADER_NAME] = cookie_value
    conn = HTTPConnection(host, port, timeout=_FORWARD_CONNECT_TIMEOUT_SECS)
    try:
        # bound (see `_FORWARD_READ_TIMEOUT_SECS`). `conn.sock` is None only if `connect()`
        conn.connect()
        if conn.sock is not None:
            conn.sock.settimeout(_FORWARD_READ_TIMEOUT_SECS)
        conn.request("POST", hook_path, body=body, headers=headers)
        resp = conn.getresponse()
        data = resp.read()
        return resp.status, data
    finally:
        conn.close()


def _forward_hedged(
    host: str, port: int, hook_path: str, body: bytes, cookie_value: Optional[str] = None
) -> Tuple[int, bytes, Optional[bytes]]:
    """`_forward` with a hedge: returns `(status, body, None)` from the backend, or
    `(0, b"", cold_verdict)` when the backend stayed silent past `_HEDGE_DEADLINE_SECS` and the
    in-process cold chain produced a real verdict. A backend error inside the deadline re-raises
    as `OSError` exactly as `_forward` would. When cold cannot run, the backend keeps its full
    read bound.

    The abandoned worker is a daemon thread that dies on its own socket timeout.
    """
    box: Dict[str, Any] = {}
    done = threading.Event()

    def _run() -> None:
        try:
            box["ok"] = _forward(host, port, hook_path, body, cookie_value)
        except BaseException as exc:  # noqa: BLE001 -- relayed to the waiting handler
            box["err"] = exc
        finally:
            done.set()

    threading.Thread(target=_run, daemon=True, name="hook-forward").start()
    if not done.wait(_HEDGE_DEADLINE_SECS):
        cold = _evaluate_cold(body)
        if cold is not None:
            return 0, b"", cold
        done.wait(_FORWARD_READ_TIMEOUT_SECS + _FORWARD_CONNECT_TIMEOUT_SECS)
    if "err" in box:
        err = box["err"]
        if isinstance(err, OSError):
            raise err
        raise OSError(str(err))
    if "ok" not in box:
        raise OSError("forward did not complete")
    status, data = box["ok"]
    return status, data, None


def _preimport_cold_chain() -> None:
    """Import the `_evaluate_cold` chain now so a starved disk cannot stall the hedge later."""
    try:
        from coordinator_core.warm import hook_http as _hook_http

        _ = _hook_http.evaluate_cold
    except Exception:
        return


class _ExclusiveServer(ThreadingHTTPServer):
    """Threading server that claims its fixed port EXCLUSIVELY -- see module docstring.

    `allow_reuse_address = False` is the explicit opposite of `http_listener._Server`'s
    `allow_reuse_address = True` (http_listener.py:180); that default exists there because the
    engine's listener binds an ephemeral port nobody else contends for, and it must NOT be
    inherited here by copy-paste, because this class binds a fixed port anything on the box
    could attempt to bind too.
    """

    daemon_threads = True
    allow_reuse_address = False

    dial_counter: "Optional[DialCounter]" = None

    def server_bind(self) -> None:
        # SO_EXCLUSIVEADDRUSE only exists on Windows. Where it is absent (POSIX), the machine-
        # substitute for -- POSIX's own SO_REUSEADDR semantics (permits rebinding a TIME_WAIT
        exclusive_flag = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
        if exclusive_flag is not None:
            self.socket.setsockopt(socket.SOL_SOCKET, exclusive_flag, 1)
        super().server_bind()


def make_server(port: int = FIXED_PORT, host: Optional[str] = None) -> _ExclusiveServer:
    """Build (bind) the forwarder server on `port` (defaults to `FIXED_PORT`), but do not start
    serving it.

    `host` defaults to `http_listener.bind_host()`, and falls back to the `127.0.0.1` literal if
    that import ever fails (the forwarder itself does not need the engine to bind; only
    per-request forwarding does) -- so this module still binds correctly, on the correct address,
    even against a broken `coordinator_core` install. A bind failure (port already exclusively
    held, e.g. by a prior winner of the binder election, or by a foreign process) raises `OSError`
    to the caller -- per `DR-http-hook-forwarder-fixed-port.md` Decision 4, that is a
    supervisor-level "not my port" signal, not a condition this module papers over by retrying a
    different port or degrading silently.
    """
    if host is None:
        try:
            from coordinator_core.warm import http_listener as _http_listener

            host = _http_listener.bind_host()
        except Exception:
            host = "127.0.0.1"
    server = _ExclusiveServer((host, port), _ForwarderHandler)
    # BOUND, THEREFORE COUNTED FROM ZERO. Written here rather than on first request so "no file"
    server.dial_counter = DialCounter()
    server.dial_counter.persist()
    return server


_PUBLISHED_DOOR_ROOT: "Optional[Any]" = None


def publish_door_discovery(port: int) -> bool:
    """Publish the front-door discovery record naming THIS process as the holder of
    `FIXED_PORT`. True iff a record was written.

    WHY A NON-DOOR PUBLISHES THIS. The `/health` marker (see `HEALTH_PATH`) fixed the
    front door's CLASSIFICATION of this process -- a conforming holder is now an ordinary
    `ElectionLost` rather than a `ForeignHolderError`. It did not fix the CHURN.
    `front_door.should_spawn` debounces on this record, and while this forwarder holds
    the seat no door ever wins the election, so none ever writes one: the debounce input
    is never produced, `should_spawn` returns True on every call, and a `SessionStart`
    caller spawns a door per session forever -- ~30 concurrently on this box, each
    existing only to lose. Measured 2026-08-30, before wiring anything. With this record
    present `ensure_front_door` takes branch 1 instead -- live record, protocol version
    satisfied, `probe_existing_holder` sees our marker -- and returns the URL without
    spawning. That is the whole point: the caller becomes a real no-op on a healthy box.

    THROUGH THE ENGINE'S OWN WRITER, never by hand-writing the JSON.
    `front_door.write_discovery` is the sole publisher and stamps `health_path` and
    `door_protocol_version` from the same constants `probe_existing_holder` reads, so the
    two surfaces cannot drift. Confirmed as the sanctioned route by agent-klabauter-em,
    2026-08-30, along with every field below.

    `engine_sha=None` DELIBERATELY. It is `Optional[str]`, no consumer reads it today, and
    this process is not an engine build -- a fabricated sha would be worse than an honest
    null.

    `pid` and `stable_pid_start_epoch` must be OURS, and they are the only inputs to
    `discovery_is_live`: it requires the process to still exist AND its birth instant to
    match, so a recycled pid reads dead. Any other value and the record reads dead on the
    first call and the churn comes straight back.

    THE ROOT IS `current_engine_clone()`, not this module's own resolved engine root, and
    the distinction is load-bearing. `discovery_path` is
    `breadcrumb.svc_dir(root)/warm-front-door.json`, `svc_dir` keys on a sha1 of the
    resolved clone path, and `ensure_front_door` defaults its root to
    `current_engine_clone()`. A record written against any other clone is invisible to
    every real caller and the churn survives, silently.

    NO REFRESH CADENCE, BY CONTRACT. Written once at bind and that is the whole
    obligation: `started_at` feeds only `should_spawn`'s debounce, which branch 1 never
    reaches, so a days-old `started_at` on a live holder is harmless.

    NEVER RAISES, NEVER BLOCKS THE BIND. A box with no importable engine publishes
    nothing -- and needs nothing, since `ensure_front_door` gates on `is_engine_root` and
    returns before it ever reads this file there.
    """
    if port != FIXED_PORT:
        # ONLY THE REAL SEAT IS EVER ADVERTISED. Every test in this repo binds port 0, and
        return False
    try:
        from coordinator_core.warm import front_door as _front_door

        epoch = _front_door._self_stable_pid_start_epoch()
        if epoch is None:
            return False

        root = _front_door.current_engine_clone()
        _front_door.write_discovery(
            port=port,
            pid=os.getpid(),
            stable_pid_start_epoch=epoch,
            engine_sha=None,
            engine_root=root,
        )
        global _PUBLISHED_DOOR_ROOT
        _PUBLISHED_DOOR_ROOT = root
        return True
    except Exception:
        return False


def retract_door_discovery(port: int) -> None:
    """Remove the discovery record iff it still names THIS process.

    THE OTHER HALF, and the one whose absence was measured rather than theorised: an
    out-of-band front door started 2026-08-27 left a record naming its pid for three days
    after the process was gone. Nothing reaps this file -- the litter sweep does not cover
    the name -- so a publisher that does not retract is one that lies to the next reader
    until something happens to overwrite it.

    THE ROOT IS THE ONE PUBLISH CAPTURED, never a fresh `current_engine_clone()`.
    `discovery_path` is `svc_dir(root)/warm-front-door.json` and `svc_dir` keys on a
    sha1 of the resolved clone path, so if that resolution drifts during this
    process's lifetime -- `COORDINATOR_SETTINGS_HOME` or the machine-local registry
    edited under a resident that has been bound for hours -- a re-resolving retract
    would unlink a path this process never wrote and leave its real record behind.
    That is the three-day orphan again, reached through a root that moved instead of
    a process that died.

    `owner_pid` makes it safe under a race: `unlink_discovery` re-reads the record and
    removes the file only if it still names us, so a successor that has already published
    its own is never deleted by a predecessor's slow teardown.

    Never raises: this runs in a `finally` on the way out of `serve_forever`, and a
    teardown that raises would mask whatever actually stopped the server.
    """
    if port != FIXED_PORT:
        return
    if _PUBLISHED_DOOR_ROOT is None:
        return
    try:
        from coordinator_core.warm import front_door as _front_door

        _front_door.unlink_discovery(_PUBLISHED_DOOR_ROOT, owner_pid=os.getpid())
    except Exception:
        return


def serve_forever(port: int = FIXED_PORT, host: Optional[str] = None) -> None:
    """Bind and serve the forwarder on the current thread until interrupted or killed. Defaults
    to `FIXED_PORT` when the caller does not supply one.

    Lifecycle (start, keep-alive, respawn, teardown) is deliberately NOT this module's job --
    `docs/decisions/DR-http-hook-forwarder-lifecycle.md` assigns that to the process that starts
    this one. This function is the forwarding body such an owner runs; it does not daemonize,
    fork, or manage its own restart.

    It DOES own publishing and retracting the front-door discovery record, and that is not a
    lifecycle exception. The record asserts "this process holds FIXED_PORT right now" -- a fact
    only the process that won the bind can state, and only it can withdraw. Publishing happens
    after `make_server` returns, i.e. after the bind actually succeeded, so a forwarder that lost
    the election never advertises a seat it does not hold. See `publish_door_discovery` for why a
    non-door publishes this at all.
    """
    _preimport_cold_chain()
    server = make_server(port, host=host)
    publish_door_discovery(port)
    try:
        server.serve_forever()
    finally:
        retract_door_discovery(port)
        server.server_close()


def main(argv: Optional[list] = None) -> int:
    """CLI entry point: `python -m coordinator_core.warm.http_hook_forwarder [port]`.

    `port` is optional and defaults to `FIXED_PORT` -- the single module-level constant this
    plan commits (see its definition above). An explicit argument is still honoured, for tests
    and any caller that deliberately wants a different port (e.g. a non-colliding port in a
    test harness), but the lifecycle owner named in
    `docs/decisions/DR-http-hook-forwarder-lifecycle.md` need not pass one.
    """
    args = sys.argv[1:] if argv is None else argv
    if not args:
        serve_forever()
        return 0
    try:
        port = int(args[0])
    except ValueError:
        print(f"invalid port: {args[0]!r}", file=sys.stderr)
        return 2
    serve_forever(port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
