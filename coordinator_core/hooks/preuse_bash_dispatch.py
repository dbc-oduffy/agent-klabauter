"""coordinator_core.hooks.preuse_bash_dispatch — PreToolUse(Bash|PowerShell)
op: run the full cold-hook bash-guard chain against a native-door payload.

Arrival note (W4-C8, docs/plans/2026-09-18-doe-holds-no-scripts.md): ported
from coordinator-content-repo `coordinator/hooks/scripts/preuse-bash-dispatch.py`. That
script's whole job was PLUMBING: resolve a SIBLING agent-klabauter checkout
(`_engine_root.resolve_agent_klabauter_root_with_provenance`), place it on
`sys.path`, arm the lazy-ops channel, then call
`coordinator_core.bash_guards.dispatch.evaluate_payload_json`. None of that
applies here: this module IS inside the engine boundary, the chain is a
same-repo sibling import, and there is nothing on the other side of a
process boundary to resolve or arm.

Op contract (matches `hooks.preuse_write_dispatch`, this row's own sibling):
the PreToolUse payload (`tool_name`, `tool_input`, `session_id`, `cwd`,
`agent_id`, …) reaches this handler in either of the two shapes callers send —
wrapped as `params["payload"]` by both engine doors, flat by the cold chain —
and `_envelope.payload_of` reads both. That payload is the SAME shape
`evaluate_payload_json`'s raw-JSON-string parameter decodes to, so this
handler's only reshaping is one `json.dumps` re-serialisation (the chain's
own documented parse-once contract; mirrors
`coordinator_core.ops.warm_guard_evaluate`'s identical re-serialise step for
its own forwarded-event caller). Returns one `hookSpecificOutput` envelope
dict (deny, or whatever advisory/rewrite shape a guard in the chain
composed) — `no_advisory()` when the chain answers `None`. Never a list —
`collect_advisories=True` is never passed, matching `warm_guard_evaluate`'s
own negative-spec for the identical reason (no consumer of a multi-envelope
wire shape exists on this door).

`policy_file`/`resolution_class` — REUSED, NOT REDERIVED. `bash_guards.
dispatch.evaluate_payload_json` genuinely reads `policy_file` (unlike
`write_guards.engine.evaluate`'s accepted-but-unused `policy_path` — see
`preuse_write_dispatch`'s own docstring for that contrast), so this handler
cannot drop it the way that sibling did. Rather than re-deriving the
plugin-root-to-policy-path computation a second time, this module calls the
already-landed `coordinator_core.ops.warm_guard_evaluate` helpers of the
same name (`_policy_file_for`, `_engine_resolution_class`) — the warm door's
own per-call caller-fact / per-process server-fact pair, unchanged: a native
command-door caller carries no `plugin_root` header the way a forwarded HTTP
event does, but `_policy_file_for`'s own `resolve_caller_context` call
already ambient-probes when the payload key is absent (`CallerContext`'s own
documented fallback rung), so this reuse degrades correctly on this door
too rather than requiring a parallel resolver.

Graceful degradation: any failure inside `evaluate_payload_json` fails OPEN
(never raises) except for the closed `_IRREVERSIBLE` set, which is denied
(`_cannot_evaluate`) — a Bash/PowerShell call must never be bricked
by a guard-chain defect, mirroring the DoE dispatcher's own fail-open
philosophy for engine-resolution failure (which cannot occur here) and
`preuse_write_dispatch`'s identical contract for its own chain. Open does NOT
mean silent: a chain failure is surfaced via `allow_advisory` rather than
swallowed into `no_advisory()`. The two are NOT interchangeable: a guard that
could not run and a guard that ran and had nothing to say are different facts.

A Bash call whose cwd is outside every git worktree is NOT a chain failure:
`ipc.py :: _NEVER_DENY_ON_MISSING_KEY_OPS` degrades this op's routing key to
`repo_root=None` and the chain evaluates the payload normally. Pinned through
the whole door by `hooks/tests/test_preuse_bash_dispatch_outside_worktree.py`.

Negative-spec:
    Does NOT resolve a sibling engine checkout, place anything on
    `sys.path`, or arm a lazy-ops channel — there is nothing on the other
    side of a boundary to resolve; deleting that plumbing is the point of
    this port, not an omission.
    Does NOT re-derive `_policy_file_for`/`_engine_resolution_class` — see
    above; importing the warm door's own helpers keeps the caller-fact /
    server-fact asymmetry in exactly one place.
    Does NOT accept raw JSON text — callers on this door already hand a
    parsed params dict (the JSON-RPC contract), so this re-serialises once
    rather than exposing a raw-text entry point DoE's stdin-based script
    needed.

Spec backlink: docs/plans/2026-09-18-doe-holds-no-scripts.md § W4-C8
"""

from __future__ import annotations

import contextlib
import json
import re
import sys
import time
from collections.abc import Generator

from coordinator_core.bash_guards import leg_attribution
from coordinator_core.bash_guards.leg_attribution import leg
from coordinator_core.hooks._envelope import allow_advisory, context_only, deny, no_advisory, payload_of
from coordinator_core.hooks._preuse_phases import DeadlineStop, check_deadline, hold_verdict, run_phased
from coordinator_core.ipc import register_op
from coordinator_core.protected_rm_target import native_refusal
from coordinator_core.telemetry import op_row_fields


def _unevaluated(detail: str) -> dict:
    message = (
        f"A coordinator guard for PreToolUse could not be evaluated "
        f"(hooks.preuse_bash_dispatch: {detail}). It did not pass -- it did not run."
    )
    print(f"[coordinator] {message}", file=sys.stderr)
    return allow_advisory("PreToolUse", message)


_SEGMENT_SPLIT = re.compile(r"&&|\|\||[;&|\n]")
_GIT = r"(?:^|\s)git\s+(?:(?:-[cC]\s+\S+|--\S+)\s+)*"
# TRAP: closed list (APM ruling 2026-10-22-bash-dispatch-import-failure-mode). Stdlib only: this
# runs exactly when engine imports are broken, so it must import nothing from bash_guards/ops.
# Do not extend with local, reflog-recoverable commands (reset --hard, rebase): they block the fix.
_IRREVERSIBLE = (
    (re.compile(_GIT + r"push\b"), "git push"),
    (re.compile(r"(?:^|\s)p4\s+(?:-\S+\s+(?:\S+\s+)?)*submit\b", re.I), "p4 submit"),
    (re.compile(r"(?:^|\s)p4\s+(?:-\S+\s+(?:\S+\s+)?)*shelve\b", re.I), "p4 shelve"),
    (re.compile(r"(?:^|\s)gh\s+pr\s+merge\b", re.I), "gh pr merge"),
    (re.compile(r"(?:^|\s)gh\s+release\s+create\b", re.I), "gh release create"),
    (re.compile(_GIT + r"branch\s+(?:\S+\s+)*(?:-D\b|--delete\s+(?:\S+\s+)*--force\b|--force\s+(?:\S+\s+)*--delete\b)"),
     "git branch -D"),
    (re.compile(_GIT + r"stash\s+drop\b"), "git stash drop"),
    (re.compile(_GIT + r"stash\s+clear\b"), "git stash clear"),
)


def _irreversible_on_import_failure(command: str) -> str | None:
    """Name of the irreversible command found in any segment of ``command``, else None."""
    if not isinstance(command, str):
        return None
    for segment in _SEGMENT_SPLIT.split(command):
        segment = segment.strip()
        for pattern, name in _IRREVERSIBLE:
            if pattern.search(segment):
                return name
    return None


def _cannot_evaluate(params: dict, exc: Exception, phase: str) -> dict:
    """Deny the closed irreversible set, advise on everything else, when the chain cannot run."""
    detail = f"{type(exc).__name__}: {exc}"
    tool_input = params.get("tool_input")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    matched = _irreversible_on_import_failure(command)
    if matched:
        return deny(
            "PreToolUse",
            f"`{matched}` denied: bash guard chain failed to {phase} ({detail}).",
        )
    refusal = native_refusal(params)
    if refusal:
        return deny("PreToolUse", refusal)
    return _unevaluated(detail)


def _is_deny(out: object) -> bool:
    if not isinstance(out, dict):
        return False
    specific = out.get("hookSpecificOutput")
    return isinstance(specific, dict) and specific.get("permissionDecision") == "deny"


@contextlib.contextmanager
def _listing_scope() -> Generator[None, None, None]:
    """`warp_live.listing_scope()` when `warp_live` is already imported (a resident engine), else a no-op.

    TRAP: importing `warp_live` here for the scope alone costs a cold hook its whole `ask_contract` /
    `halted_run` closure on every Bash call. A callee that needs a launch listing imports `warp_live` itself
    and opens its own scope, so the only loss on a cold process is sharing one listing across two such callees."""
    warp_live = sys.modules.get("coordinator_core.warp_live")
    if warp_live is None:
        yield
        return
    with warp_live.listing_scope():
        yield


@contextlib.contextmanager
def _registry_scope() -> Generator[None, None, None]:
    """`machine_resolver.registry_call_scope()` when `machine_resolver` is already imported, else a no-op
    (importing it here would cost a cold hook its closure; a cold process stats each file per read)."""
    resolver = sys.modules.get("coordinator_core.machine_resolver")
    if resolver is None:
        yield
        return
    with resolver.registry_call_scope():
        yield


def _prefire_deny(params: dict) -> dict | None:
    """Pre-fire survey deny envelope, else None; any failure is None (fail open).

    `evaluate` already fails open; this wrapper covers only the import.
    """
    try:
        from coordinator_core.hooks import guard_em_prefire_survey

        return guard_em_prefire_survey.evaluate(params)
    except Exception:
        return None


@register_op("hooks.preuse_bash_dispatch")
def _handler(params: dict, repo_root=None) -> dict:
    """Run `_run_chain` under `run_phased` (`slow_phase` / `spans`, deadline stop) and attach
    `legs` / `handler_thread_ms` to this call's process_time row (`op_row_fields`; a no-op
    when no row is bound)."""
    params = payload_of(params)
    return run_phased("hooks.preuse_bash_dispatch", params, _timed_chain, no_verdict=_no_verdict)


def _no_verdict(params: dict) -> dict:
    """The answer when the deadline ended the chain before any verdict."""
    refusal = native_refusal(params)
    return deny("PreToolUse", refusal) if refusal else no_advisory()


def _timed_chain(params: dict) -> dict:
    t0 = time.thread_time()
    try:
        with leg("payload_of"):
            params = payload_of(params)
        with _registry_scope():
            return _run_chain(params)
    finally:
        fields = {"handler_thread_ms": round((time.thread_time() - t0) * 1000.0, 1)}
        legs = leg_attribution.summary()
        if legs:
            fields["legs"] = legs
        op_row_fields.attach(**fields)


def _run_chain(params: dict) -> dict:
    """PreToolUse(Bash|PowerShell) op: run the full bash-guard chain against
    this payload and return its verdict; when the chain answers nothing, the
    turn-budget advisory (`nudge_em_turn_budget`) is the only possible output.

    `params` is the JSON-RPC params dict; the PreToolUse payload is
    `params["payload"]`, the shape `warm/hook_http.py :: payload_from_event`
    builds and which BOTH doors send (`hook_http.build_request` and
    `coordinator/bin/hook-run.py`). `repo_root` is accepted (the handler
    signature contract) and unused — the chain derives `cwd` from the payload
    itself, exactly as every cold invocation always has.

    See `_envelope.payload_of` for why the two shapes must be normalised
    here rather than assumed: reading the wrong one fails open (silent
    ALLOW), never a visible error.

    NEGATIVE SPEC: never refuse the flat shape -- the cold DoE guard chain
    sends it, and must keep reaching the same verdict the doors do.
    """
    if not params:
        return no_advisory()

    try:
        with leg("prelude"):
            from coordinator_core.bash_guards.dispatch import evaluate_payload_json
            from coordinator_core.hooks._guard_policy_inputs import (
                engine_resolution_class as _engine_resolution_class,
                policy_file_for as _policy_file_for,
            )
    except Exception as exc:
        return _cannot_evaluate(params, exc, "import")

    try:
        with leg("serialize"):
            raw = json.dumps(params)
        with leg("policy_file"):
            policy_file = _policy_file_for(params)
        with leg("engine_resolution"):
            resolution_class = _engine_resolution_class()
        out = evaluate_payload_json(raw, policy_file=policy_file, resolution_class=resolution_class)
    except DeadlineStop:
        raise
    except Exception as exc:
        return _cannot_evaluate(params, exc, "evaluate")

    hold_verdict(out)
    with leg("render"):
        if _is_deny(out):
            return out
        return _after_chain(params, out)


def _after_chain(params: dict, out: object) -> dict:
    """The legs that run after an allowing chain: pre-fire survey deny, the chain's own advisory, else the
    turn-budget nudge."""
    with _listing_scope():
        check_deadline("prefire_survey")
        guard_deny = _prefire_deny(params)
        if guard_deny:
            return guard_deny
        if isinstance(out, dict):
            return out
        try:
            from coordinator_core.hooks import nudge_em_turn_budget

            text = nudge_em_turn_budget.advisory_text(params)
            return context_only("PreToolUse", text) if text else no_advisory()
        except Exception:
            return no_advisory()


def lean_verdict(payload: dict) -> dict:
    """Verdict for a call `hook-run.py :: _inert_command` certified: the chain's allow, then the post-chain legs.

    Cold-process entry only: it skips the guard chain, so a caller must have proven that no guard can act."""
    return _after_chain(payload, None)
