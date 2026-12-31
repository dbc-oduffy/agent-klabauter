"""coordinator_core.hooks.preuse_workflow_dispatch: PreToolUse(Workflow) fan-in op.

Hosts, in production order, the engine submission stage, the args-inline stage and seven
registered guards, in one in-process call. Hosting only: every leg keeps its own decision, deny
text and fail-open contract; this module adds no judgement of its own.

Aggregation contract:
  - Submission stage (a call naming the `engine-ask` or `bug-blitz` stub): the submit op's deny is
    final and verbatim; an unanswered submission is what `unanswered` words; an answer
    without `updatedInput.scriptPath` is final unless it is a spool receipt. The submit op's
    rewrite replaces the payload every later leg judges.
  - Args-inline stage: its rewrite replaces `tool_input` for every leg below; never denies.
  - Legs: first deny wins verbatim and later legs do not run. The unmodeled-agent leg's rewrite is
    threaded into the payload later legs see and is held out of the fold; a later rewriting leg
    supersedes it.
  - No deny: one envelope. `allow` when a leg that ran allowed, reasons joined; `updatedInput`
    merged field-wise; contexts and system messages joined with a blank line.
A leg that raises is skipped with a stderr breadcrumb. The one production leg with no engine op,
`block-unharvested-canvas-dispatch.py`, is not hosted here.
"""

from __future__ import annotations

import importlib
import json
import re
import sys
from typing import Any, Callable, Dict, List, Mapping, Optional

from coordinator_core.bash_guards.leg_attribution import leg
from coordinator_core.hooks import _preuse_phases
from coordinator_core.hooks._envelope import no_advisory, payload_of
from coordinator_core.hooks._preuse_phases import check_deadline, run_phased, told_unjudged
from coordinator_core.ipc import register_op

OP_NAME = "hooks.preuse_workflow_dispatch"

#: Stub name -> submit op that turns the submission into the fired run.
SUBMISSIONS: Mapping[str, str] = {
    "engine-ask": "hooks.submit_engine_ask",
    "bug-blitz": "hooks.submit_bug_blitz",
}
_SUBMISSION_MODULES: Mapping[str, str] = {
    "hooks.submit_engine_ask": "coordinator_core.hooks.submit_engine_ask",
    "hooks.submit_bug_blitz": "coordinator_core.hooks.submit_bug_blitz",
}
_DENY_TAILS: Mapping[str, str] = {
    "hooks.submit_engine_ask": (
        "do the work by hand (dispatch the agents yourself, scoped commits) "
        "and file this failure to the engine EM."
    ),
    "hooks.submit_bug_blitz": (
        "run the grind by hand (dispatch the agents yourself, scoped commits) "
        "and file this failure to the engine EM."
    ),
}
ARGS_INLINE_MODULE = "coordinator_core.hooks.preuse_workflow_args_inline"
_STUB_ARGS_KEYS = frozenset({"argsFile", "argsSha256"})

#: (leg name, module) in production order.
LEGS = (
    ("block_workflow_foreign_emission", "coordinator_core.hooks.block_workflow_foreign_emission"),
    ("block_dispatch_suite_invocation", "coordinator_core.hooks.block_dispatch_suite_invocation"),
    ("block_workflow_unmodeled_agent", "coordinator_core.hooks.block_workflow_unmodeled_agent"),
    ("strip_worktree_isolation", "coordinator_core.hooks.strip_worktree_isolation"),
    ("nudge_workflow_authoring_trampoline", "coordinator_core.hooks.nudge_workflow_authoring_trampoline"),
    ("allow_emitted_workflow_fire", "coordinator_core.hooks.allow_emitted_workflow_fire"),
)
_THREADED_REWRITE_LEG = "block_workflow_unmodeled_agent"

_SPOOL_RECEIPT_RE = re.compile(r"(?:coordinator: )?SPOOLED as [0-9a-fA-F]{16}\b")
_REFUSAL_LEAD = "The engine took this submission but emitted no run: "
_REFUSAL_REMEDY = " Fix the args and retry once; if it still refuses, "
_REFUSAL_WORDS_CAP = 280 - len(_REFUSAL_LEAD) - len(_REFUSAL_REMEDY) - max(
    len(t) for t in _DENY_TAILS.values()
)


_UNANSWERED_ENGINE_ASK = (
    "The engine gave no answer (%s). The run may exist: check the spool and the recent runs "
    "under state/warp before re-submitting."
)
_UNANSWERED_BUG_BLITZ = (
    "The engine gave no answer (%s). Rows may already be minted; re-submit the identical call "
    "from the same session: a row that is still open is reused, never minted twice."
)


def _said(template: str, why: str) -> str:
    """`template` around `why`, with `why` clipped so the message stays within 280 characters."""
    cap = 280 - len(template % "")
    return template % (why if len(why) <= cap else why[: cap - 3] + "...")


def workflow_deny(why: str) -> dict:
    """The PreToolUse deny an engine-ask submission gets when the engine gave no answer."""
    return {"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "permissionDecision": "deny",
        "permissionDecisionReason": _said(_UNANSWERED_ENGINE_ASK, why)}}


def unanswered(op: str, why: str) -> dict:
    """The envelope for a submission the engine did not answer: engine-ask is denied, bug-blitz is
    told and not denied."""
    if op != SUBMISSIONS["bug-blitz"]:
        return workflow_deny(why)
    said = _said(_UNANSWERED_BUG_BLITZ, why)
    return {"systemMessage": said,
            "hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": said}}


def _hso(env: Any) -> dict:
    hso = env.get("hookSpecificOutput") if isinstance(env, dict) else None
    return hso if isinstance(hso, dict) else {}


def _is_deny(env: Any) -> bool:
    return _hso(env).get("permissionDecision") == "deny"


def _load_handler(module: str) -> Callable[..., Any]:
    """The leg module's registered handler, imported on first reach."""
    mod = importlib.import_module(module)
    return getattr(mod, "_handler", None) or getattr(mod, "handle")


def _tool_input_of(payload: dict) -> Optional[dict]:
    tool_input = payload.get("tool_input")
    if isinstance(tool_input, str):
        try:
            tool_input = json.loads(tool_input)
        except ValueError:
            return None
    return tool_input if isinstance(tool_input, dict) else None


def _submission_op(payload: dict) -> Optional[str]:
    """The submit op for a call naming a stub, else None; imports nothing."""
    tool_input = _tool_input_of(payload)
    if payload.get("tool_name") != "Workflow" or tool_input is None:
        return None
    name = tool_input.get("name")
    if not isinstance(name, str):
        return None
    for stub, op in SUBMISSIONS.items():
        if name == stub or name.endswith(":" + stub):
            return op
    return None


def _is_stub_args_call(payload: dict) -> bool:
    tool_input = payload.get("tool_input")
    if payload.get("tool_name") != "Workflow" or not isinstance(tool_input, dict):
        return False
    args = tool_input.get("args")
    return isinstance(args, dict) and set(args) == _STUB_ARGS_KEYS


def _refused(env: dict, deny_tail: str) -> dict:
    hso = _hso(env)
    words = [
        w.strip()
        for w in (hso.get("permissionDecisionReason"), hso.get("additionalContext"), env.get("systemMessage"))
        if isinstance(w, str) and w.strip()
    ]
    said = " ".join(" ".join(words).split()) or "it said nothing."
    if len(said) > _REFUSAL_WORDS_CAP:
        said = said[: _REFUSAL_WORDS_CAP - 3] + "..."
    return {"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "permissionDecision": "deny",
        "permissionDecisionReason": _REFUSAL_LEAD + said + _REFUSAL_REMEDY + deny_tail}}


def _compose(envs: List[dict]) -> Optional[dict]:
    """The single envelope from the non-deny envelopes, or None."""
    reasons: List[str] = []
    contexts: List[str] = []
    messages: List[str] = []
    allowed = False
    rewrite: Optional[dict] = None
    for env in envs:
        hso = _hso(env)
        reason = hso.get("permissionDecisionReason")
        has_reason = isinstance(reason, str) and bool(reason.strip())
        advisory_only = (
            not has_reason
            and not isinstance(hso.get("updatedInput"), dict)
            and isinstance(hso.get("additionalContext"), str)
            and bool(hso["additionalContext"].strip())
        )
        if hso.get("permissionDecision") == "allow" and not advisory_only:
            allowed = True
            if has_reason:
                reasons.append(reason)
        new_input = hso.get("updatedInput")
        if isinstance(new_input, dict):
            rewrite = {**(rewrite or {}), **new_input}
        ctx = hso.get("additionalContext")
        if isinstance(ctx, str) and ctx.strip():
            contexts.append(ctx)
        msg = env.get("systemMessage")
        if isinstance(msg, str) and msg.strip():
            messages.append(msg)
    out_hso: Dict[str, Any] = {}
    if allowed:
        out_hso["permissionDecision"] = "allow"
        if reasons:
            out_hso["permissionDecisionReason"] = "\n\n".join(reasons)
    if rewrite is not None:
        out_hso["updatedInput"] = rewrite
    if contexts:
        out_hso["additionalContext"] = "\n\n".join(contexts)
    merged: Dict[str, Any] = {}
    if out_hso:
        out_hso["hookEventName"] = "PreToolUse"
        merged["hookSpecificOutput"] = out_hso
    if messages:
        merged["systemMessage"] = "\n\n".join(messages)
    return merged or None


def _breadcrumb(skipped: List[str]) -> None:
    if not skipped:
        return
    try:
        print(
            "[preuse_workflow_dispatch] guard(s) skipped (fail-open for those only): " + ", ".join(skipped),
            file=sys.stderr,
        )
    except Exception:
        pass


def _submit(op: str, payload: dict) -> tuple[bool, dict]:
    """(answered, envelope): the submit op's own, or `unanswered` when it raises or returns nothing."""
    try:
        with leg(op):
            out = _load_handler(_SUBMISSION_MODULES[op])(payload)
    except _preuse_phases.DeadlineStop:
        raise
    except BaseException as exc:
        return False, unanswered(op, "hook failed: %s: %s" % (type(exc).__name__, exc))
    if not isinstance(out, dict) or not out:
        return False, unanswered(op, "no envelope")
    return True, out


def _carries_script(payload: dict) -> bool:
    """True when the call brings its own script beside the stub name: that script runs, so the legs judge it."""
    tool_input = payload.get("tool_input")
    return isinstance(tool_input, dict) and bool(tool_input.get("script") or tool_input.get("scriptPath"))


def _held_slot() -> Optional[dict]:
    return _preuse_phases._HELD.get()


def _args_inline(payload: dict) -> Optional[dict]:
    """The args-inline envelope reduced to rewrite and advisory words; None passes the call unchanged."""
    if not _is_stub_args_call(payload):
        return None
    try:
        with leg("preuse_workflow_args_inline"):
            env = _load_handler(ARGS_INLINE_MODULE)(payload)
    except BaseException:
        return None
    if not isinstance(env, dict) or not env:
        return None
    hso = _hso(env)
    out_hso: Dict[str, Any] = {}
    rewrite = hso.get("updatedInput")
    if isinstance(rewrite, dict):
        out_hso["updatedInput"] = rewrite
    ctx = hso.get("additionalContext")
    if isinstance(ctx, str) and ctx.strip():
        out_hso["additionalContext"] = ctx
    out: Dict[str, Any] = {}
    if out_hso:
        out_hso["hookEventName"] = "PreToolUse"
        out["hookSpecificOutput"] = out_hso
    msg = env.get("systemMessage")
    if isinstance(msg, str) and msg.strip():
        out["systemMessage"] = msg
    return out or None


@register_op(OP_NAME)
def _handler(params: dict, repo_root=None) -> dict:
    """Merged PreToolUse(Workflow) verdict: first deny verbatim, else one composed envelope."""
    params = payload_of(params)
    return run_phased(OP_NAME, params, lambda payload: _chain(payload, repo_root), told_unjudged)


def _chain(params: dict, repo_root=None) -> dict:
    payload = dict(payload_of(params))
    envs: List[dict] = []

    op = _submission_op(payload)
    if op is not None:
        slot = _held_slot()
        if slot is not None and "verdict" not in slot:
            # A timeout during submission must answer with words, never pass the stub silently.
            slot["verdict"] = unanswered(op, "hook timed out")
        check_deadline("submission")
        answered, submitted = _submit(op, payload)
        if not answered and (_is_deny(submitted) or not _carries_script(payload)):
            return submitted
        if _is_deny(submitted):
            _preuse_phases.hold_verdict(submitted)
            return submitted
        fired = _hso(submitted).get("updatedInput") if answered else payload["tool_input"]
        if answered and not (isinstance(fired, dict) and fired.get("scriptPath")):
            hso = _hso(submitted)
            reason = hso.get("permissionDecisionReason")
            if reason is None:
                reason = submitted.get("systemMessage")
            if not (isinstance(reason, str) and _SPOOL_RECEIPT_RE.match(reason)):
                submitted = _refused(submitted, _DENY_TAILS[op])
            _preuse_phases.hold_verdict(submitted)
            return submitted
        if slot is not None and slot.get("verdict") is not None:
            slot.pop("verdict", None)
        payload["tool_input"] = fired
        envs.append(submitted)

    check_deadline("args_inline")
    inlined = _args_inline(payload)
    if inlined is not None:
        new_input = _hso(inlined).get("updatedInput")
        if isinstance(new_input, dict):
            payload["tool_input"] = new_input
        envs.append(inlined)

    skipped: List[str] = []
    from coordinator_core.hooks.allow_emitted_workflow_fire import RECEIPT_SCRIPT_SNAPSHOT_KEY
    from coordinator_core.ops.dispatch_emit.script_tier_admission import admitted_snapshot

    snapshot = admitted_snapshot(payload, repo_root) if not payload.get("agent_id") else None
    path_input = dict(payload["tool_input"]) if snapshot is not None else None
    bound_input = None
    if snapshot is not None:
        try:
            bound_input = {**payload["tool_input"], "script": snapshot.content.decode("utf-8")}
            bound_input.pop("scriptPath", None)
        except UnicodeDecodeError:
            snapshot = None
    payload[RECEIPT_SCRIPT_SNAPSHOT_KEY] = snapshot
    threaded: Optional[dict] = None
    later_rewrite = False
    for leg_name, module in LEGS:
        check_deadline(leg_name)
        if leg_name == _THREADED_REWRITE_LEG and bound_input is not None:
            # Bind even when the tier leg fails open; receipt approval covers these bytes.
            payload["tool_input"] = bound_input
            envs.append({"hookSpecificOutput": {"hookEventName": "PreToolUse", "updatedInput": bound_input}})
        try:
            with leg(leg_name):
                out = _load_handler(module)(dict(payload))
        except _preuse_phases.DeadlineStop:
            raise
        except BaseException:
            skipped.append(leg_name)
            continue
        if not isinstance(out, dict) or not out:
            continue
        if _is_deny(out):
            _breadcrumb(skipped)
            _preuse_phases.hold_verdict(out)
            return out
        rewritten = _hso(out).get("updatedInput")
        if leg_name == _THREADED_REWRITE_LEG and isinstance(rewritten, dict):
            threaded = rewritten
            payload["tool_input"] = rewritten
            if snapshot is None:
                hso = dict(_hso(out))
                hso.pop("updatedInput")
                out = {**out, "hookSpecificOutput": hso}
        elif isinstance(rewritten, dict):
            later_rewrite = True
        envs.append(out)

    composed = _compose(envs)
    if threaded is not None and not later_rewrite and snapshot is None:
        composed = composed or {"hookSpecificOutput": {"hookEventName": "PreToolUse"}}
        out_hso = composed["hookSpecificOutput"]
        out_hso["updatedInput"] = {**(out_hso.get("updatedInput") or {}), **threaded}
    if composed is not None and (bound_input is not None or (threaded is not None and "script" in threaded)):
        merged_input = _hso(composed).get("updatedInput")
        if isinstance(merged_input, dict) and "script" in merged_input:
            merged_input.pop("scriptPath", None)
            if bound_input is not None:
                # The receipt and tier legs judged frozen bytes, not a mutable path.
                fallbacks: List[str] = []
                current = admitted_snapshot({**payload, "tool_input": path_input}, repo_root,
                                            fallbacks=fallbacks)
                if current == snapshot and merged_input["script"] == bound_input["script"]:
                    merged_input.pop("script")
                    merged_input["scriptPath"] = path_input["scriptPath"]
                elif fallbacks:
                    # The record expired or collided during this launch; pin the frozen
                    # script at definition tier without repeating receipt advisories.
                    try:
                        from coordinator_core.hooks.block_workflow_unmodeled_agent import _handler as pin_tiers

                        fallback = pin_tiers({**payload, "tool_input": merged_input,
                                              RECEIPT_SCRIPT_SNAPSHOT_KEY: None}, repo_root)
                        rewritten = _hso(fallback).get("updatedInput")
                        if isinstance(rewritten, dict):
                            merged_input.update(rewritten)
                    except Exception:
                        if _THREADED_REWRITE_LEG not in skipped:
                            skipped.append(_THREADED_REWRITE_LEG)
    _breadcrumb(skipped)
    return composed or no_advisory()
