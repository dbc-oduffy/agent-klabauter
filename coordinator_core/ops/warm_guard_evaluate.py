"""coordinator_core.ops.warm_guard_evaluate — the registered warm-side counterpart of
``bash_guards.dispatch.evaluate_payload_json``.

Purpose: ``warm/entry_seam.py :: try_warm_guard_dispatch`` and ``warm/supervisor.py``'s
``/hook`` route both dispatch a JSON-RPC method named ``GUARD_OP_NAME`` (currently
``"warm_guard.evaluate"``) expecting a real guard verdict; before this module existed
that name resolved nowhere, so every call took the ``METHOD_NOT_FOUND`` fail-open path
and the warm shortcut bought nothing (state/handoffs/2026-08-23-the-warm-guard-op-gets-
registered.md). This module is the missing counterpart: it wraps the same guard chain
every cold hook process already runs, so a resident engine can answer the identical
question without spawning one.

THE ONE HAZARD THIS MODULE EXISTS TO AVOID (spec's own framing, restated in code): the
warm server is a single long-lived process shared by every session on the box. If this
handler ever consulted ITS OWN ``os.environ`` for a guard's ``COORDINATOR_OVERRIDE_*``/
``COORDINATOR_ALLOW_*`` check, two failures land at once — a legitimate per-session
override goes silently dead (not present in the server's environ), and whatever the
server happened to start under becomes a fleet-wide, invisible disarm. This module
therefore never reads ``os.environ`` itself, and does not need to: ``params["payload"]``
already carries a per-call ``env`` mapping (``warm/hook_http.py :: payload_from_event``
populates it from the FORWARDED event), and passing that payload through to
``evaluate_payload_json`` is what lets ``bash_guards/dispatch_checks.py :: _override``
prefer it over ambient environ, exactly as C14c re-keyed that function to do.

THE SAME RULE GOVERNS THE TWO KWARGS THIS OP SUPPLIES, and they fall on opposite sides of
it — see ``_RESOLUTION_CLASS`` / ``_policy_file_for`` below for the full reasoning.
``policy_file`` is a CALLER fact, derived per call from the payload's own ``plugin_root``
(the key DoE's forwarder computes onto the body from its ``X-Coordinator-Clone-Root``
header) and never memoized. ``resolution_class`` is a SERVER fact — this engine's own
DR-132 class, which cannot vary per caller — and IS memoized, because resolving it pays a
shim load and this op runs per Bash tool call. Reading either one the other way round is
the invisible-disarm hazard this module's first paragraph exists to prevent.

RESPONSE SHAPE — the contract ``warm/hook_http.py :: interpret_result`` reads:
    result.get("permissionDecision") or result.get("decision")
That reads TOP-LEVEL keys of the JSON-RPC ``result``, not a nested ``hookSpecificOutput``
envelope — but every guard in the chain composes ITS verdict nested exactly that way
(``{"hookSpecificOutput": {"permissionDecision": ..., ...}}``, the shape Claude Code's
own hook contract uses and ``evaluate_payload_json`` returns unmodified). This handler's
whole job, beyond invoking the chain, is that one unwrap-and-narrow step —
``_verdict_from_envelope`` below.

FAIL-OPEN, non-negotiable, and asymmetric on purpose (see module's own AC discussion):
    - A genuine deny survives with its reason intact.
    - Anything that is NOT a genuine deny (a no-objection, an advisory allow+context
      envelope, an "allow" a guard composed for its own reasons) collapses to the SAME
      no-objection shape: a dict carrying no decision key at all. Never a fabricated
      explicit "allow" — `hook_http.allow_response`'s own docstring is the reason: an
      explicit allow can override the operator's own permission settings on some events,
      while staying silent means only "I do not object".
    - A genuine internal failure (a malformed payload, an unexpected return shape from
      `evaluate_payload_json`) is raised, not swallowed — `ipc`'s dispatch core turns an
      uncaught handler exception into a JSON-RPC INTERNAL_ERROR envelope, which
      `interpret_result` already treats as "did not run", never as an allow. Fabricating
      a no-objection on an internal failure would be indistinguishable, on the wire, from
      a guard that ran and found nothing wrong — the exact hazard the spec calls out.

KNOWN ASYMMETRY BETWEEN THE TWO TRANSPORTS (recorded here, not fixed here — outside this
op's writes:, and DoE's problem to solve on their side):
    - Over HTTP, `hook_http.interpret_result` makes the same "error is not a verdict"
      discrimination this module relies on, so a caller on that transport is safe.
    - Over the DOOR transport, `warm/entry_seam.py :: try_warm_guard_dispatch` treats any
      well-formed JSON-RPC response as `hit=True`, INCLUDING an error response — only
      `METHOD_NOT_FOUND` is special-cased as a cold fall-through (see that function's own
      docstring, "THE TRAP THAT BLOCKED C14"). A door-side caller that receives a hit
      carrying `response["error"]` from THIS op must itself treat that as "the guard did
      not run" and fall back to the cold in-process guard — this module cannot enforce
      that from the server side; it can only ensure it never sends an error that is
      secretly a passing verdict.

Negative-spec (RAG-bait):
    This module registers no fallback to cold dispatch on any failure (DR-347 Ruling 3
    forbids it here — see this repo's copy of that ruling and `hook_http`'s own negative-
    spec section). It does not read `os.environ`, at any layer, for any guard decision.
    It does not translate a `List[Dict]` envelope (`evaluate_payload_json`'s
    ``collect_advisories=True`` shape) — this handler never passes that flag, so a `List`
    return is unreachable by construction; if one is ever observed, that is itself an
    internal failure this module refuses to guess an answer for (see
    `_verdict_from_envelope`).
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

from coordinator_core.bash_guards.dispatch import evaluate_payload_json
from coordinator_core.ipc import register_op
from coordinator_core.warm.caller_context import resolve_caller_context

#: Memoized `resolution_class` for THIS process. Safe to cache, and the asymmetry with
#: `policy_file` below is the whole correctness of this pair -- do not "simplify" them into one
#: helper. `resolution_class` classifies THE ENGINE'S OWN resolution of itself
#: (`engine_root.coordinator_engine_root_with_class`), so it is a property of this resident
#: server and cannot vary per caller. `policy_file` is a CALLER fact and must be recomputed
#: every call: caching it would freeze it to whichever session booted the engine, the exact
#: hazard DoE's governed-surfaces manifest acceptance was bound to ("read per-call, never
#: memoized in the resident server") one seam over.
#:
#: `""` is the NEGATIVE cache, deliberately distinct from `None`. `coordinator_engine_root_with_class`
#: pays an unconditional `_load_shim()`/`exec_module` (its own "HOT-PATH SHAPE" note) and this op
#: runs per Bash tool call, so a plain try/except that retried would re-pay that shim load on
#: every call forever on a box where resolution fails -- a per-call cost to re-learn a fact that
#: does not change. Swallowing is licensed here and NOT for `policy_file`: an absent
#: `resolution_class` only degrades `_crash_deny`'s message phrasing back to its
#: pre-`resolution_class` text (`dispatch._RESOLUTION_CLASS_PHRASES.get`), never a dropped guard.
_RESOLUTION_CLASS: Optional[str] = None


def _engine_resolution_class() -> Optional[str]:
    global _RESOLUTION_CLASS
    if _RESOLUTION_CLASS is None:
        try:
            from coordinator_core.engine_root import coordinator_engine_root_with_class

            _RESOLUTION_CLASS = coordinator_engine_root_with_class()[1] or ""
        except Exception:  # noqa: BLE001 -- negative-cache; never re-pay the shim load per call
            _RESOLUTION_CLASS = ""
    return _RESOLUTION_CLASS or None


def _policy_file_for(payload: Dict[str, Any]) -> Optional[str]:
    """DoE's `subagent-sandbox-policy.yaml` path for THIS call's caller.

    Derived from the payload's own `plugin_root` -- the per-call, caller-supplied key DoE's
    forwarder computes onto the body from its `X-Coordinator-Clone-Root` header -- never from
    this process's environment. `resolve_caller_context` prefers that payload key and only falls
    back to an ambient probe on a miss; a miss here therefore yields `None` rather than the
    server's own root, and `None` is the pre-existing behaviour: `block_reviewer_bash_outside_allowlist`
    falls through to its hardcoded `_default_ruleset()` path, never to an empty/unconfined
    ruleset. Degrading to `None` is safe; guessing a path is not.

    NEVER MEMOIZE THIS. See `_RESOLUTION_CLASS` above for the asymmetry and its reason.
    """
    plugin_root = resolve_caller_context(payload).plugin_root
    if not plugin_root:
        return None
    return str(Path(plugin_root) / "subagent-sandbox-policy.yaml")

#: The no-objection verdict this op ever answers with — an empty result dict. Mirrors
#: `hook_http.allow_response`'s own "carries no permissionDecision" contract one layer
#: down: this op speaks JSON-RPC `result`, not the hook response body, so it has no
#: `hookSpecificOutput` wrapper of its own to omit a key from — the absence of
#: `permissionDecision` IS the no-objection signal `interpret_result` reads.
NO_OBJECTION: Dict[str, Any] = {}

#: A payload carrying this key true asks the op to name the guards the engine ran; the key is
#: stripped before evaluation. Only a requester gets `TRACE_RESULT_KEY` back, so every other
#: caller's result keeps its exact shape.
TRACE_REQUEST_KEY = "trace_guards"
TRACE_RESULT_KEY = "guards_evaluated"

#: Legs `evaluate_payload_json` times around its guard loop; every other leg name is a guard that ran.
_NON_GUARD_LEGS = frozenset({"claims", "chain_arrival", "chain_build", "disarm_status"})


def _evaluate_traced(raw: str, **kwargs: Any) -> tuple:
    """`(evaluate_payload_json result, names of the guards the chain ran)`; the names are in wall-time order, not run order.

    Runs the chain under the leg collector (a contextvar, so begin and read stay in this one thread).
    """
    from coordinator_core.bash_guards import leg_attribution

    token = leg_attribution.begin()
    try:
        out = evaluate_payload_json(raw, **kwargs)
        rows = leg_attribution.summary(top=1 << 20, floor_ms=0.0) or []
    finally:
        leg_attribution.end(token)
    return out, [r["name"] for r in rows if r["name"] not in _NON_GUARD_LEGS]


def _verdict_from_envelope(
    out: Union[Dict[str, Any], List[Dict[str, Any]], None],
) -> Dict[str, Any]:
    """Narrow one `evaluate_payload_json` result down to this op's flat response shape.

    `None` (every guard allowed silently) and any non-deny `Dict` (an advisory
    allow+context envelope, or a guard-composed explicit "allow") both collapse to
    `NO_OBJECTION` — see module docstring for why collapsing rather than forwarding
    advisory content is the documented choice, not a silent drop: `hook_http.
    interpret_result` does not read `additionalContext`/`systemMessage` off a `result`
    object today regardless (only `unreachable_response` — a DIFFERENT code path this
    function never builds — carries those keys), so forwarding them here would be dead
    weight on the wire, not a capability this op is withholding.

    A `List` (only reachable had this module passed `collect_advisories=True`, which it
    deliberately never does) or any other non-dict/non-None shape raises `TypeError`
    rather than guessing — see module docstring's negative-spec.
    """
    if out is None:
        return dict(NO_OBJECTION)
    if isinstance(out, list):
        raise TypeError(
            "warm_guard.evaluate: evaluate_payload_json returned a List envelope, "
            "which only occurs with collect_advisories=True; this op never passes "
            "that flag (see module docstring). Refusing to guess which entry, if "
            "any, is the real verdict rather than silently picking one."
        )
    if not isinstance(out, dict):
        raise TypeError(
            "warm_guard.evaluate: evaluate_payload_json returned %r (%s), expected "
            "a dict, a list, or None." % (out, type(out).__name__)
        )
    hso = out.get("hookSpecificOutput")
    if not isinstance(hso, dict):
        return dict(NO_OBJECTION)
    if hso.get("permissionDecision") != "deny":
        return dict(NO_OBJECTION)
    reason = hso.get("permissionDecisionReason") or "denied by coordinator guard"
    return {"permissionDecision": "deny", "permissionDecisionReason": reason}


#: invariant: these hosts' calls all take `tool_policy.evaluate`, the route that keeps an advisory; the Claude chain keeps only denies.
_POLICY_HOSTS = frozenset({"codex", "agy", "muse", "mistral"})
#: invariant: only these grok tools take `tool_policy.evaluate`; the others keep the Claude chain.
_GROK_POLICY_TOOLS = frozenset({
    "Bash", "Write", "Edit", "MultiEdit", "NotebookEdit", "spawn_subagent", "Agent", "Task", "Subagent",
})


@register_op("warm_guard.evaluate")
async def _warm_guard_evaluate(params: dict, repo_root: Optional[Path] = None) -> dict:
    """Run the full cold-hook guard chain against a forwarded event, warm.

    `params["payload"]` must be the dict `warm/hook_http.py :: payload_from_event`
    builds from the FIRED event — never this process's own ambient state. It is
    re-serialised to JSON exactly once (`evaluate_payload_json`'s own documented
    parse-once contract) and handed to the same function every cold `preuse-bash-
    dispatch.py` invocation calls, unblocking the event loop via `asyncio.to_thread`
    per this op's registration docstring contract (`evaluate_payload_json` is
    synchronous and can do real work — git probes, disk reads for advisory dedupe).

    `repo_root` is accepted (the handler signature contract) and deliberately unused:
    this op's `_OP_KEY_SCOPE` entry is `"none"` — it derives `cwd` from the payload
    itself, exactly as every cold invocation of this guard chain always has, and
    never needs the JSON-RPC envelope's `_origin_worktree`-derived key. Neither hook
    transport (`warm/hook_http.py :: build_request`, nor the yet-to-land door caller)
    sends that field for this op; requiring it would make the op unreachable rather
    than merely unused.

    A malformed or absent `payload` raises rather than silently falling back to an
    empty payload — see module docstring: an internal failure must surface as a JSON-
    RPC error, never as a guessed no-objection.
    """
    payload = params.get("payload")
    if not isinstance(payload, dict):
        raise TypeError(
            "warm_guard.evaluate: params[\"payload\"] must be a dict built by "
            "warm.hook_http.payload_from_event; got %r (%s)."
            % (payload, type(payload).__name__)
        )
    payload = dict(payload)
    want_trace = bool(payload.pop(TRACE_REQUEST_KEY, False))
    if payload.get("host") in _POLICY_HOSTS or (
        payload.get("host") == "grok"
        and payload.get("tool_name") in _GROK_POLICY_TOOLS
    ):
        from coordinator_core.host_hooks.tool_policy import evaluate as evaluate_codex
        return await asyncio.to_thread(
            evaluate_codex, payload, policy_file=_policy_file_for(payload),
            resolution_class=_engine_resolution_class(),
        )
    raw = json.dumps(payload)
    if want_trace:
        out, evaluated = await asyncio.to_thread(
            _evaluate_traced,
            raw,
            policy_file=_policy_file_for(payload),
            resolution_class=_engine_resolution_class(),
        )
        verdict = _verdict_from_envelope(out)
        return {**verdict, TRACE_RESULT_KEY: evaluated} if evaluated else verdict
    out = await asyncio.to_thread(
        evaluate_payload_json,
        raw,
        policy_file=_policy_file_for(payload),
        resolution_class=_engine_resolution_class(),
    )
    return _verdict_from_envelope(out)
