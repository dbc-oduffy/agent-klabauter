"""
coordinator_core.hooks.workflow_step_dispatch — SubagentStart/SubagentStop advisory op.

DoE's hooks.json wires `hook-run --advisory hooks.workflow_step_dispatch` on both
subagent events. No workflow step is matched by this op today, so the answer is
always an advisory success with no injection. On SubagentStop it also settles the
shell own-edit windows the agent left open (a failed command sends no PostToolUse).

Negative-spec:
    Spawns no process. SubagentStart, and a stop with no agent_id, perform no file
    I/O: a hook that fires on every subagent start must cost one registry lookup.
    Adding a matcher here must keep that: no subprocess, no git, no disk read
    on the no-match path.
"""

from __future__ import annotations

import asyncio

from coordinator_core.hooks._envelope import no_advisory, payload_of
from coordinator_core.ipc import register_op


GENERATES: list = []


def _settle_shell_windows(params: dict) -> None:
    """On SubagentStop, credit and end the agent's open own-edit windows; fails open."""
    try:
        payload = payload_of(params)
        if payload.get("hook_event_name") != "SubagentStop" or not payload.get("agent_id"):
            return
        from coordinator_core.write_guards import record_run_own_edit

        record_run_own_edit.settle_shell_windows(payload)
    except Exception:
        return


@register_op("hooks.workflow_step_dispatch")
async def _handler(params: dict, repo_root=None) -> dict:
    await asyncio.to_thread(_settle_shell_windows, params)  # off the loop: a settle sweeps and writes files
    return no_advisory()


run = _handler
