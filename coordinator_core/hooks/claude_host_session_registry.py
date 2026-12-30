"""coordinator_core.hooks.claude_host_session_registry -- SessionStart/SessionEnd op registering the Claude session in the host session registry.

Port of coordinator-content-repo `coordinator/hooks/scripts/claude_host_session_registry.py`.
"""

from __future__ import annotations

import sys

from coordinator_core._hook_envelope import payload_of
from coordinator_core.hooks._envelope import no_advisory
from coordinator_core.ipc import register_op

_EVENTS = ("SessionStart", "SessionEnd")


def run(payload: dict, directory=None) -> str:
    """Apply the lifecycle event: `registered`, `ended`, or `skipped` for another event; engine refusals propagate."""
    event = payload.get("hook_event_name")
    if event not in _EVENTS:
        return "skipped"
    from coordinator_core.session import host_session_registry

    if event == "SessionStart":
        host_session_registry.register_claude_current(payload, directory)
        return "registered"
    host_session_registry.unregister_claude(payload.get("session_id") or "", directory, payload=payload)
    return "ended"


@register_op("hooks.claude_host_session_registry")
def _handler(params: dict, repo_root=None) -> dict:
    params = payload_of(params)
    try:
        run(params)
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write(f"claude-host-session-registry: {type(exc).__name__}: {exc}\n")
    return no_advisory()
