"""Lane-keyed agent() opts: agent type, model, MCP set and optional tools list pinned in one place."""
from __future__ import annotations

import json
import sys
from typing import Optional

LEAN_EDITOR_AGENT_TYPE = "coordinator:lean-editor"
LEAN_SHELL_AGENT_TYPE = "coordinator:lean-shell"
FALLBACK_AGENT_TYPE = "general-purpose"

#: invariant: no lane dispatches these (12-24 KB bodies); the XS script and the helper both refuse them.
HEAVY_AGENT_TYPES = frozenset({"coordinator:executor", "coordinator:code-reviewer", "coordinator:test-runner"})

ROLES = ("executor", "mechanical")

#: The narrowest built-in tool list a lean-editor needs; on a Windows host the shell tool is PowerShell, so it
#: joins the list there or the executor would have no shell.
_XS_EXECUTOR_TOOLS = ("Read", "Edit", "Bash")


def _xs_executor_tools() -> list:
    tools = list(_XS_EXECUTOR_TOOLS)
    if sys.platform == "win32":
        tools.append("PowerShell")
    return tools

#: Lanes wired to the helper. `s` reuses it later as a separate ask; only `xs` is wired now.
_LANES = {
    "xs": {
        "executor": {"agent_type": LEAN_EDITOR_AGENT_TYPE, "model": "sonnet", "effort": "low"},
        "mechanical": {"agent_type": LEAN_SHELL_AGENT_TYPE, "model": "haiku", "effort": "low"},
        "mcp_servers": (),
        "tools": {"executor": _xs_executor_tools},
    },
}


def lane_agent_opts(
    lane: str,
    role: str = "executor",
    *,
    lean_available: bool = True,
    guarded_surface: bool = False,
    tools: Optional[list] = None,
) -> dict:
    """The agent() opts dict for `role` in `lane`: `agentType`, `model`, `effort`, `mcpServers`, `workerScope` (and `tools` when set).

    `workerScope: True` asks the headless claude worker to launch with project settings plus the coordinator
    plugin only (`run_agent` resolves it; an unresolved plugin root means the full-settings launch).

    `lean_available` is the session's `leanAgentsAvailable`; when False the executor is `general-purpose`, never a
    heavy type. `guarded_surface` (a guard, contract or doctrine surface in the sizing) lifts the executor to opus
    on `general-purpose`, since the lean types pin their model. `tools` overrides the lane's tools slot (the xs executor
    defaults to Read, Edit, Bash, plus PowerShell on Windows; a role with no list gets the harness default). The result is a fresh dict; an unknown lane or role raises ValueError.
    """
    spec = _LANES.get(lane)
    if spec is None:
        raise ValueError(f"unknown lane {lane!r}; wired lanes: {sorted(_LANES)}")
    if role not in ROLES:
        raise ValueError(f"unknown role {role!r}; roles: {list(ROLES)}")
    row = spec[role]
    agent_type, model = row["agent_type"], row["model"]
    if role == "executor" and guarded_surface:
        agent_type, model = FALLBACK_AGENT_TYPE, "opus"
    elif not lean_available:
        agent_type = FALLBACK_AGENT_TYPE
    if agent_type in HEAVY_AGENT_TYPES:
        raise ValueError(f"lane {lane!r} may not dispatch heavy agent type {agent_type!r}")
    opts = {
        "agentType": agent_type,
        "model": model,
        "effort": row["effort"],
        "mcpServers": list(spec["mcp_servers"]),
        "workerScope": True,
    }
    chosen_tools = tools if tools is not None else spec["tools"].get(role)
    if callable(chosen_tools):
        chosen_tools = chosen_tools()
    if chosen_tools is not None:
        opts["tools"] = list(chosen_tools)
    return opts


def lane_agent_opts_js(lane: str, role: str = "executor", **kwargs) -> str:
    """`lane_agent_opts` serialised as the body of a JS object literal (no braces), ready to splice into an agent() call."""
    opts = lane_agent_opts(lane, role, **kwargs)
    return ", ".join(f"{key}: {json.dumps(value)}" for key, value in opts.items())
