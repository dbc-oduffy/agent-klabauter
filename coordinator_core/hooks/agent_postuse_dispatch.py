"""
coordinator_core.hooks.agent_postuse_dispatch — PostToolUse(Agent) fan-in dispatcher op.

Purpose: fold the two ENGINE-side `PostToolUse` hooks whose matcher is exactly
`Agent` — the audit-log append and the dispatched-agent bookkeeping — into a
single op, so DoE's `hooks.json` carries one registration where it carries two.
Each registration is a fresh interpreter start (~27ms spawn floor plus its own
import), and both of these already reach this engine; the second process buys
nothing but the spawn.

WHY THIS OP EXISTS BESIDE `postuse_advisory_dispatch` RATHER THAN INSIDE IT.
That op is the obvious host — it already folds four checks and its matcher
(`Write|Edit|MultiEdit|NotebookEdit|Agent`) is a superset of this one. Folding
into it is wrong for a reason that is a registry fact, not a preference:

    op_scopes.py:  hooks.postuse_advisory_dispatch  -> "none"
                   hooks.agent_completion_log       -> "common_dir"
                   hooks.track_dispatched_agents    -> "common_dir"

A fan-in takes the UNION of its members' scope and class. Folding these two into
the advisory dispatcher widens that registration from `none` to `common_dir` on
every `Write`/`Edit`/`MultiEdit`/`NotebookEdit` fire — the highest-traffic
PostToolUse path on the box — to serve the `Agent` leg alone. The same argument
runs on matcher cost: Write/Edit fires dominate Agent fires, so folding in makes
both legs evaluate a `tool_name` gate on the common path to save a spawn on the
rare one. Keeping the classes apart lets each registration keep its own scope.

WHAT IS DELIBERATELY NOT FOLDED HERE.

  - `hooks.cater_subagent_start`. `track-dispatched-agents.py` is registered on
    TWO events; that op is its `SubagentStart` leg, a separate registration on a
    separate event. Only the `PostToolUse|Agent` leg folds.
  - `runtime-tripwire-em-check.py`, the third `Agent`-matcher registration. Its
    two engine ops (`hooks.subagent_arrival_check`,
    `hooks.subagent_zero_tool_use_surface`) return DOMAIN results — an
    `_envelope(state, agent_id, path, reason)` and a store read — not hook
    envelopes, and the stub composes the advisory prose itself across four text
    builders. That prose is doctrine-plane and has no op behind it, so folding
    it is a port across the DR-047 boundary rather than a composition. It stays
    its own registration until that port is funded.

THE FOLD IS ADDITIVE, NOT A MIGRATION. Both legs stay registered under their own
op names and keep their own direct callers; nothing moves. This module calls
their public `run` entry points and merges the results. That mirrors
`postuse_advisory_dispatch`'s own fold of `nudge_unauthorized_handoff`, which
likewise left the folded op registered for direct callers.

Merge contract:
    N of 2 emit advisory text -> post_advisory("\\n\\n".join, in
                                 completion-log / dispatch-tracking order)
    none emit                 -> no_advisory()

Both legs are write ops that return `no_advisory()` today, so the merge is
`no_advisory()` in practice. The merge is written for text anyway rather than
hardcoding an empty return: a leg that grows an advisory later must not need
this module edited to be heard, which is exactly the silent-drop shape
`_EAGER_HOOK_MODULES` exists to close off one level up.

PAYLOAD FLATTENING — engine-side, per-op, not a caller-side stub.
The HTTP hook transport forwards the harness's raw, nested `PostToolUse`
payload verbatim (`{session_id, tool_name, tool_input: {...},
tool_response: {...}}`) — it has no stub to pre-flatten it, unlike the
`command`-registration transport whose shell stub already extracts the flat
scalars each leg wants. `_flatten_hook_payload` derives those flat scalars
HERE, so both transports can reach this op with the same effect. It does not
widen either leg's accepted shape — a payload it cannot interpret raises
`CallerFacingValidationError`, preserving the `-32602` a malformed payload
already got before this adapter existed.

PER-OP, NOT A SHARED `hooks.*` BOUNDARY. `docs/decisions/DR-foreign-op-
registration-seam.md` (C3 of this op's own plan) settled the adjacent
question — a foreign op registers by declared import into `OP_MODULE_MAP`,
one entry per op key, never through a shared registration boundary that
would also be the natural home for a shared payload adapter. With no such
boundary, flattening lives beside the one op that needs it; a second hook
op with the same nested-payload shape gets its own adapter, not a shared one
inferred from this module.

Negative-spec:
    - NO handler-level `tool_name` gate. The registration's matcher is exactly
      `Agent`; re-checking it here would be a second copy of somebody else's
      config, drifting silently — the same reason `hook_http.SERVED_EVENTS` is a
      set rather than a dispatch table.
    - NO leg may fail the other. Each is awaited with its exception captured, so
      a raising audit-log write cannot suppress the bookkeeping write. A fan-in
      that lets one member take down its siblings is strictly worse than the two
      separate processes it replaces, because the failure is no longer isolated
      by the process boundary.
    - DOES NOT re-implement either leg. If a behaviour question is asked of this
      module, the answer is in the leg's own module.
    - DOES NOT widen the op to accept an arbitrary shape. `_flatten_hook_payload`
      raises `CallerFacingValidationError` (-> `-32602`) on a payload it cannot
      derive flat scalars from; it never silently degrades to an empty flat dict.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

from coordinator_core._hook_envelope import payload_of
from coordinator_core.ipc import CallerFacingValidationError, register_op
from coordinator_core.hooks._envelope import no_advisory, post_advisory
from coordinator_core.hooks import agent_completion_log, track_dispatched_agents


#: Generator-provenance declaration: this op writes nothing itself. Its legs
#: write only inside the session hub (session_hub_path.hub_for_common) — see their own
#: GENERATES declarations.
GENERATES: list = []


_LEGS = (
    ("agent_completion_log", agent_completion_log.run),
    ("track_dispatched_agents", track_dispatched_agents.run),
)


ADVISORY_TEXT = (
    "Reply is over budget; the full text is in your sidecar at {sidecar_path}. "
    "We want your opinions and feedback, and the sidecar makes them easy to share and act on. "
    "Reply with a status line and the sidecar path."
)


def _flatten_hook_payload(params: dict) -> dict:
    if not isinstance(params, dict):
        raise CallerFacingValidationError(
            "hooks.agent_postuse_dispatch: params must be an object, got "
            f"{type(params).__name__}"
        )

    if "tool_input" not in params and "tool_response" not in params:
        return params

    tool_input = params.get("tool_input", {})
    tool_response = params.get("tool_response", {})
    if tool_input is None:
        tool_input = {}
    if tool_response is None:
        tool_response = {}
    if not isinstance(tool_input, dict) or not isinstance(tool_response, dict):
        raise CallerFacingValidationError(
            "hooks.agent_postuse_dispatch: 'tool_input'/'tool_response' must be "
            "objects when present, got "
            f"tool_input={type(tool_input).__name__} tool_response={type(tool_response).__name__}"
        )

    flat = dict(params)
    flat["description"] = tool_input.get("description")
    flat["subagent_type"] = tool_input.get("subagent_type")
    flat["name"] = tool_input.get("name")
    flat["dispatched_agent_id"] = tool_response.get("agentId")
    flat["dispatched_agent_id_snake"] = tool_response.get("agent_id")
    flat["dispatched_model"] = (
        tool_response.get("resolvedModel")
        or tool_response.get("model")
        or tool_input.get("model")
    )
    return flat


def _advisory_text(result) -> str:
    if not isinstance(result, dict):
        return ""
    hso = result.get("hookSpecificOutput")
    if not isinstance(hso, dict):
        return ""
    return str(hso.get("additionalContext") or "")


def _response_text(tool_response) -> str:
    """The reply text of an Agent `tool_response`: its text content blocks, or a bare string field."""
    if not isinstance(tool_response, dict):
        return ""
    content = tool_response.get("content")
    if isinstance(content, list):
        return "\n".join(
            str(b.get("text") or "")
            for b in content
            if isinstance(b, dict) and b.get("type", "text") == "text" and b.get("text")
        )
    for key in ("content", "result", "text"):
        if isinstance(tool_response.get(key), str):
            return tool_response[key]
    return ""


def _response_with_text(tool_response: dict, text: str) -> dict | None:
    """A copy of `tool_response` in its own shape with only the reply text replaced; None when it has no text field."""
    shaped = dict(tool_response)
    content = tool_response.get("content")
    if isinstance(content, list):
        blocks, placed = [], False
        for block in content:
            is_text = isinstance(block, dict) and block.get("type", "text") == "text"
            if not is_text:
                blocks.append(block)
            elif not placed:
                blocks.append({**block, "text": text})
                placed = True
        if not placed:
            blocks.append({"type": "text", "text": text})
        shaped["content"] = blocks
        return shaped
    for key in ("content", "result", "text"):
        if isinstance(tool_response.get(key), str):
            shaped[key] = text
            return shaped
    return None


def _shape_agent_reply(flat_params: dict, repo_root) -> tuple[str, dict | None] | None:
    """Advisory text and, when `terse_reply.SHAPING_ENABLED`, the shaped `tool_response`.

    None when the reply is already terse or any step fails; never raises, never blocks. The
    full text is persisted to the provisioned sidecar before anything is shortened.
    """
    try:
        from coordinator_core.hooks.subagent_zero_tool_use import (
            _compose_shaped_reply,
            _persist_final_report_sync,
            _report_is_persisted,
        )
        from coordinator_core.lifecycle import git_common_dir, main_worktree_root
        from coordinator_core.subagent_sandbox import terse_reply as tr
        from coordinator_core.subagent_sandbox.provision_report import _read_sidecar_pointer

        tool_response = flat_params.get("tool_response")
        text = _response_text(tool_response)
        if not text or not tr.needs_shaping(text):
            return None
        sidecar = None
        persisted = False
        worktree_root = ""
        if repo_root:
            try:
                common = git_common_dir(repo_root)
            except RuntimeError:
                common = Path(str(repo_root))
            worktree_root = str(main_worktree_root(common))
        agent_id = flat_params.get("dispatched_agent_id") or ""
        if worktree_root and agent_id:
            try:
                sidecar = _read_sidecar_pointer(worktree_root, agent_id, kind="report")
            except Exception:  # noqa: BLE001 -- pointer resolution reaches foreign code
                sidecar = None
            if sidecar:
                _persist_final_report_sync(
                    worktree_root, agent_id, text, str(flat_params.get("session_id") or "")
                )
                persisted = _report_is_persisted(worktree_root, sidecar)
        if not sidecar:
            marked = tr.parse_sidecar_marker(text)
            if marked and not (Path(marked).is_absolute() or ".." in Path(marked).parts):
                sidecar = marked
        advisory = ADVISORY_TEXT.format(sidecar_path=sidecar or "(none provisioned)")
        if not (tr.SHAPING_ENABLED and sidecar and persisted):
            return advisory, None
        reply = _compose_shaped_reply(worktree_root, sidecar, text)
        return advisory, _response_with_text(tool_response, reply)
    except Exception:  # noqa: BLE001 -- a PostToolUse op never bricks the dispatch
        return None


@register_op("hooks.agent_postuse_dispatch")
async def _handler(params: dict, repo_root=None) -> dict:
    payload = payload_of(params)
    flat_params = _flatten_hook_payload(payload if isinstance(params, dict) else params)

    results = await asyncio.gather(
        *(leg(flat_params, repo_root) for _label, leg in _LEGS),
        return_exceptions=True,
    )

    texts = []
    for (label, _leg), result in zip(_LEGS, results):
        if isinstance(result, BaseException):
            print(
                "agent_postuse_dispatch: leg=%s raised %s: %s — its sibling legs are "
                "unaffected" % (label, type(result).__name__, result),
                file=sys.stderr,
            )
            continue
        text = _advisory_text(result)
        if text:
            texts.append(text)

    shaped = None
    if isinstance(flat_params, dict) and "tool_response" in flat_params:
        shaped = await asyncio.to_thread(_shape_agent_reply, flat_params, repo_root)
    if shaped:
        texts.append(shaped[0])

    if not texts:
        return no_advisory()
    envelope = post_advisory("\n\n".join(texts))
    if shaped and shaped[1] is not None:
        envelope["hookSpecificOutput"]["updatedToolOutput"] = shaped[1]
    return envelope


# DoE hooks.json (2e63a74d9) names this op by the script-basename convention
# (postuse-agent-dispatch.py -> hooks.postuse_agent_dispatch), which does NOT
# match this module's historical handler name (hooks.agent_postuse_dispatch,
# word order swapped). Register the same handler under BOTH names rather than
# renaming the canonical one out from under any other caller still using it.
register_op("hooks.postuse_agent_dispatch", _handler)
