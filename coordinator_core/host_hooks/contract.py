"""Host-neutral hook contract: HostEvent, per-host neutral fallback, Adapter protocol.

Stdlib only: the shim imports this on a cold interpreter, so nothing here may pull in the engine.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import os
from typing import Any, Dict, Mapping, Optional, Protocol, runtime_checkable

from coordinator_core.install.host_registry import REGISTRY

#: invariant: not `host_registry.FOREIGN` (engine hosts only); muse is foreign without being an engine host.
HOSTS = tuple(s.id for s in REGISTRY if s.foreign)
HOST_CODEX, HOST_AGY, HOST_GROK, HOST_MUSE, HOST_MISTRAL = "codex", "agy", "grok", "muse", "mistral"
#: invariant: vibe's native child spawn is `agents.spawn` (mistral-vibe 3.1.5, `task` retired); muse's name is unverified, so the host family keys the steer.
NATIVE_SPAWN_TOOLS = frozenset({
    "spawn_agent", "spawn_subagent", "Agent", "agents.spawn", "invoke_subagent", "Task", "Subagent",
})
assert {HOST_CODEX, HOST_AGY, HOST_GROK, HOST_MUSE, HOST_MISTRAL} <= set(HOSTS), "HOST_* constants must be registry foreign ids"

# A verdict is the engine's decision for one event: {"decision": "allow"|"deny"|"ask", "reason": str}.
Verdict = Mapping[str, Any]


@dataclass(frozen=True)
class HostEvent:
    """One host hook event, normalised. `session_id` comes from the payload, never from env."""

    host: str
    event: str
    session_id: str
    tool_name: str = ""
    tool_input: Mapping[str, Any] = field(default_factory=dict)
    cwd: str = ""
    metadata: Mapping[str, Any] = field(default_factory=dict)


_NON_EM_ENV_ROLES = frozenset({"worker", "reviewer", "subagent", "workflow-agent", "agent"})


def worker_env_agent_id(session_id: str = "", environ: Optional[Mapping[str, str]] = None) -> str:
    """Synthetic non-empty `agent_id` when child/worker env markers prove this hook process is a non-EM worker."""
    env = os.environ if environ is None else environ
    role = (env.get("COORDINATOR_AGENT_ROLE") or "").strip().lower()
    if role in _NON_EM_ENV_ROLES:
        return session_id or f"env-{role}"
    if (env.get("COORDINATOR_AGENT_WORKER") or "").strip().lower() not in ("", "0", "false", "no"):
        return session_id or "env-worker"
    parent = (env.get("COORDINATOR_PARENT_SESSION_ID") or "").strip()
    if parent and parent != session_id:
        return session_id or f"child-of-{parent}"
    return ""


def neutral_fallback(host: str) -> Dict[str, Any]:
    """The answer that changes nothing on `host` when no verdict exists.

    Codex: `{}` lets the operation continue. agy: `{}` is fail-closed (the call is denied), and an
    `ask` stalls a subagent that cannot answer it, so the no-verdict answer is an explicit allow (DR-402:
    the backstop holds irreversible denies; no other guard denies recoverable work). Its reason keeps
    "guard did not run": the fail-open benchmarks detect a no-verdict answer by that phrase.
    grok and muse: `{}` (Claude-shaped, fail-open). mistral: `{}` (no decision, the call runs).
    """
    if host in (HOST_CODEX, HOST_GROK, HOST_MUSE, HOST_MISTRAL):
        return {}
    if host == HOST_AGY:
        return {"decision": "allow", "reason": "coordinator: guard did not run, allowing"}
    raise ValueError("unknown host: %r" % (host,))


@runtime_checkable
class Adapter(Protocol):
    """Per-host translation of a raw hook payload to a HostEvent and a verdict back to the host shape."""

    def adapt_event(self, payload: Mapping[str, Any]) -> HostEvent: ...

    def render(self, host_event: HostEvent, verdict: Verdict) -> Dict[str, Any]: ...


def adapter_for(host: str) -> Adapter:
    if host == HOST_CODEX:
        from coordinator_core.host_hooks.codex_adapter import CodexAdapter

        return CodexAdapter()
    if host == HOST_GROK:
        from coordinator_core.host_hooks.grok_adapter import GrokAdapter

        return GrokAdapter()
    if host == HOST_AGY:
        from coordinator_core.host_hooks.agy_adapter import AgyAdapter

        return AgyAdapter()
    if host == HOST_MUSE:
        from coordinator_core.host_hooks.muse_adapter import MuseAdapter

        return MuseAdapter()
    if host == HOST_MISTRAL:
        from coordinator_core.host_hooks.mistral_adapter import MistralAdapter

        return MistralAdapter()
    raise ValueError("unknown host: %r" % (host,))
