"""Stamp a per-call `timeout` on each code-index entry of the client's user `.claude.json`.

`verdict` classifies the entries in an `mcpServers` dict; `apply` writes the stamp atomically.
Live Claude Code sessions rewrite `.claude.json` from memory, so the stamp can be dropped
after `apply`; the worker-config stamp is the fence engine stages rely on.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from coordinator_core._settings_home import home_dir
from coordinator_core.atomic_replace import atomic_write_bytes
from coordinator_core.install.write_surface import (
    ShapedClause,
    WriteSurfaceDeclaration,
    WriteSurfaceEntry,
)
from coordinator_core.rag_servers import SERVERS

EXAMPLE_RETRIEVAL_REPO_MCP_TOOL_TIMEOUT_MS = 30000
EXAMPLE_RETRIEVAL_REPO_MCP_TOOL_TIMEOUT_MIN_MS = 1000
EXAMPLE_RETRIEVAL_REPO_SERVER_NAME = "project-rag"

WRITE_SURFACE = WriteSurfaceDeclaration(
    writer_id="project-rag-mcp-timeout",
    source_module="coordinator_core.install.example_retrieval_repo_mcp_timeout",
    clauses=(
        ShapedClause(
            discovered_by="apply (config_path param)",
            entry_template=WriteSurfaceEntry(
                kind="file-path",
                path="<caller-supplied-config_path>",
                reason=(
                    "apply stamps a timeout on each code-index mcpServers entry of the client's "
                    "user .claude.json, preserving every other key"
                ),
            ),
        ),
    ),
)


class ProjectRagMcpTimeoutRefused(RuntimeError):
    """The config file is missing or unreadable as a JSON object; the message names the path."""


def user_claude_json_path() -> Path:
    """The client's user `.claude.json`: under CLAUDE_CONFIG_DIR when set, else the home dir."""
    base = Path(os.environ["CLAUDE_CONFIG_DIR"]) if os.environ.get("CLAUDE_CONFIG_DIR") else home_dir()
    return base / ".claude.json"


def timeout_in_range(timeout: Any) -> bool:
    """True for an int (not bool) within EXAMPLE_RETRIEVAL_REPO_MCP_TOOL_TIMEOUT_MIN_MS..EXAMPLE_RETRIEVAL_REPO_MCP_TOOL_TIMEOUT_MS."""
    return (
        isinstance(timeout, int)
        and not isinstance(timeout, bool)
        and EXAMPLE_RETRIEVAL_REPO_MCP_TOOL_TIMEOUT_MIN_MS <= timeout <= EXAMPLE_RETRIEVAL_REPO_MCP_TOOL_TIMEOUT_MS
    )


def _entries(servers: Any) -> dict[str, dict]:
    """The entries of example-retrieval-repo and of the servers it is split into, by name."""
    if not isinstance(servers, dict):
        return {}
    return {name: servers[name] for name in SERVERS if isinstance(servers.get(name), dict)}


def unfenced(servers: Any) -> dict[str, Any]:
    """{server: its timeout} for each code-index entry whose timeout is unset or out of range."""
    return {name: entry.get("timeout") for name, entry in _entries(servers).items()
            if not timeout_in_range(entry.get("timeout"))}


def verdict(servers: dict) -> dict[str, Any]:
    """Classify the code-index entries: `absent` (none), `missing` (one is unfenced), `ok`; `timeout` is the first such entry's."""
    timeouts = [entry.get("timeout") for entry in _entries(servers).values()]
    if not timeouts:
        return {"status": "absent", "timeout": None}
    bad = list(unfenced(servers).values())
    return {"status": "missing" if bad else "ok", "timeout": (bad or timeouts)[0]}


def apply(config_path: Path) -> dict[str, bool]:
    """Stamp the timeout on every unfenced code-index entry; `applied` is False when nothing needed writing.

    Raises `ProjectRagMcpTimeoutRefused` naming the path when the file is missing or not a JSON object.
    """
    config_path = Path(config_path)
    if not config_path.is_file():
        raise ProjectRagMcpTimeoutRefused(f"client config not found: {config_path}")
    try:
        data = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ProjectRagMcpTimeoutRefused(f"client config unreadable: {config_path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ProjectRagMcpTimeoutRefused(f"client config is not a JSON object: {config_path}")
    servers = data.get("mcpServers")
    from coordinator_core.install import resolution_journal

    if verdict(servers if isinstance(servers, dict) else {})["status"] != "missing":
        resolution_journal.record_resolution(WRITE_SURFACE.writer_id, 0, [])
        return {"applied": False}
    for name in unfenced(servers):
        servers[name]["timeout"] = EXAMPLE_RETRIEVAL_REPO_MCP_TOOL_TIMEOUT_MS
    atomic_write_bytes(config_path, json.dumps(data, indent=2, ensure_ascii=False).encode("utf-8"))
    resolution_journal.record_resolution(
        WRITE_SURFACE.writer_id, 0, [WriteSurfaceEntry(kind="file-path", path=str(config_path))],
    )
    return {"applied": True}
