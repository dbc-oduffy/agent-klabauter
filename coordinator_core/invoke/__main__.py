"""
coordinator_core.invoke.__main__ — Generic in-process op dispatcher.

Purpose: thin CLI entrypoint for command-type dispatch of any registered
coordinator_core op.  Builds a JSON-RPC 2.0 request envelope and calls
dispatch_message directly — no socket, no service loop.

Invocation:
    coordinator_core.invoke <op> '<json-params>' [--repo <path>]
    coordinator_core.invoke <op> --params-file <path|-> [--repo <path>]

    <op>              — JSON-RPC method name (e.g. "coverage.gate")
    <json-params>     — JSON object string of op params (default: '{}').
                         Mutually exclusive with --params-file.
    --params-file PATH — Read JSON object params from a file instead of argv,
                         or from stdin when PATH is "-". ARG_MAX-safe
                         transport for large params payloads (e.g.
                         ceremony.wsc_commit's resolved_state round-trip can
                         exceed argv limits, notably on Windows/msys), and —
                         via "-" fed by a quoted heredoc — the only transport
                         whose correctness does not depend on the payload's
                         own bytes being shell-safe. Prefer it for any payload
                         carrying free text (a commit message, a memo body):
                         an apostrophe inside a single-quoted argv payload
                         terminates the quoted span in the SHELL, so the
                         payload never reaches this process intact. Both the
                         stdin and file forms decode as explicit UTF-8 (never
                         the platform locale codec), so this transport is
                         quoting-immune AND encoding-stable for arbitrary
                         UTF-8 free text — it does not, on its own, make an
                         op's own params schema or handler logic safe for any
                         payload shape. Blocks on stdin if "-" is passed
                         without a redirect (e.g. run interactively with no
                         heredoc); pair it with a heredoc, never invoke bare.
                         Mutually exclusive with the positional params_json.
    --repo <path>     — Explicit repo root.  If omitted, resolved via
                         coordinator_core.lifecycle.find_repo_root over cwd.
                         Implicit os.getcwd() fallback is PROHIBITED (AC-5).
                         Meaningless — and REFUSED, exit non-zero — on a
                         "none"-scoped op (op_scopes.py): such an op never reads
                         repo_root, so the flag would otherwise silently no-op.
                         DR-279.
    --dump-op-timeouts — Read-only surface: print
                         {"<op>": <float>, ..., "__default__": <live
                         DISPATCH_TIMEOUT_SECS>, "__ceremony_budget__":
                         <ipc.CEREMONY_BUDGET_SECS>,
                         "__ceremony_mutation_read_deadline__":
                         <ipc.mutation_read_deadline_for(ceremony op)>} to
                         stdout and exit 0. No
                         <op> required. Lets an external caller (e.g. DoE's
                         cc_invoke, which applies a flat 10s cap) read
                         agent-klabauter's real per-op dispatch-timeout budgets instead
                         of guessing. Every ceremony op is projected
                         EXPLICITLY at its resolved wall deadline (the
                         dispatch backstop, `ipc._timeout_for`);
                         "__ceremony_budget__" is a process-time bar, not a
                         wall deadline.
                         Source of truth is coordinator_core.ipc.
                         OP_TIMEOUT_OVERRIDES / DISPATCH_TIMEOUT_SECS /
                         CEREMONY_BUDGET_SECS, re-read live at call time (this
                         process is spawn-per-call per DR-215, so there is no
                         stale-value risk, but DISPATCH_TIMEOUT_SECS is
                         env-resolved at import time within THIS process, so
                         reading it here reflects the actual env this process
                         saw). OP_TIMEOUT_OVERRIDES is a value-snapshot of
                         _timeout_for()'s own _OP_TIMEOUT_OVERRIDES (taken once
                         at ipc.py import, not a live view of it) — true today
                         because both are empty, but this dump would not
                         reflect a hypothetical post-import mutation of the
                         private table that _timeout_for() itself would see.
                         Precedence: this flag takes priority over <op> — if
                         both are passed (e.g. "ping --dump-op-timeouts"),
                         <op> is silently ignored and the dump is printed.
                         Spec backlink:
                         cross-repo/inbox/2026-07-18-claude-central-em-cc-invoke-op-timeout-dump-surface.md

Exit codes:
    0 — JSON-RPC success result printed to stdout.
    1 — JSON-RPC error result printed to stdout (generic/transient op-level error —
        may or may not recur on retry), or fatal pre-dispatch error (JSON error
        envelope) printed to stderr.
    2 — JSON-RPC error result printed to stdout, error.code ==
        coordinator_core.ipc.STRUCTURAL_PIN_ERROR — the op handler raised a
        structurally-wedged contract-pin error (e.g. ContractPinError: agent-klabauter's own
        CONTRACT_VERSION disagrees with the vendored cockpit-contract bundle). Distinct
        from exit 1 because this class of failure is NOT transient: it recurs on every
        subsequent invocation until the pin is remediated (re-vendor, or bump
        CONTRACT_VERSION to match) — a caller must not treat it as a one-off/skip-and-
        retry condition the way it may treat a generic exit 1.
        See coordinator_core.ops.emit.validate.ContractPinError.structurally_wedged and
        cross-repo/inbox/2026-07-22-example-cockpit-repo-em-cockpit-contract-version-desync-wedges-emit-cadence.md.

Import safety: module-level imports are stdlib only.  All coordinator_core
imports are deferred inside main() so that ``import coordinator_core.invoke``
has no side effects.

DR backlink: docs/decisions/DR-215-coordinator-core-command-type-execution-model.md
Spec backlink: coordinator_core/invoke/__main__.py (this file) — chunk C5 remainder
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Callable, Optional, TextIO, Tuple

from coordinator_core.invoke.warm_miss import (  # noqa: F401 -- re-exported for existing importers
    WARM_BOOT_WAIT_SECS,
    _wait_for_warm_boot,
    _warm_boot_wait_deadline,
    _warm_miss_wait_secs,
    settle_warm_miss,
)


_COLD_BY_DESIGN_MARKER = "carries no engine build stamp"


def _remote_failover(msg: dict, *, popen=None) -> Optional[dict]:
    """Start a background remote retry of `msg` after the local engine failed; never blocks on ssh.

    Returns None to keep the local path (not remote-safe, `--allow-unstamped-dispatch`, hook
    context, a local-path param, no ssh box, or a launch failure on a compute-only op). Otherwise
    the envelope carries `remote_handle` (read with `remote_engine.background.read_handle`): for a
    phase-2 op it holds an `error` and the caller must return it without running the op locally,
    because the far run may mutate; for a compute-only op it holds no `result`/`error` and the
    local response stands with the handle attached. Never raises.
    """
    try:
        from coordinator_core.ipc import is_unstamped_dispatch_allowed

        if is_unstamped_dispatch_allowed():
            return None
        from coordinator_core.remote_engine import background, fallback, policy

        op = msg.get("method")
        if not isinstance(op, str) or not policy.remote_safe(op):
            return None
        params = msg.get("params")
        params = params if isinstance(params, dict) else {}
        if fallback.in_hook_context() or policy.carries_local_path(params):
            return None
        phase2 = policy.is_phase2_mutating(op)
        if phase2:
            from coordinator_core.group_em import box_registry

            if fallback.pick_box(box_registry.read_boxes(), box_registry.local_box_id()) is None:
                return None
        key = background.launch(op, params, popen=popen)
        envelope = {"jsonrpc": "2.0", "id": msg.get("id")}
        if key is None:
            if not phase2:
                return None
            envelope["error"] = {
                "code": -32603,
                "message": f"remote launch failed; {op} not run",
            }
            return envelope
        envelope["remote_handle"] = key
        if phase2:
            envelope["error"] = {
                "code": -32603,
                "message": (
                    f"{op} is running on a remote box in the background; it is not run locally. "
                    "Read the outcome from the handle; on an indeterminate outcome reconcile with "
                    "warm.request_status on the far box."
                ),
                "data": {"remote_handle": key, "pending": True},
            }
        print(
            f"[remote-engine] {op} retried remotely in the background; handle {key}.",
            file=sys.stderr,
        )
        return envelope
    except Exception:  # noqa: BLE001 - the local loud-pass path stays authoritative
        return None


def _attach_remote_handle(response: object, handle: Optional[str]) -> None:
    """Label a local response with the background retry's handle (also inside a dict result)."""
    if not handle or not isinstance(response, dict):
        return
    response["remote_handle"] = handle
    result = response.get("result")
    if isinstance(result, dict):
        result["remote_handle"] = handle


def _op_is_compute_only(msg: dict) -> bool:
    """A timed-out local op may still finish, so only a compute-only op is safe to rerun remotely."""
    try:
        from coordinator_core.authz.classification import OpClass, classify

        return classify(msg.get("method")) is OpClass.COMPUTE_ONLY
    except Exception:  # noqa: BLE001
        return False


def _settle_indeterminate_write(msg: dict, response: dict, poll_dispatch) -> Optional[dict]:
    """Settle a -32004 on a write op with ONE `warm.request_status` poll.

    Returns the completed reply, `None` (the poll proved the op never ran: the
    caller re-drives it cold once; the poll tombstones the key, so a late
    arrival of the original is refused), or `response` unchanged (unknown, a
    failed poll, a compute-only op, or a completion whose result was not kept:
    the reconcile hint prints and nothing is re-run).
    """
    try:
        error = response.get("error") if isinstance(response, dict) else None
        if not isinstance(error, dict) or error.get("code") != -32004 or _op_is_compute_only(msg):
            return response
        data = error.get("data")
        if not isinstance(data, dict) or data.get("reconcile") != "warm.request_status":
            return response
        key = data.get("dispatch_key")
        if not isinstance(key, str) or not key:
            return response
        params: dict = {"key": key}
        engine = {
            name: data[field]
            for name, field in (("pid", "engine_pid"), ("boot_ns", "engine_boot_ns"))
            if isinstance(data.get(field), int) and not isinstance(data.get(field), bool)
        }
        if engine:
            params["expect_engine"] = engine
        poll = poll_dispatch(
            {"jsonrpc": "2.0", "id": 2, "method": "warm.request_status", "params": params}
        )
        status = poll.get("result") if isinstance(poll, dict) else None
        if not isinstance(status, dict):
            return response
        state = status.get("state")
        if state == "finished" and status.get("outcome") == "result" and "result" in status:
            return {"jsonrpc": "2.0", "id": msg.get("id"), "result": status["result"]}
        if state == "not_received" and status.get("outcome") == "not-dispatched":
            print(
                f"[warm-client] {msg.get('method')} never reached the engine (key {key}); "
                "re-driving it cold once.",
                file=sys.stderr,
            )
            return None
    except Exception:  # noqa: BLE001 -- a failed reconcile leaves the hint path, never a re-run
        pass
    return response


def _retry_indeterminate_read(msg: dict, response: dict, try_warm_dispatch) -> Optional[dict]:
    """Settle a -32004 on a COMPUTE_ONLY op: one `warm.request_status` poll when keyed
    (a finished result is the reply), else ONE re-dispatch of the same frame whose
    reply is returned whatever it is. Never loops; any other op or code is returned unchanged."""
    try:
        error = response.get("error") if isinstance(response, dict) else None
        if not isinstance(error, dict) or error.get("code") != -32004 or not _op_is_compute_only(msg):
            return response
        data = error.get("data")
        key = data.get("dispatch_key") if isinstance(data, dict) else None
        if isinstance(key, str) and key and data.get("reconcile") == "warm.request_status":
            params: dict = {"key": key}
            engine = {
                name: data[field]
                for name, field in (("pid", "engine_pid"), ("boot_ns", "engine_boot_ns"))
                if isinstance(data.get(field), int) and not isinstance(data.get(field), bool)
            }
            if engine:
                params["expect_engine"] = engine
            try:
                poll = try_warm_dispatch(
                    {"jsonrpc": "2.0", "id": 2, "method": "warm.request_status", "params": params}
                )
            except Exception:  # noqa: BLE001 -- a failed poll falls through to the one re-dispatch
                poll = None
            status = poll.get("result") if isinstance(poll, dict) else None
            if (
                isinstance(status, dict)
                and status.get("state") == "finished"
                and status.get("outcome") == "result"
                and "result" in status
            ):
                return {"jsonrpc": "2.0", "id": msg.get("id"), "result": status["result"]}
        print(
            f"[warm-client] {msg.get('method')} indeterminate (-32004); re-dispatching the read once.",
            file=sys.stderr,
        )
        retried = try_warm_dispatch(msg)
        return retried if isinstance(retried, dict) else response
    except Exception:  # noqa: BLE001 -- a failed retry leaves the original -32004 reply
        return response


def _poll_status_or_response(msg: dict, response: Optional[dict]) -> Optional[dict]:
    """A `warm.request_status` poll for a well-formed key never leaves this CLI as an error envelope:
    an error reply (any transport or timeout code) becomes an `unknowable` status naming the error.
    A malformed key and every other op keep `response` unchanged."""
    try:
        if msg.get("method") != "warm.request_status" or not isinstance(response, dict):
            return response
        error = response.get("error")
        params = msg.get("params")
        key = (params.get("key") or params.get("dispatch_key")) if isinstance(params, dict) else None
        if not isinstance(error, dict) or not isinstance(key, str) or not key:
            return response
        return {
            "jsonrpc": "2.0",
            "id": response.get("id", msg.get("id")),
            "result": {
                "state": "unknowable",
                "reason": "poll-unanswered",
                "detail": {"error_code": error.get("code"), "error_message": str(error.get("message"))[:300]},
                "engine_boot_ns": None,
                "engine_pid": None,
            },
        }
    except Exception:  # noqa: BLE001 -- the backstop never fails the poll it backs
        return response


def _local_engine_unhealthy() -> bool:
    """True when the health probe failed for a permanent reason other than cold-by-design."""
    try:
        from coordinator_core.warm.client import last_cold_reason

        reason = last_cold_reason()
    except Exception:  # noqa: BLE001
        return False
    return bool(reason) and _COLD_BY_DESIGN_MARKER not in reason


def _is_cold_reach_timeout(response: object) -> bool:
    """True when `response` is the plain op-timed-out envelope of a compute-only cold dispatch."""
    if not isinstance(response, dict):
        return False
    error = response.get("error")
    if not isinstance(error, dict):
        return False
    from coordinator_core.ipc import INTERNAL_ERROR

    message = error.get("message")
    return (
        error.get("code") == INTERNAL_ERROR
        and isinstance(message, str)
        and message.startswith("op timed out after")
    )


def _mark_nag_emitted(repo_root) -> None:
    """Open the DIY-nag window once the advisory has been written out. Never raises."""
    try:
        from coordinator_core.session.op_dispatch_nag import mark_nag_emitted

        mark_nag_emitted(repo_root, _resolved_sid())
    except Exception:
        return


def _resolved_sid() -> Optional[str]:
    """Session id for a telemetry row, or None.

    A CPU sample that cannot be joined to a session cannot be ranked within one,
    which is what made the sink unable to answer "what does fire #1 of a session
    cost" in process time -- see `ipc._telemetry_sid`, the same resolve at the
    other four dispatch sites. Never raises: a null sid costs a row's
    joinability, a raise would cost the caller's dispatch.
    """
    try:
        from coordinator_core.session.core import resolve_session_id

        return resolve_session_id() or None
    except Exception:
        return None


_CALLER = "coordinator_core.invoke.__main__"
_TERMINAL_COMMIT_OPS = ("dispatch.land_run", "dispatch.terminal_commit")


def _record_dispatch_process_time(msg: dict, t_start: float, process_start: float) -> None:
    """Append one process-time sample for this module's cold dispatch branch.

    The brightline is stated in process time and spawn count, never wall clock,
    so an op whose only entry point is this module cannot be read against that
    budget at all until a sample lands here. Delegates every append-discipline
    concern -- kill switch, route stamping, repo-key resolution, one atomic
    append, never raises -- to `ipc.record_op_process_time`, exactly as the
    other four dispatch sites do; nothing about the sink's shape is re-derived.

    Never raises, and never delays the response: a telemetry failure on this
    path costs one missing row, never the caller's envelope. Imports are
    function-local because this runs only on the cold branch -- a warm hit
    returns before reaching it and must not pay for `ipc`'s import closure.
    """
    try:
        import time as _time

        from coordinator_core.ipc import (
            MEASUREMENT_SCOPE_PROCESS_WIDE,
            record_op_process_time,
            resolve_caller_cwd,
            resolve_request_repo,
        )

        method = msg.get("method") if isinstance(msg, dict) else None
        record_op_process_time(
            op=method if isinstance(method, str) else "<unknown>",
            process_ms=(_time.process_time() - process_start) * 1000.0,
            measurement_scope=MEASUREMENT_SCOPE_PROCESS_WIDE,
            source_path="invoke_cli",
            t_start=t_start,
            repo_root=resolve_request_repo(msg) or resolve_caller_cwd(msg),
            sid=_resolved_sid(),
            caller=_CALLER,
        )
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Argument parsing
# ---------------------------------------------------------------------------

_HELP_EPILOG = """\
Sending a mid-run revision to a warp run:
  coordinator-invoke workflow.revise '{"run_id": "<run id>", "verbatim": "<requirement>"}'
  params: run_id (required); verbatim (a requirement, adds a row); note (free text, no row);
  from (sending peer session); all_of_pm_ask (bool); out_of_scope (row ids, needs verbatim);
  withhold_paths ([{path, reason}]); add_paths ([repo-relative path]: write paths the run was not sized
  for; any outside its write set refuses); owned_red ([{nodeid, owner_run_id, reason?}]: failing tests another
  run owns); credit_chunks ([{chunk, evidence}]); build_only (bool);
  pre_existing ([{nodeid, reason}]: failing tests ruled red at base, not this run's);
  base_ref (git ref every premise check of the run's plan evaluates against);
  bind_plan (str: repo-relative path of an approved plan under docs/plans; takes only run_id and from);
  stop_after ("plan": park the run after planning; refused on a staged or halted run recorded XS; engine_ask.submit stop_after "none" clears it on resume);
  exit_criterion (str: replaces the exit criterion of the run's bound sizing);
  protest_pm_verbatim ({row_id, reasons}: replies the pm_verbatim_protest halt, changes no row); retract_note ({note_id, reason});
  retract_row ({row_id, reason}: withdraws one open, unclaimed revision row); claim (bool, records the ruling as work; needs verbatim).
  accept_partial ([{chunk, reason}]: rules PARTIAL chunks good enough to release their dependents);
  order_rows ([chunk id]: the plan rows a refire schedules first; [] clears);
  origin ("pm": the verbatim is the PM's own words) with turn ({session, ts}: the PM turn it cites);
  add_writes ([{chunk, path, reason}]: admits an edit already made into that plan row's writes, no new work);
  widen_row ([{chunk, path, reason}]: widens one open plan row's writes with a path not yet edited, witnessed;
  a closed row refuses);
  move_widened ({path, from, to, reason}: moves one widened path from one open plan row to another, witnessed;
  refuses a path the source never held, a closed row, the source's own planned write and a path another live
  run owns; combines with note only; briefs change at the next stage or resume);
  park_rows ([{row, reason}]: parks plan rows pending PM review; reason required);
  widened ([{row, path}]: adds a path to that plan row's writes);
  unwiden ([{row, reason}]: withdraws an open engine-written W<n> footprint row and its widen records; refuses
  any other row; combines with note only); ledger_verdict ({landed_sha, items}:
  closes a halted run as landed); halted (dict), inline_review (dict), objective_loop (dict):
  run-close payloads carried from the ask outcome.
  Full contract: coordinator-invoke workflow.revise --describe

Withdrawing a spooled ask (the refusal says "spooled as <spool_id>"):
  coordinator-invoke ask_spool.withdraw '{"spool_id": "<16 hex chars>", "reason": "<why>"}'
  params: spool_id (required); reason (required); repo_root (default: the caller's worktree).
  Only a pending entry is withdrawn; a claimed or minted one is reported by state.
  Full contract: coordinator-invoke ask_spool.withdraw --describe
"""


def _build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="coordinator_core.invoke",
        description="In-process dispatch of any registered coordinator_core op.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=_HELP_EPILOG,
    )
    p.add_argument(
        "op",
        nargs="?",
        default=None,
        help=(
            "JSON-RPC method name (e.g. coverage.gate, fleet.archive_completed_plans). "
            "Not required when --dump-op-timeouts is passed."
        ),
    )
    p.add_argument(
        "params_json",
        nargs="?",
        default=None,
        help=(
            "JSON object string of op params (default: '{}'). "
            "Mutually exclusive with --params-file."
        ),
    )
    p.add_argument(
        "--params-file",
        metavar="PATH",
        default=None,
        help=(
            "Read JSON object params from a file instead of argv, or from "
            "stdin when PATH is '-' (pair with a quoted heredoc: "
            "--params-file - <<'JSON'; blocks on stdin if invoked without a "
            "redirect). ARG_MAX-safe, quoting-immune (no payload byte can "
            "change how the shell parses the command), and decoded as "
            "explicit UTF-8 on both the stdin and file forms. "
            "Mutually exclusive with the positional params_json."
        ),
    )
    p.add_argument(
        "--from-task-output",
        metavar="PATH",
        default=None,
        help=(
            "dispatch.land_run (or legacy dispatch.terminal_commit) only: a Workflow task-output file, "
            "resolved against the caller's cwd and passed as "
            "params.task_output_path."
        ),
    )
    p.add_argument(
        "--repo",
        metavar="PATH",
        default=None,
        help=(
            "Repo root (absolute path). If omitted, resolved via "
            "coordinator_core.lifecycle.find_repo_root from cwd. "
            "Optional; implicit os.getcwd() fallback is prohibited. "
            "Refused (non-zero exit) on scope-none ops such as agent_pipe.send "
            "(DR-279)."
        ),
    )
    p.add_argument(
        "--dump-op-timeouts",
        action="store_true",
        default=False,
        help=(
            "Print the op-timeout-budget map as JSON to stdout and exit 0. "
            "No <op> required. Shape: {\"<op>\": <float>, ..., "
            "\"__default__\": <live DISPATCH_TIMEOUT_SECS>, "
            "\"__ceremony_budget__\": <ipc.CEREMONY_BUDGET_SECS>, "
            "\"__ceremony_mutation_read_deadline__\": <the unclamped transport "
            "deadline a delivered ceremony mutation is read for>}, with every "
            "ceremony op projected explicitly at its resolved wall deadline "
            "(\"__ceremony_budget__\" is a process-time bar). Takes priority "
            "over <op>: if both are passed, <op> is ignored."
        ),
    )
    p.add_argument(
        "--list",
        action="store_true",
        default=False,
        help="Print every registered op name, sorted, one per line, and exit 0.",
    )
    p.add_argument(
        "--describe",
        action="store_true",
        default=False,
        help=(
            "Print <op>'s handler docstring (params, result shape) and exit 0 "
            "without running the op. Exit 1 if <op> is not registered."
        ),
    )
    p.add_argument(
        "--bare",
        action="store_true",
        default=False,
        help=(
            "On SUCCESS only, print just the bare `result` object "
            "(json.dumps of response['result'], no jsonrpc/id envelope, no "
            "indentation) instead of the full JSON-RPC 2.0 response envelope. "
            "Lets a single-spawn caller (e.g. cc_invoke) consume stdout "
            "directly without a second process to strip the envelope. The "
            "error path is UNCHANGED — the full envelope is still printed on "
            "error, matching default behavior, since callers detect errors "
            "via exit code / stderr, never by parsing stdout after a nonzero "
            "exit. Default (flag absent) is byte-identical to pre-existing "
            "behavior."
        ),
    )
    p.add_argument(
        "--stream",
        action="store_true",
        help="workflow.fire_wait only: send stage events to stdout before the final receipt. "
             "By default, stage events go to stderr.",
    )
    p.add_argument(
        "--allow-unstamped-dispatch",
        action="store_true",
        default=False,
        help=(
            "Opt out of the dispatch-axis stamp gate (ipc.dispatch_message) "
            "for THIS invocation only, so an op runs against an unstamped "
            "(live working tree) engine root instead of being refused. For "
            "deliberate manual testing of engine changes ONLY -- typed per "
            "invocation, never inherited by a spawned child. Live ops must "
            "never pass this; it exists so a developer can test against "
            "their own edits before publishing them."
        ),
    )
    return p


# ---------------------------------------------------------------------------
# --dump-op-timeouts read-only surface
# ---------------------------------------------------------------------------

def _dump_op_timeouts() -> dict:
    """Build the op->timeout-budget JSON payload from the live dispatcher source of truth.

    Reads coordinator_core.ipc.OP_TIMEOUT_OVERRIDES and DISPATCH_TIMEOUT_SECS,
    the same module-level constant _timeout_for() falls back to. No second
    source of truth is introduced -- this is a read-only projection of the
    dispatcher's own timeout table, re-read live at call time rather than
    hardcoded, so a process started with an overridden
    COORDINATOR_DISPATCH_TIMEOUT_SECS env var reports the value it actually
    resolved to. OP_TIMEOUT_OVERRIDES itself is a MappingProxyType built once
    at ipc.py import as a value-snapshot of the private _OP_TIMEOUT_OVERRIDES
    dict _timeout_for() reads -- not a live view of it. Harmless while both are
    empty; a future dynamic mutation of the private table post-import would
    not appear in this dump even though _timeout_for() would see it.

    Ceremony ops are projected EXPLICITLY at their resolved wall deadline,
    `ipc._timeout_for(op)` (the dispatch backstop, 30s by default), rather than left
    to fall through to "__default__". Since 2026-10-12
    (state/rulings/2026-10-12-apm-ceremony-budget-process-time.md)
    `CEREMONY_BUDGET_SECS` is a process-time bar, so a caller sizing its kill ceiling
    off it would kill a healthy op that is merely slow on the wall clock.
    "__ceremony_budget__" is still emitted, as that process-time bar: a caller must
    not read it as a wall deadline. Every op the keying table knows about is emitted
    by name.

    `warm/client.py` reads the answer to a mutation it has already put on the wire
    for `ipc.mutation_read_deadline_for(op)` -- the TRANSPORT deadline, because the
    question there is whether the answer arrives rather than whether the op was fast.
    "__ceremony_mutation_read_deadline__" carries that number: see
    `cc_invoke._op_timeout_ceiling`, which takes the max of the two.

    MEMBERSHIP IS PUBLISHED, NOT RE-SPELLED, which is what the per-op
    "__ceremony__<op>" rows are for. `ipc.is_ceremony_method` is a UNION of three
    signals -- the `ceremony.` prefix, `_CEREMONY_PACKAGE_ALIASES`, and the owning
    module -- so `commit.exec_bit_change` and `review.snapshot_diff_and_head` are
    ceremony ops that do NOT carry the prefix. `cc_invoke::_is_ceremony_op` is a bare
    prefix test (it may not import `ipc`: that is an asyncio pull on the thin client's
    cold path), and it claimed the prefix was the contract. It is not, and the two
    alias ops were the proof: the client called them ordinary, sized their ceilings
    off a 2s budget, and killed itself at 4s while its own warm client read a
    delivered mutation for 30s -- the same defect as above, on two more ops, one of
    which commits. A row here is the engine ASSERTING membership; its value is that
    op's own transport deadline, so one row answers both questions and neither can
    drift from the resolver that produced it.

    The scalar remains for the case no per-op row can cover: a `ceremony.*` op this
    dump does not list at all (the projection is driven by `OP_KEY_SCOPE`, while
    `_timeout_for` prefix-matches anything). The caller bounds such an op by the
    prefix it CAN see plus these two reserved rows.

    Returns:
        dict -- {"<op>": <float>, ..., "__ceremony__<op>": <float>, ...,
        "__default__": <float>, "__ceremony_budget__": <float>,
        "__ceremony_mutation_read_deadline__": <float>,
        "__warm_miss_wait__": <float>}. "__default__" is the
        reserved key for the global runaway-guard fallback; "__ceremony__<op>"
        asserts `<op>` is a ceremony op and carries its transport read deadline.
    """
    from coordinator_core.ipc import (
        CEREMONY_BUDGET_SECS,
        OP_TIMEOUT_OVERRIDES,
        _resolve_dispatch_timeout_secs,
        _timeout_for,
        is_ceremony_method,
        mutation_read_deadline_for,
    )
    from coordinator_core.op_scopes import OP_KEY_SCOPE

    payload = dict(OP_TIMEOUT_OVERRIDES)
    for op in OP_KEY_SCOPE:
        if is_ceremony_method(op):
            payload[op] = _timeout_for(op)

    # Computed before the reserved rows are added so the loop only ever sees op names.
    ceremony_read_deadlines = {
        f"__ceremony__{op}": mutation_read_deadline_for(op)
        for op in payload
        if is_ceremony_method(op)
    }
    payload.update(ceremony_read_deadlines)

    # `_resolve_dispatch_timeout_secs()`, not the `DISPATCH_TIMEOUT_SECS` constant.
    # The constant is a plain 30.0 that no environment reaches; the resolver is the
    # sole `os.environ` seam and applies the narrow-only clamp, so it is what
    # `_timeout_for` and `mutation_read_deadline_for` actually fall back to. Dumping
    # the constant made this row the ONE number in the payload that ignored a
    # narrowing override -- `COORDINATOR_DISPATCH_TIMEOUT_SECS=0.5` published 30.0
    # here while every op resolved to 0.5, a 60x overstatement of the caller's
    # ceiling, and it contradicted this function's own "re-read live at call time"
    # docstring. A widening override cannot reach either number: the resolver clamps
    # it away before this line sees it.
    payload["__default__"] = _resolve_dispatch_timeout_secs()
    payload["__ceremony_budget__"] = CEREMONY_BUDGET_SECS
    # Resolved through a real ceremony method rather than stated as a constant, so
    # this row cannot drift from what `warm/client.py` will actually wait.
    payload["__ceremony_mutation_read_deadline__"] = mutation_read_deadline_for(
        "ceremony.commit_v2"
    )
    # Same reader, same inherited env as the real child; why it adds: `cc_invoke._op_timeout_ceiling`.
    payload["__warm_miss_wait__"] = _warm_miss_wait_secs()
    return payload


# ---------------------------------------------------------------------------
# Repo-root resolution
# ---------------------------------------------------------------------------

def _join_repo_path(cwd: str, raw: str) -> Path:
    """`raw` against the caller's cwd; another platform's absolute path is fatal, since the join would hide it."""
    from coordinator_core.ipc import foreign_platform_path_refusal, native_repo_path

    refusal = foreign_platform_path_refusal(raw)
    if refusal:
        _fatal_stderr(refusal)
    return Path(cwd, native_repo_path(raw)).resolve()


def _resolve_repo_root(repo_arg: Optional[str], cwd: str, params: Optional[dict] = None) -> Path:
    """Resolve repo_root from --repo arg or git rev-parse --show-toplevel.

    `cwd` is the CALLER's cwd (see `_dispatch_argv`'s docstring) — a relative
    `--repo` value is joined against it (`Path(cwd, repo_arg)`, which for an
    already-absolute `repo_arg` is equivalent to using `repo_arg` alone), and
    `find_repo_root(cwd)` resolves `git rev-parse --show-toplevel` against it
    explicitly, never against this process's own `os.getcwd()` — served warm,
    those two cwds are different processes' cwds entirely.

    With no --repo and a cwd outside any git tree, falls back to the params'
    `repo` field, then `cwd`, so a recipe run from anywhere still resolves.

    Negative-spec: implicit os.getcwd() fallback is PROHIBITED (AC-5 migration).
    If repo_root cannot be resolved, emits a JSON error envelope to stderr and
    exits non-zero — never silently defaults to a fallback path.

    Returns:
        Path — canonical, resolved repo root.
    """
    if repo_arg is not None:
        return _join_repo_path(cwd, repo_arg)

    # Explicit find_repo_root(cwd) — NOT a raw os.getcwd() use.
    from coordinator_core.lifecycle import find_repo_root  # deferred: no side effects at import time
    try:
        return find_repo_root(cwd)
    except RuntimeError as exc:
        for field in ("repo", "cwd"):
            value = (params or {}).get(field)
            if isinstance(value, str) and value:
                return _join_repo_path(cwd, value)
        _fatal_stderr(
            f"repo_root unresolvable: not inside a git working tree and --repo was not "
            f"provided. Run from a git repo or pass --repo <path>. Detail: {exc}"
        )
        raise AssertionError("unreachable — _fatal_stderr always raises")


# ---------------------------------------------------------------------------
# Params parsing
# ---------------------------------------------------------------------------


def _invalid_params_message(text: str, exc: json.JSONDecodeError) -> str:
    """Name the offending char and its neighbourhood; a bare JSONDecodeError gives only a column.

    A shell that re-quotes inline JSON (PowerShell, cmd) corrupts the payload before this
    parse, and the column alone cannot tell the caller whether the quote, a backslash or a
    truncation broke it. `repr` keeps an invisible char (BOM, NUL) visible.
    """
    pos = exc.pos
    found = repr(text[pos]) if pos < len(text) else "end of input"
    near = repr(text[max(0, pos - 40) : pos + 40])
    # _loads_params repairs lone backslashes, then re-raises the ORIGINAL error when the retry
    # still fails; a value ending in one backslash is the repair-proof cause, because `\"` is
    # a valid escape that swallows the closing quote.
    swallowed = re.search(r'\\"\s*[,}\]:]', text)
    hint = (
        f" The `\\\"` at char {swallowed.start()} escapes the closing quote; double a path's final backslash."
        if swallowed
        else ""
    )
    return (
        f"Invalid params_json: {exc.msg} at char {pos} (line {exc.lineno} column {exc.colno}), "
        f"found {found}, near {near}.{hint} A shell re-quotes inline JSON; write the object to a "
        "file and pass --params-file <path>."
    )


# A backslash plus the escape JSON defines for it, else a lone backslash. A single-letter
# control escape followed by an ASCII alphanumeric is group 1: a path separator, not a control.
_BACKSLASH_RE = re.compile(r'\\(?:([bfnrt])(?=[A-Za-z0-9])|["\\/bfnrt]|u[0-9a-fA-F]{4})|\\')


def _repair_backslash(m: "re.Match[str]") -> str:
    # Trap: in a payload already carrying an invalid escape, a real `\n` before a letter (`a\nB`) reads as a path.
    if len(m.group(0)) == 1 or m.group(1):
        return "\\\\" + (m.group(1) or "")
    return m.group(0)


def _loads_params(text: str) -> Any:
    """json.loads `text`, tolerating lone backslashes in a Windows-path string value.

    Strict parse first, so valid JSON keeps its meaning byte-for-byte. Only when
    that fails on an invalid escape does the repair retry run: the payload has
    proved it carries unescaped paths, so every backslash that does not start a
    valid JSON escape is doubled, and so is `\\b \\f \\n \\r \\t` directly followed by
    an ASCII letter or digit (`\\research`, `\\new`), a path separator. `\\\\`, `\\"`,
    `\\/`, `\\uXXXX` and a control escape followed by anything else keep their JSON
    meaning. Any other failure, or a retry that still fails, raises the ORIGINAL
    error. A strictly valid payload is never repaired, so a path made only of valid
    escapes still decodes as JSON defines it.
    """
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        if "escape" not in exc.msg:
            raise
        repaired = _BACKSLASH_RE.sub(_repair_backslash, text)
        try:
            return json.loads(repaired)
        except json.JSONDecodeError:
            raise exc from None


# ---------------------------------------------------------------------------
# Fatal error helper
# ---------------------------------------------------------------------------

_DEFER_PARAMS_RE = re.compile(r"^defer-params-[0-9a-f]+\.json$")


def _relay_params_file_missing(params_file: str, repo: Optional[str], cwd: str) -> Optional[str]:
    """Return a relay-argv-mismatch message when a missing defer-params file has a twin under scratch/warp/, else the unknown-expected message; None for any other path."""
    name = Path(str(params_file).replace("\\", "/")).name
    if not _DEFER_PARAMS_RE.match(name):
        return None
    from coordinator_core.ops.dispatch_emit import relay_argv

    base = Path(cwd, repo) if repo else Path(cwd)
    expected: Optional[str] = None
    for root in [base, *list(base.parents)[:8]]:
        twin = root / "scratch" / "warp" / name
        if twin.is_file():
            expected = twin.resolve().as_posix()
            break
    return relay_argv.missing_message(str(params_file), expected) + ". Not dispatched; nothing ran."


def _fatal_stderr(message: str) -> None:
    """Emit a JSON-RPC 2.0 error envelope to stderr and raise SystemExit(1).

    Used for pre-dispatch failures (bad args, unresolvable repo_root) so that
    callers can distinguish infrastructure errors (stderr, exit 1) from op-level
    errors (stdout, exit 1 with a JSON-RPC error response).

    Raises SystemExit(1) rather than calling os._exit(1) directly: this
    function runs under `_dispatch_argv`'s stdout/stderr redirect (both on
    the real CLI path via `main()` and on the served path via
    `coordinator_core.ops.invoke_from_argv`), so `print(..., file=sys.stderr)`
    above already writes into that capture. `_dispatch_argv` is the sole
    place that turns a SystemExit into a real process exit (only when it IS
    the real process, i.e. from `main()`) or into a returned exit_code
    (when served). Calling os._exit() here would kill the long-lived warm
    server process outright on any served pre-dispatch failure.
    """
    payload = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": None,
            "error": {"code": -32603, "message": message},
        },
        separators=(",", ":"),
    )
    print(payload, file=sys.stderr)
    sys.stderr.flush()
    raise SystemExit(1)


def _in_band_failure_line(response: dict, method: object, prior_stderr: str) -> Optional[str]:
    """Return the stderr line that names a result-level failure, or None.

    A JSON-RPC success whose result carries a nonzero integer `exit_code` exits
    the process 0 (`_exit_code_for_response`), and the wire envelope has no
    reason field, so a caller that parses stdout alone sees the failure as an
    empty result. The reason is the first non-empty string of `result.error`
    then `result.message`, else the last non-empty line already on stderr; it
    is folded into this line so the failure and its cause arrive together.
    The envelope and the exit code are not changed.
    """
    result = response.get("result")
    if not isinstance(result, dict):
        return None
    fire_error = _submit_fire_error(method, result)
    if fire_error:
        return f"[invoke] {method} launch unconfirmed for run {result.get('run_id')}: {fire_error}"
    if _is_fire_status_lookup_failure(method, result):
        return (
            f"[invoke] {method} LOOKUP FAILED with process exit 1: fire "
            f"{result.get('fire_id')} not found"
        )
    refused = _refusal_code(result) if method in _REFUSAL_FAILS_PROCESS else None
    if refused is not None:
        reason = result.get("reason")
        text = reason.strip() if isinstance(reason, str) and reason.strip() else "no reason given"
        return f"[invoke] {method} REFUSED ({refused}) with process exit 1. Reason (result.reason): {text}"
    code = result.get("exit_code")
    has_error = _result_error_text(result) is not None
    found_status = _is_fire_status_found(method, result)
    if isinstance(code, bool) or not isinstance(code, int) or code == 0:
        if has_error:
            return (
                f"[invoke] {method} FAILED in-band: result carries an error with "
                f"process exit {0 if found_status else 1}. Reason (result.error): {_result_error_text(result)}"
            )
        return None
    proc = 0 if found_status else (1 if has_error or method in _IN_BAND_EXIT_FAILS_PROCESS else 0)
    if result.get("committed") is True:
        why = next((result[f].strip() for f in ("error", "message", "reason", "halted")
                    if isinstance(result.get(f), str) and result[f].strip()), "none given")
        return (
            f"[invoke] {method} COMMITTED {result.get('sha') or '(sha not reported)'} with result "
            f"exit_code={code} and process exit {proc}. Reason for the nonzero code: {why}"
        )
    for field in ("error", "message", "reason"):
        value = result.get(field)
        if isinstance(value, str) and value.strip():
            return (
                f"[invoke] {method} FAILED in-band: result exit_code={code} with "
                f"process exit {proc}. Reason (result.{field}): {value.strip()}"
            )
    lines = [ln.strip() for ln in prior_stderr.splitlines() if ln.strip()]
    reason = lines[-1] if lines else "no reason was written to stderr"
    return (
        f"[invoke] {method} FAILED in-band: result exit_code={code} with process "
        f"exit {proc}; the stdout JSON carries no reason. Reason: {reason}"
    )


#: Ops whose nonzero in-band `result.exit_code` (a refusal or a partial
#: delivery) is a process failure; for every other op that alone keeps exit 0
#: on a JSON-RPC success, unless the result carries a non-empty top-level `error`.
_IN_BAND_EXIT_FAILS_PROCESS = frozenset({"memo.send", "workflow.fire_wait"})


#: Ops whose gate refusal (`{"refused": code, "reason": ...}`, no `exit_code`) is a
#: process failure; for every other op a refusal alone keeps exit 0, unless the
#: result carries a non-empty top-level `error`.
_REFUSAL_FAILS_PROCESS = frozenset({"engine_ask.submit"})


def _result_error_text(result: object) -> Optional[str]:
    """The non-empty top-level `error` of a dict result as text, else None.

    A blank string, an empty container, None and False are no error.
    """
    if not isinstance(result, dict):
        return None
    error = result.get("error")
    if isinstance(error, str):
        return error.strip() or None
    if isinstance(error, (dict, list, tuple)) and error:
        return json.dumps(error, ensure_ascii=False, default=str)
    return None


def _is_fire_status_lookup_failure(method: object, result: object) -> bool:
    """True for a `workflow.fire_status` reply naming no fire (`found: false`).

    A lookup failure exits 1; a found fire that itself failed exits 0 with its
    `exit_code` and outcome in the payload and an in-band FAILED line on stderr.
    """
    return method == "workflow.fire_status" and isinstance(result, dict) and result.get("found") is False


def _is_fire_status_found(method: object, result: object) -> bool:
    """True for a `workflow.fire_status` reply naming a found fire (`found: true`).

    A found fire's status read is a successful read and exits 0 whatever the
    fire's own outcome, with or without a top-level `result.error`.
    """
    return method == "workflow.fire_status" and isinstance(result, dict) and result.get("found") is True


def _submit_fire_error(method: object, result: object) -> Optional[str]:
    """Preserve a minted handoff on stdout while signalling launch failure."""
    if method == "engine_ask.submit" and isinstance(result, dict):
        error = result.get("fire_error")
        if isinstance(error, str) and error.strip():
            return error.strip()
    return None


def _refusal_code(result: object) -> Optional[str]:
    """The `refused` code of a gate-refusal result (`{"refused": code, "reason": ...}`), else None.

    Callers gate on `_REFUSAL_FAILS_PROCESS`.
    """
    if not isinstance(result, dict):
        return None
    code = result.get("refused")
    return code if isinstance(code, str) and code else None


def _exit_code_for_response(
    response: dict, structural_pin_error_code: int, method: object = None
) -> int:
    """Select the process exit code for a completed JSON-RPC response.

    Pure/testable in-process (unlike main(), which os._exit()s and can only be
    regression-tested via subprocess — see test_invoke_main.py's module docstring).

    0 — no 'error' key (success), except a result dict carrying a non-empty
        top-level `error` (any op), and a `method` in `_IN_BAND_EXIT_FAILS_PROCESS`
        whose result carries a nonzero integer `exit_code`: those exit 1.
    2 — 'error' present and error.code == structural_pin_error_code (STRUCTURAL_PIN_ERROR)
        — a structurally-wedged contract-pin failure; see the module docstring's
        "Exit codes" section for why this is distinct from the generic exit 1.
    1 — any other error, including a submit that minted but reported a fire error.
    """
    error = response.get("error")
    if error is None:
        result = response.get("result")
        if _is_fire_status_found(method, result):
            return 0
        if _result_error_text(result) is not None:
            return 1
        if _submit_fire_error(method, result):
            return 1
        if method in _REFUSAL_FAILS_PROCESS and _refusal_code(result) is not None:
            return 1
        if _is_fire_status_lookup_failure(method, result):
            return 1
        if method in _IN_BAND_EXIT_FAILS_PROCESS:
            code = result.get("exit_code") if isinstance(result, dict) else None
            if isinstance(code, int) and not isinstance(code, bool) and code != 0:
                return 1
        return 0
    if isinstance(error, dict) and error.get("code") == structural_pin_error_code:
        return 2
    return 1


# ---------------------------------------------------------------------------
# workflow.fire_wait — the blocking loop lives in this cold client only
# ---------------------------------------------------------------------------

_FIRE_WAIT_OP = "workflow.fire_wait"
_FIRE_WAIT_POLL_DEFAULT_S = 5.0
_FIRE_WAIT_POLL_MIN_S = 1.0
_FIRE_WAIT_POLL_MAX_S = 60.0


class FireWaitNotWarmServedError(RuntimeError):
    """Raised on the warm server's `invoke.from_argv` leg for `workflow.fire_wait`.

    `entrypoint_not_warm_loadable` makes `ipc._handler_exception_error` answer -32007,
    which the native door reads as provably undispatched and re-runs this CLI cold in
    the caller's own process, where sleeping holds no engine worker.
    """

    entrypoint_not_warm_loadable = True


def _fire_wait_poll_interval(params: dict) -> float:
    raw = params.get("poll_interval_s")
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return _FIRE_WAIT_POLL_DEFAULT_S
    return float(min(max(raw, _FIRE_WAIT_POLL_MIN_S), _FIRE_WAIT_POLL_MAX_S))


def _stage_event(result: dict) -> Optional[dict]:
    """The `{"event": "stage"}` line for one fire_wait reply, or None when it names no run.

    A `found: false` reply is a failed lookup (`lookup: "error: ..."`); a found fire carries
    `lookup: "ok"` and, for an observed failed fire, `terminal_outcome: "failed"`.
    """
    view = result.get("run_view")
    view = view if isinstance(view, dict) else {}
    if result.get("found") is False:
        reason = result.get("reason")
        lookup = f"error: {reason}" if isinstance(reason, str) and reason else "error: fire not found"
    elif view:
        lookup = "ok"
    else:
        return None
    return {
        "event": "stage",
        "lookup": lookup,
        "fire_id": view.get("fire_id") or result.get("fire_id"),
        "run_id": view.get("run_id"),
        "stage": view.get("stage"),
        "phase": view.get("phase"),
        "freshness": view.get("freshness"),
        "terminal_outcome": view.get("terminal_outcome"),
        "next_action": view.get("next_action"),
        "observed_at": view.get("observed_at"),
    }


def _write_stage_line(event: dict, stream: TextIO | None = None) -> None:
    stream = stream if stream is not None else sys.stderr
    try:
        stream.write(json.dumps(event, ensure_ascii=False) + "\n")
        stream.flush()
    except (OSError, UnicodeError):
        pass


def _stage_line_and_title(repo_cwd: str, stage_stream: TextIO | None = None) -> Callable[[dict], None]:
    """`on_transition` for a CLI wait: the stage line, then a title refresh only when `CODEX_SESSION_ID` is set."""

    def on_transition(event: dict) -> None:
        _write_stage_line(event, stage_stream)
        sid = os.environ.get("CODEX_SESSION_ID")
        if not sid:
            return
        try:
            from coordinator_core.codex_status import hook
            from coordinator_core.tui_status.session_status import SessionStatusStore

            binding = SessionStatusStore().bound_run(sid, Path(repo_cwd))
            if binding and binding[2] and binding[1:] == (event.get("run_id"), event.get("fire_id")):
                hook.refresh_on_change(event, repo_cwd)
        except Exception:  # noqa: BLE001 -- a title failure never fails the wait
            pass

    return on_transition


def _wait_for_fire(
    msg: dict,
    *,
    dispatch_tick=None,
    sleep=None,
    monotonic=None,
    on_transition=None,
) -> Tuple[dict, Optional[int]]:
    """Re-dispatch the non-blocking `workflow.fire_wait` read until the fire exits.

    Returns ``(response, exit_code)``: exit 1 on ``timed_out`` or
    ``found: false``; ``exit_code`` is None for a terminal result or an error envelope
    (the caller's usual exit-code mapping applies). Each tick is one in-process
    dispatch; the client deadline is ``timeout_s`` of ``time.monotonic()`` from the
    first tick, a backstop for a record with no start stamp.

    ``on_transition(event)`` is called with a `{"event": "stage", ...}` dict on the first
    tick (so a restarted wait names the current stage first) and on every later tick whose
    `(stage, phase, freshness)` differs. ``event["lookup"]`` is `ok` for a found fire and
    `error: <reason>` for a failed lookup, so an unknown fire is told apart from an
    observed failed one (`terminal_outcome`). The default writes transitions to stderr.
    """
    import time as _time

    on_transition = on_transition or _write_stage_line
    last_view = None
    seen_first = False
    sleep = sleep or _time.sleep
    monotonic = monotonic or _time.monotonic
    interval = _fire_wait_poll_interval(msg.get("params") or {})
    loop = None
    if dispatch_tick is None:
        import asyncio

        from coordinator_core.invoke.dispatch import dispatch_message

        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

        def dispatch_tick(tick_msg: dict) -> dict:
            relay = io.StringIO()
            try:
                with contextlib.redirect_stdout(relay):
                    return loop.run_until_complete(dispatch_message(tick_msg, caller=_CALLER))
            finally:
                captured = relay.getvalue()
                if captured:
                    try:
                        sys.stderr.write(captured)
                    except OSError:
                        pass

    started = monotonic()
    try:
        while True:
            response = dispatch_tick(msg)
            result = response.get("result") if isinstance(response, dict) else None
            if not isinstance(result, dict):
                return response, None
            event = _stage_event(result)
            if event is not None:
                view = (event["lookup"], event["stage"], event["phase"], event["freshness"], event["terminal_outcome"])
                if not seen_first or view != last_view:
                    seen_first, last_view = True, view
                    on_transition(event)
            if result.get("found") is False or result.get("state") == "never_started":
                return response, 1
            if result.get("state") == "exited":
                # The wait handler supplies a failure reason even when the driver left no exit code.
                return response, 1 if result.get("reason") else None
            timeout_s = result.get("timeout_s")
            remaining = None
            if isinstance(timeout_s, (int, float)) and not isinstance(timeout_s, bool):
                remaining = timeout_s - (monotonic() - started)
            if result.get("timed_out") or (remaining is not None and remaining <= 0):
                result["timed_out"] = True
                return response, 1
            sleep(interval if remaining is None else max(0.0, min(interval, remaining)))
    finally:
        if loop is not None:
            loop.close()
            asyncio.set_event_loop(None)


# ---------------------------------------------------------------------------
# Reusable core — argv in, (stdout, stderr, exit_code) out
# ---------------------------------------------------------------------------

def _dispatch_argv(
    argv: list, cwd: str, *, allow_warm: bool = True, stage_stderr: TextIO | None = None,
    stage_stdout: TextIO | None = None,
) -> Tuple[str, str, int]:
    """Parse `argv`, dispatch the named op in-process, return (stdout, stderr, exit_code).

    The served-callable core behind BOTH `main()` (real CLI process,
    `python -m coordinator_core.invoke <argv...>`) and the warm server's
    `invoke.from_argv` op (`coordinator_core/ops/invoke_from_argv.py`) — the
    native door's server-side entrypoint (docs/reference — see that op
    module's docstring). Extracted so the door relays raw argv to the
    server and the server does the SAME argv-parsing/dispatch/response-
    render this CLI has always done, rather than a second parser silently
    diverging from this one.

    Never touches `sys.argv`, never calls `os.getcwd()` (uses `cwd`
    EXPLICITLY everywhere a cwd is needed — repo_root resolution, a
    relative `--repo`/`--params-file` value, the `_caller_cwd` telemetry
    stamp), buffers output unless the CLI supplies a live stage
    stream for fire-wait transitions, and never calls
    `os._exit()` or terminates the process. This matters beyond testability:
    served from inside the long-lived warm server process, "the caller's
    cwd" is the DOOR's cwd (the `cwd` argument), never this function's own
    process cwd — getting that wrong corrupts repo-scope resolution and the
    op-latency telemetry denominator for every other request that process
    ever serves. See the `_caller_cwd`/`_origin_worktree` comments below.

    `allow_warm=False` (used by `invoke.from_argv`) skips the warm-pipe
    preamble entirely and goes straight to cold in-process dispatch — a
    request already being served BY the warm server has no business
    dialing a pipe back into itself. This is a divergence in INTERNAL PATH
    only: the warm preamble's own contract is "transparent to the response"
    (any live server serves the identical dispatch_message() result a cold
    call would), so output stays byte-identical either way; `allow_warm`
    exists purely to avoid a pointless (and, single-threaded-accept-loop
    dependent, possibly self-blocking) extra IPC hop. `main()` always calls
    this with the default `allow_warm=True`, preserving the CLI's existing
    warm-then-cold behavior unchanged.

    Every early-exit point below (`_fatal_stderr`, `parser.error`,
    `--dump-op-timeouts`, the final success/error print) raises
    `SystemExit` — argparse's own error paths already do, so catching
    `SystemExit` once here, at this function's boundary, uniformly converts
    every process-exit intent (ours and argparse's) into a returned
    `exit_code` instead of actually exiting.
    """
    stdout_buf = io.StringIO()
    stderr_buf = io.StringIO()
    with contextlib.redirect_stdout(stdout_buf), contextlib.redirect_stderr(stderr_buf):
        try:
            _dispatch_argv_body(
                argv, cwd, allow_warm=allow_warm, stage_stderr=stage_stderr, stage_stdout=stage_stdout,
            )
        except SystemExit as exc:
            code = exc.code
            if code is None:
                code = 0
            elif not isinstance(code, int):
                # argparse's own error() passes a message string here on some
                # paths; treat anything non-int as a generic failure exit,
                # matching the process-level `python` interpreter's own
                # coercion of a non-int SystemExit.code to exit status 1.
                code = 1
            return stdout_buf.getvalue(), stderr_buf.getvalue(), code
    raise AssertionError("_dispatch_argv_body must always raise SystemExit")


def _dispatch_argv_body(
    argv: list, cwd: str, *, allow_warm: bool, stage_stderr: TextIO | None = None,
    stage_stdout: TextIO | None = None,
) -> None:
    """Parse args, build JSON-RPC request, dispatch in-process, print result.

    Always exits via `raise SystemExit(<code>)` — never returns normally.
    Runs under `_dispatch_argv`'s stdout/stderr redirect; every `print()`
    and `sys.stderr.write()` below lands in that capture, not the real
    streams.
    """
    parser = _build_arg_parser()
    # `op` and `params_json` are both optional positionals, so plain parse_args
    # stops consuming positionals at the first flag: `<op> --bare <params>` loses
    # the params to "unrecognized arguments". parse_intermixed_args resolves the
    # positionals after the flags instead, which every argument here supports --
    # none uses nargs=REMAINDER or a subparser, the two shapes it refuses.
    args = parser.parse_intermixed_args(argv)

    if args.list:
        from coordinator_core.ops._registry_map import OP_MODULE_MAP

        sys.stdout.write("".join(f"{name}\n" for name in sorted(OP_MODULE_MAP)))
        sys.stdout.flush()
        raise SystemExit(0)

    if args.describe:
        if args.op is None:
            parser.error("--describe requires <op>")
        from coordinator_core.contract.op_contract import build_contract
        from coordinator_core.ipc import get_op_handler

        try:
            handler = get_op_handler(args.op)
        except Exception:  # noqa: BLE001 -- suspended/killed op reads as unavailable
            handler = None
        if handler is None:
            _fatal_stderr(f"--describe: op {args.op!r} is not registered (see --list)")
        try:
            contract = build_contract(args.op)
        except LookupError as exc:
            _fatal_stderr(f"--describe: no contract for op {args.op!r}: {exc} (see --list)")
        sys.stdout.write(json.dumps(contract.to_dict(), indent=2, sort_keys=True) + "\n")
        sys.stdout.flush()
        raise SystemExit(0)

    # --allow-unstamped-dispatch: process-local, per-invocation opt-out of
    # ipc.dispatch_message's stamp gate (state/handoffs/2026-08-21_103635_
    # reaching-the-warm-engine.md). Deliberately set here, AFTER argparse,
    # never via an environment variable -- see ipc.allow_unstamped_dispatch's
    # own docstring for why an env var is the wrong shape (inherited by every
    # subprocess this process might itself spawn, silently disarming the
    # gate somewhere nobody intended). Import kept local: this module's own
    # "no eager coordinator_core.ops import" discipline (see the warm
    # preamble's own comment below) still applies, and `ipc` is already
    # imported a few lines down for `dispatch_message` regardless.
    if args.allow_unstamped_dispatch:
        from coordinator_core.ipc import allow_unstamped_dispatch

        allow_unstamped_dispatch()
    else:
        from coordinator_core.ipc import allow_unstamped_dispatch_under_pytest

        allow_unstamped_dispatch_under_pytest()

    # 0. --dump-op-timeouts short-circuit -- read-only, no op dispatch, no
    #    repo_root resolution, no params parsing. Runs BEFORE the op-required
    #    check below since this is the one flag that makes <op> optional.
    if args.dump_op_timeouts:
        # Match every other pre-dispatch failure
        # path's _fatal_stderr contract instead of letting an import/build
        # failure surface as a raw Python traceback.
        try:
            payload = _dump_op_timeouts()
        except Exception as exc:
            _fatal_stderr(f"--dump-op-timeouts failed: {exc}")
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        sys.stdout.flush()
        raise SystemExit(0)

    if args.op is None:
        parser.error("the following arguments are required: op (unless --dump-op-timeouts is passed)")
    if args.stream and args.op != _FIRE_WAIT_OP:
        parser.error(f"--stream requires {_FIRE_WAIT_OP}")

    # 1. Resolve params JSON source — --params-file, positional argv, or default '{}'.
    #    Mutually exclusive: a large params payload (e.g. ceremony.wsc_commit's
    #    resolved_state round-trip) overflows argv ARG_MAX on some platforms
    #    (notably Windows/msys, ~32KB); --params-file is the ARG_MAX-immune path.
    if args.params_file is not None and args.params_json is not None:
        _fatal_stderr(
            "--params-file and positional params_json are mutually exclusive"
        )

    if args.params_file is not None:
        # `-` reads stdin: the quoting-immune transport. A params payload
        # carrying an apostrophe (a commit message saying "C1's half") breaks
        # a single-quoted argv payload at the SHELL, before this process is
        # reached — bash ends the quoted span at the apostrophe and the rest
        # of the payload becomes unquoted shell text, so any `(`/`)` in it is
        # a syntax error and anything else is silently re-tokenized. A quoted
        # heredoc (`--params-file - <<'JSON'`) has no interpolation and no
        # quote sensitivity, so no payload byte can change how the shell
        # parses the command. Also ARG_MAX-immune, like the file path form,
        # and needs no temp file to clean up.
        if args.params_file == "-":
            # Decode the raw stdin bytes as UTF-8
            # explicitly, matching the file branch below, instead of
            # sys.stdin.read() (which decodes via locale.getpreferredencoding()).
            # On Windows, a redirected pipe/heredoc stdin resolves that to the
            # ANSI code page (commonly cp1252), a single-byte codec that maps
            # almost every byte to SOME character — so a UTF-8-encoded
            # multi-byte payload (an em dash, a curly quote, non-Latin text)
            # does not raise a decode error, it silently decodes to the WRONG
            # characters, which is still syntactically valid JSON and
            # dispatches without error. That is worse than the loud
            # shell-quoting failure this transport exists to replace.
            #
            # THE STREAM CAN BE ABSENT ENTIRELY, AND THAT IS NOT AN OSError.
            # Why this route lands here with no stdin to read:
            # door_core.h :: door_argv_declares_params_stdin (the full
            # pythonw / AttributeError / -32603 / -32004 causal chain lives
            # there, once).
            #
            # SITE-SPECIFIC: a current door decides this route pre-delivery
            # and falls through cold before this branch ever runs, so this
            # refusal fires only for an OLDER door image -- already
            # installed on peer machines, refreshed only by a publish round
            # -- which still delivers the request warm. What that caller
            # gets is a pre-dispatch error naming the cause, which is
            # provably undispatched, in place of the indeterminate verdict
            # this branch replaces.
            # TWO REVIEWERS DISAGREED ON THE `.buffer` LIMB; IT STAYS.
            # overengineering-reviewer had it dropped as covering no named
            # caller, which was true of this diff. code-reviewer then named
            # the shapes it does cover -- `io.StringIO`, an embedding host's
            # stream wrapper -- and the asymmetry decides it: a text stream
            # standing in for `sys.stdin` raises `AttributeError` here, which
            # this branch's own `except` does not catch, and that is
            # precisely the escape-as--32603 path the refusal exists to
            # close. A guard against the failure class costs one `getattr`;
            # reopening the class costs a caller an indeterminate verdict
            # about a mutation that never ran.
            stdin_stream = getattr(sys, "stdin", None)
            if stdin_stream is None or getattr(stdin_stream, "buffer", None) is None:
                _fatal_stderr(
                    "--params-file - has no stdin to read in this process. The "
                    "payload is bound to the calling process's stdin and does not "
                    "cross the warm door's wire. Pass --params-file <path>, or the "
                    "positional params JSON."
                )
            try:
                params_json_str = stdin_stream.buffer.read().decode("utf-8-sig")
            except (OSError, UnicodeDecodeError) as exc:
                _fatal_stderr(f"Cannot read params JSON from stdin: {exc}")
        else:
            # Relative to `cwd` (the caller's cwd) — NOT this process's own
            # os.getcwd(), which is meaningless when served warm.
            try:
                try:
                    params_json_str = Path(cwd, args.params_file).read_text(encoding="utf-8-sig")
                except FileNotFoundError:
                    from coordinator_core.ops.dispatch_emit import terminal_commit_params_channel

                    found = terminal_commit_params_channel.find_existing(args.params_file, cwd)
                    if found is None:
                        recover_run = terminal_commit_params_channel.canonical_run_id(args.params_file)
                        recover_root = terminal_commit_params_channel.repo_root_of(args.params_file, cwd)
                        if recover_run is not None and recover_root is not None:
                            found = terminal_commit_params_channel.recover_params(recover_root, recover_run)
                        if found is None:
                            raise
                        print(
                            f"params file for run {recover_run} was absent; recovered it from the run's recorded land params or its spawn prompt.",
                            file=sys.stderr,
                        )
                    params_json_str = found.read_text(encoding="utf-8-sig")
            except FileNotFoundError as exc:
                from coordinator_core.ops.dispatch_emit import terminal_commit_params_channel

                _relay_missing = _relay_params_file_missing(args.params_file, args.repo, cwd)
                if _relay_missing:
                    _fatal_stderr(_relay_missing)
                diagnosis = terminal_commit_params_channel.missing_file_diagnosis(
                    args.params_file, cwd
                )
                _fatal_stderr(
                    diagnosis
                    or f"Cannot read --params-file {args.params_file!r}: {exc}"
                )
            except (OSError, UnicodeDecodeError) as exc:
                _fatal_stderr(f"Cannot read --params-file {args.params_file!r}: {exc}")
    elif args.params_json is not None:
        params_json_str = args.params_json
    else:
        params_json_str = "{}"

    if (
        args.op in _TERMINAL_COMMIT_OPS
        and args.from_task_output is None
        and params_json_str.strip() in ("", "{}")
    ):
        from coordinator_core.ops.dispatch_emit import terminal_commit_params_channel as _tcpc

        message = (
            f"{args.op} params are empty; missing: "
            + ", ".join(_tcpc.REQUIRED_STR_KEYS)
            + ". Not dispatched; nothing committed."
        )
        if (
            args.params_file not in (None, "-")
            and _tcpc.is_canonical_params_path(args.params_file)
        ):
            message += (
                f" The params file {args.params_file} is empty."
            )
        _fatal_stderr(message)

    # 2. Parse params JSON — must be a JSON object. Blank text for
    #    dispatch.terminal_commit is an empty dict, refused after the
    #    --from-task-output merge below.
    try:
        if args.op == "dispatch.terminal_commit" and not params_json_str.strip():
            params = {}
        else:
            params = _loads_params(params_json_str)
    except json.JSONDecodeError as exc:
        _fatal_stderr(_invalid_params_message(params_json_str, exc))

    if not isinstance(params, dict):
        _fatal_stderr(
            f"params_json must be a JSON object (dict); got {type(params).__name__}"
        )

    relay_stamp: Optional[dict] = None
    from coordinator_core.ops.dispatch_emit import relay_argv as _relay_argv

    if _relay_argv.EXPECT_KEY in params:
        _relay_received = args.params_file if args.params_file not in (None, "-") else None
        _relay_mismatch = _relay_argv.verify(params, _relay_received, cwd)
        if _relay_mismatch:
            _fatal_stderr(f"{_relay_mismatch}. Not dispatched; nothing ran.")
        _relay_block = params.pop(_relay_argv.EXPECT_KEY)
        if not isinstance(_relay_block, dict):
            _relay_block = {}
        relay_stamp = {
            "verdict": "MATCH",
            "params_file": _relay_block.get("params_file"),
            "params_sha256": _relay_argv.canonical_sha256(params),
        }

    if args.from_task_output is not None:
        if args.op not in _TERMINAL_COMMIT_OPS:
            parser.error(
                "--from-task-output applies only to dispatch.land_run "
                "(or the legacy dispatch.terminal_commit)"
            )
        resolved_output = str(Path(cwd, args.from_task_output).resolve())
        existing = params.get("task_output_path")
        if existing is not None and (
            not isinstance(existing, str)
            or str(Path(cwd, existing).resolve()) != resolved_output
        ):
            parser.error(
                "--from-task-output conflicts with params.task_output_path "
                f"{existing!r}"
            )
        params["task_output_path"] = resolved_output

    if args.op == "dispatch.terminal_commit" and not params:
        from coordinator_core.ops.dispatch_emit import terminal_commit_params_channel as _tcpc

        message = (
            "dispatch.terminal_commit params are empty; missing: "
            + ", ".join(_tcpc.REQUIRED_STR_KEYS)
            + ". Not dispatched; nothing committed."
        )
        if (
            args.params_file not in (None, "-")
            and _tcpc.is_canonical_params_path(args.params_file)
        ):
            message += (
                f" The params file {args.params_file} is empty."
            )
        _fatal_stderr(message)

    # 3. Determine op scope before resolving repo_root — none/central-scoped ops
    #    (e.g. ping, advisory hooks) must work outside any git working tree, so
    #    _resolve_repo_root (which calls git rev-parse) must NOT be called for them.
    from coordinator_core.ipc import WORKTREE_SCOPED_OPS

    # 3a. --repo on a "none"-scoped op is accepted and ignored, so one recipe serves
    #     both preflight (engine.drift) and fire. Supersedes the DR-279 refusal.

    # 4. Resolve repo_root — ONLY for worktree-scoped ops; fail-loud if unresolvable (AC-5).
    #    For all other scopes (none, central) repo_root stays None — git is never invoked.
    if args.op in WORKTREE_SCOPED_OPS:
        repo_root: Optional[Path] = _resolve_repo_root(args.repo, cwd, params)
        if args.op == "engine_ask.submit" and params:
            params.setdefault("cwd", str(repo_root))
    else:
        repo_root = None
        if args.op == "dispatch.emit" and isinstance(params, dict):
            # Trap: dispatch.emit is none-scoped, so a warm engine resolves a relative sizing_path/plan_path
            # against its own cwd; the op anchors them on this stamp, which `--repo` (else the caller's cwd) names.
            params.setdefault("_caller_cwd", str(_join_repo_path(cwd, args.repo)) if args.repo else cwd)

    if args.params_file == "-" and args.op == "dispatch.land_run" and repo_root is not None:
        from coordinator_core.ops.dispatch_emit import terminal_commit_params_channel as _tcpc

        run_params_path = _tcpc.params_path(repo_root, params.get("run_id"))
        if run_params_path is not None and run_params_path.is_file():
            _fatal_stderr(
                f"dispatch.land_run refuses --params-file - for run {params.get('run_id')}: "
                f"its params file {run_params_path} already exists. Not dispatched; nothing "
                f"committed. Pass --params-file {run_params_path}."
            )

    # 5. Op registration is now LAZY (F6 / agent-klabauter-windows-portability § C4):
    #    dispatch_message's registry-MISS path (ipc.py::_lazy_import_and_lookup)
    #    imports only the dispatched op's owning module on first lookup, instead
    #    of eagerly importing all ~55 op modules here (Windows cold-compile tax
    #    with no __pycache__ warm-up). No eager `import coordinator_core.ops`
    #    call is needed before dispatch.
    from coordinator_core.invoke.dispatch import STRUCTURAL_PIN_ERROR, dispatch_message

    # 6. Build the JSON-RPC 2.0 request envelope.
    msg: dict = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": args.op,
        "params": params,
    }

    # Inject _origin_worktree for working-tree-scoped ops (common_dir + show_top keying).
    # Central and "none"-scoped ops silently ignore this field per the _OP_KEY_SCOPE table.
    # repo_root is a valid Path here — it was resolved unconditionally in the branch above.
    if args.op in WORKTREE_SCOPED_OPS:
        msg["_origin_worktree"] = str(repo_root)

    # Stamp the CALLER's cwd unconditionally — including for "none"-scoped
    # ops, which never get `_origin_worktree` above (C7,
    # 2026-08-20-a-refusal-cannot-exit-zero). Telemetry-only: never read for
    # authz/repo-scope resolution (that stays resolve_request_repo's job via
    # `_origin_worktree`). This is `cwd` (the argument), NOT os.getcwd():
    # warm-served rows would otherwise fall back to
    # `coordinator_core.telemetry.op_latency._write_entry`'s Path.cwd(),
    # which in a warm pool worker is the SERVER's cwd (the klabauter clone),
    # not this caller's — corrupting the very denominator the warmth sweeps
    # measure. See `_CALLER_CWD_FIELD` in coordinator_core.ipc for the reader.
    msg["_caller_cwd"] = cwd
    if args.op == "proc.stop_own_child":
        # Trap: caller_session_id is trusted by the ledger and environment admissions, so it is
        # stamped from the real caller's identity, never taken from client params.
        from coordinator_core.session.core import resolve_session_id as _resolve_sid

        _caller_sid = _resolve_sid()
        if _caller_sid:
            params["caller_session_id"] = _caller_sid
        else:
            params.pop("caller_session_id", None)
        # Trap: the engine may be warm in another process; only the client knows the worker chain.
        if allow_warm:
            params["caller_pid"] = os.getpid()
        else:
            # Served inside the engine: the trusted caller pid is the transport's, not ours.
            _served_pid = os.environ.get("CLAUDE_PID", "")
            params.pop("caller_pid", None)
            if _served_pid.isdigit():
                params["caller_pid"] = int(_served_pid)

    # 6a. Warm preamble (C15) — try the warm engine's pipe before paying a
    #     cold spawn-per-call. NO CLIENT EVER WAITS FOR A SERVER TO BOOT:
    #     `try_warm_dispatch` returns a JSON-RPC response only when a live
    #     warm server actually served this request (any well-formed
    #     response, including an error envelope, counts — see
    #     coordinator_core.warm.client's module docstring for the full
    #     anti-storm table); it returns None for every other outcome
    #     (warmth disabled, no pipe, busy, someone else's pipe, a stale
    #     ENGINE_SKEW server, or read-deadline expiry), including on the
    #     FileNotFoundError path where it best-effort spawns a warm server
    #     for NEXT time and still returns None for THIS call. `try_warm_
    #     dispatch` itself never raises. BACKSTOP 2 IS RETIRED (2026-08-21,
    #     PM ruling, state/handoffs/2026-08-21_103635_reaching-the-warm-
    #     engine.md): "the cold path is a SUCCESS path" is no longer this
    #     box's rule when warm is enabled: a miss is no longer a quiet
    #     success. The block immediately below `try_warm_dispatch`'s call
    #     waits once and then runs cold LOUDLY (2026-09-21 ruling).
    #     Everything below THAT point is the pre-existing cold dispatch
    #     path, unchanged: it only runs when `response` is not already set,
    #     which now means either a served warm hit, warm disabled entirely,
    #     or the explicit `--allow-unstamped-dispatch` carve-out.
    #
    #     `allow_warm=False` (invoke.from_argv, served FROM the warm server)
    #     skips this block outright — see this function's caller's docstring
    #     for why dialing back into the same server would be pointless.
    #
    #     W11 (2026-08-20-a-refusal-cannot-exit-zero § C8): check
    #     `settings.is_warm_enabled()` BEFORE importing `warm.client` at
    #     all. `warm.client` unconditionally imports `warm.election` +
    #     `warm.settings` at its own module level (its docstring's AC3/AC4
    #     note explains why those two stay eager there), which transitively
    #     pulls 19 coordinator_core modules — 29.2ms measured, against this
    #     __main__'s own ~53ms floor — regardless of whether
    #     `COORDINATOR_WARM=0` is set. `settings.py` imports only
    #     `machine_resolver.registry_get`, so resolving the same
    #     warm/cold answer through it first, and skipping the `warm.client`
    #     import entirely when it says off, avoids paying that tax on the
    #     COORDINATOR_WARM=0 path — the same defect class
    #     agent-klabauter-44 fixed for `detached_spawn`, through a different
    #     door. Behaviourally identical to before: `try_warm_dispatch`
    #     itself would have returned None on this same disabled check, so
    #     `response` still resolves to None either way; only the import
    #     cost changes. `is_warm_enabled` is memoised per-process (W12,
    #     this chunk's settings.py change), so this call is cheap even when
    #     re-derived rather than cached across this single-shot CLI process.
    response = None
    warm_missed = False
    remote_handle: Optional[str] = None
    wait_exit_code: Optional[int] = None
    if args.op == _FIRE_WAIT_OP:
        if not allow_warm:
            raise FireWaitNotWarmServedError(
                f"{_FIRE_WAIT_OP} blocks client-side: not dispatched, run it cold."
            )
        stage_stream = (stage_stdout or sys.stdout) if args.stream else stage_stderr
        response, wait_exit_code = _wait_for_fire(msg, on_transition=_stage_line_and_title(cwd, stage_stream))
    if allow_warm and response is None:
        from coordinator_core.warm.settings import is_warm_enabled

        if is_warm_enabled():
            from coordinator_core.warm.client import try_warm_dispatch

            response = try_warm_dispatch(msg)

            # AN UNREACHABLE ENGINE PASSES LOUDLY, NEVER DENIES -- coordinator-content-repo
            # coordinator/docs/wiki/coordinator-tripwires/an-unreachable-engine-
            # passes-loudly-never-denies.md.
            #
            # `None` from `try_warm_dispatch` is NEVER a delivered mutation --
            # a delivered-but-unanswered mutation comes back as the -32004
            # indeterminate envelope, is returned as the response, and never
            # reaches the cold path (warm.client's delivered-never-cold
            # invariant). So running cold here cannot execute an op twice.
            #
            # Wait once, bounded, first: every miss already triggered a
            # respawn, and a server that comes up inside the bound serves this
            # call warm. A permanent reason recurs on every poll, so skip the
            # wait then. `--allow-unstamped-dispatch` goes cold quietly: that
            # caller asked for exactly this.
            if response is None:
                response = settle_warm_miss(msg)
                if response is None:
                    warm_missed = True
                    # Remote only when the health probe failed for good; a transient miss
                    # keeps the local cold run, which is the existing degraded mode.
                    if _local_engine_unhealthy():
                        failover = _remote_failover(msg)
                        if failover is not None:
                            if "error" in failover:
                                response = failover
                            else:
                                remote_handle = failover.get("remote_handle")
            else:
                # An indeterminate write op is settled by its own reconcile poll,
                # once: completed -> that result is the reply; proven never-ran
                # -> `response` is cleared so step 7 re-drives it cold exactly once.
                response = _settle_indeterminate_write(msg, response, try_warm_dispatch)
                if response is not None:
                    response = _retry_indeterminate_read(msg, response, try_warm_dispatch)

    # 7. Dispatch in-process via dispatch_message (async, no socket, no auth gate).
    #    Manual loop instead of asyncio.run() to avoid executor drain on the timeout
    #    path (P1#5): asyncio.run() calls loop.shutdown_default_executor() which joins
    #    any live threads — a handler that asyncio.to_thread'd and then timed out leaves
    #    a live executor thread that would cause asyncio.run() to block indefinitely.
    #    Deliberately not closed below (see the comment there) so no such join happens.
    #
    #    Gated on `response is None` (C15): the warm preamble above already
    #    supplied a served response, so this whole cold-dispatch block —
    #    unchanged from before C15 — is skipped entirely on a warm hit.
    if response is None:
        # Deferred, not module-level: `asyncio` costs 40.4ms of process time to
        # import (measured, `-X importtime`, 2026-08-21) — more than the whole
        # interpreter start minus `site`, and larger than any other single
        # component of the client-side door cost. It is reachable ONLY here, on
        # the cold branch. Importing it at module scope charged every warm hit
        # for an event loop it never constructs, which is the exact class of
        # defect the 2026-08-19 warm-preamble post-mortem records
        # (`warm/client.py :: spawn_detached`) reappearing at a different site.
        #
        # Negative-spec: this module's docstring permits module-level stdlib
        # imports. That rule is the wrong axis and does not license moving this
        # back — provenance is not cheapness. What belongs at module scope on
        # this path is what a warm hit executes, and nothing else.
        import asyncio
        import time as _time

        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        # Stdout is the JSON-RPC transport this process's caller (cc_invoke and
        # every coordinator/bin/ CLI built on it) parses: exactly one JSON value,
        # written after dispatch completes (step 8 below). redirect_stdout rebinds
        # the sys.stdout name for the duration of the block, so it captures every
        # Python-level write that resolves sys.stdout during dispatch — print(),
        # sys.stdout.write(...), anything else looking the name up inside the
        # block — e.g. a CLI-shaped helper called in-process, such as
        # close_out_and_stamp._stamp_plan_landed's status line. Without this,
        # such a write would interleave onto the transport stream and corrupt it
        # for every caller, not just the offending op. Handler-level stdout is
        # captured here and relayed to stderr (never discarded — it is a genuine
        # diagnostic, just on the wrong stream) so the transport cannot be
        # corrupted by a stray write in handler code the dispatch loop does not
        # control. Nested inside THIS function's own outer redirect_stdout (in
        # `_dispatch_argv`): this inner redirect_stdout still captures correctly
        # — contextlib.redirect_stdout always rebinds relative to whatever
        # `sys.stdout` currently is, so nesting composes rather than fighting.
        #
        # Negative-spec — two known bypass classes, neither observed at a live
        # call site today:
        #   - fd-level: a handler that writes via a raw OS file descriptor
        #     (os.write(1, ...)) or spawns a subprocess inheriting fd 1 bypasses
        #     this capture entirely — this is not an fd-level fix.
        #   - pre-bound reference: a handler holding a reference to the original
        #     stdout object captured before this redirect was entered (e.g. a
        #     module-level `_stdout = sys.stdout` bound at import time) writes to
        #     the real stream — redirect_stdout only rebinds the *name*
        #     `sys.stdout`, not references already taken from it.
        # Loop lifecycle (rewritten 2026-08-21 — the prior comment here was
        # wrong for one of this function's two callers; read this in full
        # before touching it again):
        #
        # `main()` (the CLI) reaches this branch inside a single-shot process
        # that os._exit()s right after `_dispatch_argv` returns — a leaked
        # loop there was always cosmetic, reclaimed by process teardown
        # regardless of what this function did.
        #
        # `invoke.from_argv` (coordinator_core/ops/invoke_from_argv.py) also
        # reaches this branch (via `allow_warm=False`, so it ALWAYS takes the
        # cold path) — but it runs INSIDE the resident warm server, on a
        # worker thread from that server's own event loop's default
        # ThreadPoolExecutor (ipc.py's `_dispatch_message_impl` offloads this
        # op's sync handler via `asyncio.to_thread`, i.e.
        # `loop.run_in_executor(None, ...)` on the SERVER's running loop —
        # that pool is persistent and REUSED across calls, so the same OS
        # thread services many `invoke.from_argv` requests over the server's
        # lifetime, one after another). Every request that reaches this
        # branch created a brand-new loop and NEVER closed it — leaking the
        # loop's own OS-level resources (selector/epoll/kqueue fd, or an
        # IOCP handle on Windows) once per call, for as long as the server
        # stays up and is shared by every session on this box.
        #
        # The fix is `loop.close()` — NOT `asyncio.run()`'s
        # `shutdown_default_executor()`, which are different operations
        # (verified against the installed interpreter's own
        # asyncio.base_events.BaseEventLoop.close source, not assumed):
        # `close()` releases the loop's own resources and, if this loop ever
        # lazily created a default executor of its OWN (only possible if
        # something dispatched THROUGH this loop also called
        # `asyncio.to_thread`/`run_in_executor` on it), shuts that down with
        # `executor.shutdown(wait=False)` — signal-only, never blocks, never
        # joins a live thread. `shutdown_default_executor()` instead awaits
        # `executor.shutdown(wait=True)`, which DOES join every thread in the
        # pool — exactly the P1#5 hang this function has always needed to
        # avoid (a handler that asyncio.to_thread'd and then timed out still
        # has a live thread running when dispatch returns). `loop.close()`
        # carries none of that blocking risk while still releasing the
        # per-call resources the leak was actually made of.
        #
        # `asyncio.set_event_loop(None)` afterward matters specifically
        # because the SERVED path's worker threads are reused: without it, a
        # thread's "current loop" thread-local would keep pointing at a
        # CLOSED loop object between calls — harmless in practice (this
        # function always installs a fresh loop via `set_event_loop` before
        # ever reading "the current loop" again), but leaving stale state
        # findable by some future addition to this function is not free
        # either, and `asyncio.run()` clears it in its own `finally` for the
        # same reason.
        #
        # try/finally (not the previous bare statement): close/reset must run
        # even if `dispatch_message` itself raised past its own documented
        # exception-to-JSON-RPC-error contract — the leak this fixes does not
        # get a pass just because that path is not expected to be reachable.
        _handler_stdout = io.StringIO()
        # The fifth dispatch entry point, and until now the only uninstrumented
        # one: `ipc.py` samples process time at `one_shot_cli` and `hook_batch`,
        # `warm/server.py` at `accept_thread` and `pool_worker`, and this branch
        # at none of them. Measured 2026-08-25 over a 24h window: every
        # `handoff.reconcile_open` and `write_surface.emit_manifest` row in the
        # sink arrives through here, so the ops furthest over the wall-clock bar
        # were the ops with no CPU sample at all — a brightline stated in
        # process time cannot be read against the ops that most need it.
        #
        # PROCESS_WIDE, not PER_OP_PROCESS: this branch is reached BOTH by the
        # standalone CLI process (where the delta would be this op's own CPU)
        # and by `invoke.from_argv` running on a REUSED ThreadPoolExecutor
        # thread inside the resident warm server (see the long comment below),
        # where sibling threads share one `time.process_time()` clock. The label
        # must hold for both callers, and under-claiming a sample's scope costs
        # a reader confidence while over-claiming costs them a wrong conclusion.
        _pt_t_start = _time.time()
        _pt_process_start = _time.process_time()
        try:
            with contextlib.redirect_stdout(_handler_stdout):
                response = loop.run_until_complete(dispatch_message(msg, caller=_CALLER))
        finally:
            _record_dispatch_process_time(msg, _pt_t_start, _pt_process_start)
            loop.close()
            asyncio.set_event_loop(None)
        if warm_missed and _is_cold_reach_timeout(response) and _op_is_compute_only(msg):
            late = _remote_failover(msg)
            if late is not None and "error" not in late:
                remote_handle = late.get("remote_handle")
        _attach_remote_handle(response, remote_handle)
        _captured = _handler_stdout.getvalue()
        if _captured:
            # Best-effort: the envelope below is the thing that must survive.
            # A raised BrokenPipeError from a caller that closed stderr early
            # must not prevent print(output) from running.
            try:
                sys.stderr.write(_captured)
                sys.stderr.flush()
            except OSError:
                pass

    response = _poll_status_or_response(msg, response)
    if relay_stamp is not None and isinstance(response, dict) and isinstance(response.get("result"), dict):
        response["result"]["relay_argv"] = relay_stamp

    # 7a. DIY-nag advisory: worktree-scoped ops only (repo_root is None otherwise, so the
    #     detector returns None before any git spawn). Rides beside `result`; never
    #     alters result, error or exit code. --bare keeps stdout the result JSON, so the
    #     advisory goes to stderr there.
    _mark_after_print = False
    if isinstance(response, dict) and repo_root is not None:
        try:
            from coordinator_core.session.op_dispatch_nag import advisory_for_dispatch

            _advisory = advisory_for_dispatch(repo_root, _resolved_sid(), os.environ)
        except Exception:
            _advisory = None
        if _advisory:
            if args.bare:
                print(_advisory, file=sys.stderr)
                sys.stderr.flush()
                _mark_nag_emitted(repo_root)
            else:
                response["advisory"] = _advisory
                _mark_after_print = True

    # 7b. WARM_DISPATCH_INDETERMINATE (-32004) carrying `error.data.dispatch_key`
    #     (C5, contract § 9) -- print the exact, runnable poll command to stderr.
    #     Built from `data.dispatch_key`/`data.reconcile` directly, never by
    #     parsing `error.message`: any producer of this shape (this client's
    #     own `_indeterminate_envelope`, or a future door leg, C7) needs only
    #     stamp the two data fields for this ladder to name its poll, without
    #     this module knowing which producer it was.
    if isinstance(response, dict):
        _error = response.get("error")
        if isinstance(_error, dict):
            _data = _error.get("data")
            if isinstance(_data, dict):
                _dispatch_key = _data.get("dispatch_key")
                _reconcile_op = _data.get("reconcile")
                if isinstance(_dispatch_key, str) and _dispatch_key and isinstance(_reconcile_op, str) and _reconcile_op:
                    _poll_params = json.dumps({"key": _dispatch_key}, ensure_ascii=False)
                    print(
                        "[warm-client] Reconcile via: python3 -m coordinator_core.invoke "
                        f"{_reconcile_op} '{_poll_params}' --bare",
                        file=sys.stderr,
                    )
                    sys.stderr.flush()

    # 7c. A nonzero in-band exit_code on a success response: name it on stderr,
    #     folded with the op's own reason (see `_in_band_failure_line`).
    if isinstance(response, dict):
        _prior = sys.stderr.getvalue() if isinstance(sys.stderr, io.StringIO) else ""
        _line = _in_band_failure_line(response, msg.get("method"), _prior)
        if _line:
            print(_line, file=sys.stderr)
            sys.stderr.flush()

    # 8. Print result as indented JSON to stdout.
    # An unguarded json.dumps that raises TypeError/ValueError
    #    (e.g. handler returns a Path, datetime, or other non-serializable object) would crash
    #    BEFORE sys.stdout.flush() + SystemExit, bypassing the flush-then-exit contract that the
    #    rest of this function establishes. Wrap in a try/except and route failures through
    #    _fatal_stderr (which flushes stderr and raises SystemExit(1) cleanly), avoiding silent
    #    partial-output corruption.
    # --bare (success path only): print just response["result"] with no
    # jsonrpc/id envelope and no indentation — the single-spawn transport
    # contract for callers like cc_invoke. Errors keep the full envelope.
    # fire_wait keeps its final JSON on one line in either case.
    is_bare_success = (args.bare or args.op == _FIRE_WAIT_OP) and "error" not in response
    try:
        if is_bare_success:
            output = json.dumps(response["result"], ensure_ascii=False)
        else:
            output = json.dumps(response, indent=None if args.op == _FIRE_WAIT_OP else 2, ensure_ascii=False)
    except (TypeError, ValueError) as exc:
        _fatal_stderr(f"Handler returned non-serializable result: {exc}")
    print(output)
    if _mark_after_print:
        sys.stdout.flush()
        _mark_nag_emitted(repo_root)

    # 9. Exit 0 on success result, 2 on a structural contract-pin error, 1 on any
    #    other JSON-RPC error result — see module docstring's "Exit codes" section
    #    and _exit_code_for_response's docstring.
    #    Explicit flush before SystemExit is mandatory — the real process boundary
    #    (main(), below) uses os._exit(), which does not flush stdio on its own.
    sys.stdout.flush()
    if wait_exit_code is not None and "error" not in response:
        raise SystemExit(wait_exit_code)
    raise SystemExit(
        _exit_code_for_response(response, STRUCTURAL_PIN_ERROR, msg.get("method"))
    )


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

FULL_REPLY_FLAG = "--full-reply"


def _project_refusal_stdout(stdout: str, argv: list, cwd: str) -> str:
    """Plain-CLI render of a refusal or halt reply: the full reply goes to a record file, stdout carries the brief.

    Non-JSON stdout and non-refusal replies are returned unchanged; any failure here also returns `stdout`.
    """
    try:
        obj = json.loads(stdout)
        from coordinator_core.ops import refusal_brief

        reply = obj.get("result") if isinstance(obj, dict) and "jsonrpc" in obj and "result" in obj else obj
        brief = refusal_brief.brief(reply) if isinstance(reply, dict) else None
        if brief is None:
            return stdout
        op = next((a for a in argv if isinstance(a, str) and not a.startswith("-")), "op")
        op = re.sub(r"[^A-Za-z0-9._-]", "_", op)[:80] or "op"
        from coordinator_core.lifecycle import find_repo_root

        try:
            root = Path(find_repo_root(cwd))
        except Exception:  # noqa: BLE001 -- no repo: the cwd holds the pre-run reply
            root = Path(cwd)
        run_dir = brief.get("record")
        if run_dir and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]*", run_dir):
            run_dir = None
        if run_dir and ".." in run_dir.split("/"):
            run_dir = None
        rel = f"{run_dir}/refusal-{op}.json" if run_dir else f".coordinator-local/invoke-replies/refusal-{op}.json"
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(stdout, encoding="utf-8")
        brief["record"] = rel
        for key in ("fact", "next"):
            over = refusal_brief.size(brief) + 1 - (refusal_brief.CEILING_BYTES - 1)
            if over > 0 and isinstance(brief.get(key), str):
                room = refusal_brief.size(brief[key]) - 2 - over
                brief[key] = refusal_brief.fit(brief[key], max(room, 0))
        return json.dumps(brief, ensure_ascii=False, separators=(",", ":")) + "\n"
    except Exception:  # noqa: BLE001 -- the unprojected reply is the safe fallback
        return stdout


def main() -> None:
    """Real-process wrapper: supply sys.argv/os.getcwd(), print, os._exit().

    Thin by design — all argv-parsing/dispatch/response-render logic lives in
    `_dispatch_argv` (and its `allow_warm=False` reuse by the warm server's
    `invoke.from_argv` op), so there is exactly one place that can diverge
    from the plain `python -m coordinator_core.invoke` CLI contract.
    """
    # Lazy op registration (F6 / agent-klabauter-windows-portability § C4) is
    # unconditional as of 2026-08-22 (the import-path-costs-nothing sprint):
    # coordinator_core.ops never eagerly imports its op modules at
    # package-init time, flag or no flag, so this process no longer needs to
    # arm anything before dispatch — the single dispatched op's owning module
    # is imported via ipc.py's registry-miss lazy-import path regardless.
    # (Formerly armed `sys._coordinator_core_lazy_ops` here; retired along
    # with the two-channel flag it fed — see coordinator_core/ops/__init__.py.)

    argv = [a for a in sys.argv[1:] if a != FULL_REPLY_FLAG]
    full_reply = len(argv) != len(sys.argv) - 1

    stdout, stderr, exit_code = _dispatch_argv(
        argv, os.getcwd(), stage_stderr=sys.stderr, stage_stdout=sys.stdout,
    )

    if stdout:
        sys.stdout.write(stdout if full_reply else _project_refusal_stdout(stdout, argv, os.getcwd()))
    sys.stdout.flush()
    if stderr:
        # Best-effort, matching _dispatch_argv_body's own handler-stdout-relay
        # contract: the stdout envelope above is the thing that must survive.
        # A caller that closed/broke its stderr pipe (test coverage:
        # test_handler_stdout_relay_raising_still_yields_envelope_on_stdout)
        # must not prevent the already-written stdout envelope, or exit_code,
        # from completing this function.
        try:
            sys.stderr.write(stderr)
            sys.stderr.flush()
        except OSError:
            pass
    # os._exit bypasses atexit/finalizers and avoids any residual executor drain
    # (see _dispatch_argv_body step 7's comment on the deliberately-unclosed loop).
    os._exit(exit_code)


if __name__ == "__main__":
    main()
