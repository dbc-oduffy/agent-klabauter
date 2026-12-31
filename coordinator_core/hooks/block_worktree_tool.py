"""coordinator_core.hooks.block_worktree_tool — PreToolUse
(EnterWorktree|ExitWorktree) op.

Ported from coordinator-content-repo `coordinator/hooks/scripts/block-worktree-tool.py` per
docs/plans/2026-09-18-doe-holds-no-scripts.md chunk W4-C9. Structurally bans
the harness worktree-lifecycle tools from every session in this fleet:
worktrees degrade on Windows and do not scale to the concurrent-agent shape
this coordinator system runs (multiple sessions sharing one working tree with
scoped, disjoint file paths — see `CLAUDE.md`'s "Parallel agents share one
tree" rule and `state/lessons/`).

Block predicate: DENY `EnterWorktree` unconditionally. ALLOW `ExitWorktree`
unconditionally — leaving a worktree is cleanup, never the thing this guard
exists to stop; blocking an exit path would trap an agent already inside a
worktree with no way out.

No marker file and no environment variable lifts the ban: an agent can write either before its
own next call. The message leads with the sanctioned alternative (design-as-offers): dispatch
into the same tree with scoped, disjoint paths, and escalate to the EM if branch-level
isolation is genuinely needed.

Spec backlink: docs/plans/2026-09-18-doe-holds-no-scripts.md § W4-C9
"""

from __future__ import annotations

from coordinator_core._hook_envelope import deny, no_advisory, payload_of
from coordinator_core.hooks.support.message_envelope import compose, render
from coordinator_core.ipc import register_op
from coordinator_core.machine_profile import apply_guard_level

GUARD_NAME = "block-worktree-tool"

_WIKI_ANCHOR = "coordinator/docs/wiki/guard-message-concision.md#worktree-ban-rationale"

_DENY_PROSE = (
    "Worktrees banned (break Windows, don't scale to concurrent dispatch). "
    "Use scoped, disjoint paths; escalate to the EM for branch isolation."
)


def _deny_message(env: object = None) -> str:
    return render(compose(_DENY_PROSE, anchor=_WIKI_ANCHOR), env=env)


@register_op("hooks.block_worktree_tool")
def _handler(params: dict, repo_root=None) -> dict:
    params = payload_of(params)
    tool_name = params.get("tool_name") or ""

    if tool_name != "EnterWorktree":
        return no_advisory()

    return apply_guard_level(
        GUARD_NAME, deny("PreToolUse", _deny_message(params.get("env")))
    ) or no_advisory()
