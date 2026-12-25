"""Scoped MCP server config for a headless claude worker.

A worker's ``--allowedTools`` grant names MCP tools as ``mcp__<server>__<tool>``;
``servers_for`` turns that grant into the one server set the worker may load, as a
``--mcp-config`` file for ``--strict-mcp-config``, so no other configured server's
instructions reach it.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Iterable

from coordinator_core._settings_home import claude_config_dir
from coordinator_core.install.example_retrieval_repo_mcp_timeout import (
    EXAMPLE_RETRIEVAL_REPO_MCP_TOOL_TIMEOUT_MS,
    timeout_in_range,
    user_claude_json_path,
)
from coordinator_core.rag_servers import RAG_SERVER, SERVERS

_MCP_TOOL = re.compile(r"^mcp__(.+?)__")
_PLUGIN_ROOT_VAR = "${CLAUDE_PLUGIN_ROOT}"


class WorkerMcpConfigRefused(RuntimeError):
    """A granted MCP server has no launch entry anywhere Claude Code reads one; names the server key."""


def server_names(allowed_tools: Iterable[str]) -> list[str]:
    """The distinct server names of the ``mcp__<server>__<tool>`` entries in a grant, in first-seen order."""
    names: list[str] = []
    for tool in allowed_tools:
        match = _MCP_TOOL.match(tool)
        if match and match.group(1) not in names:
            names.append(match.group(1))
    return names


def _load_object(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _user_servers() -> dict[str, Any]:
    """``mcpServers`` of the user's ``.claude.json``: under CLAUDE_CONFIG_DIR when set, else the home dir."""
    servers = _load_object(user_claude_json_path()).get("mcpServers")
    return servers if isinstance(servers, dict) else {}


def _plugin_entry(name: str) -> dict[str, Any] | None:
    """The launch entry for ``name`` from an installed plugin's ``.mcp.json``, else None."""
    plugins = _load_object(claude_config_dir() / "plugins" / "installed_plugins.json").get("plugins")
    if not isinstance(plugins, dict):
        return None
    for installs in plugins.values():
        for install in installs if isinstance(installs, list) else []:
            root = install.get("installPath") if isinstance(install, dict) else None
            if not isinstance(root, str):
                continue
            servers = _load_object(Path(root) / ".mcp.json").get("mcpServers")
            entry = servers.get(name) if isinstance(servers, dict) else None
            if isinstance(entry, dict):
                return json.loads(json.dumps(entry).replace(_PLUGIN_ROOT_VAR, json.dumps(root)[1:-1]))
    return None


def fenced_entry(name: str, entry: dict[str, Any]) -> dict[str, Any]:
    """``entry`` unchanged, except a code-index server gets a copy carrying the per-call ``timeout`` unless it holds an in-range int.

    The one stamping rule: ``servers_for`` and the hang probe both build code-index entries through it.
    """
    if name not in SERVERS:
        return entry
    if timeout_in_range(entry.get("timeout")):
        return entry
    return {**entry, "timeout": EXAMPLE_RETRIEVAL_REPO_MCP_TOOL_TIMEOUT_MS}


def _launch_entry(name: str, user: dict[str, Any]) -> dict[str, Any] | None:
    """The user's own ``mcpServers`` entry for ``name``, else the one an installed plugin declares."""
    return user.get(name) if isinstance(user.get(name), dict) else _plugin_entry(name)


def served_tools(allowed_tools: Iterable[str]) -> tuple[str, ...]:
    """``allowed_tools`` without the code-index servers this box has no launch entry for.

    A box serves example-retrieval-repo, the servers it is split into, or both. With none of them the example-retrieval-repo tools stay,
    so ``servers_for`` refuses by that name.
    """
    tools = tuple(allowed_tools)
    user = _user_servers()
    served = {name for name in server_names(tools) if name not in SERVERS or _launch_entry(name, user) is not None}
    if served.isdisjoint(SERVERS):
        served.add(RAG_SERVER)
    return tuple(tool for tool in tools if not (found := _MCP_TOOL.match(tool)) or found.group(1) in served)


def servers_for(allowed_tools: Iterable[str], artifact_dir: Path) -> Path:
    """Write ``{"mcpServers": {...}}`` for the servers ``allowed_tools`` names to ``artifact_dir/mcp.json``.

    Each entry is the user's own ``mcpServers`` entry, else the one an installed plugin's
    ``.mcp.json`` declares. Raises ``WorkerMcpConfigRefused`` naming the server when a granted
    server has no entry, or when the grant names no server at all.
    """
    names = server_names(allowed_tools)
    if not names:
        raise WorkerMcpConfigRefused("worker grant names no mcp__<server>__ tool; no MCP server to scope to")
    user = _user_servers()
    config: dict[str, Any] = {}
    for name in names:
        entry = _launch_entry(name, user)
        if entry is None:
            raise WorkerMcpConfigRefused(
                f"granted MCP server {name!r} has no launch entry: add mcpServers.{name} to the user's "
                f".claude.json or install the plugin that declares it")
        config[name] = fenced_entry(name, entry)
    path = Path(artifact_dir) / "mcp.json"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump({"mcpServers": config}, handle, indent=2)
    return path
