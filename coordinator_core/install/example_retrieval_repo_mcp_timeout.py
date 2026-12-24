"""Stamp a per-call `timeout` on the example-retrieval-repo entry of the client's user `.claude.json`.

`verdict` classifies the entry in an `mcpServers` dict; `apply` writes the stamp atomically.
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
                    "apply stamps mcpServers.project-rag.timeout into the client's "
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


def verdict(servers: dict) -> dict[str, Any]:
    """Classify the example-retrieval-repo entry: `absent` (no entry), `missing` (timeout unset or out of range), `ok`."""
    entry = servers.get(EXAMPLE_RETRIEVAL_REPO_SERVER_NAME) if isinstance(servers, dict) else None
    if not isinstance(entry, dict):
        return {"status": "absent", "timeout": None}
    timeout = entry.get("timeout")
    return {"status": "ok" if timeout_in_range(timeout) else "missing", "timeout": timeout}


def apply(config_path: Path) -> dict[str, bool]:
    """Stamp the timeout on the example-retrieval-repo entry; `applied` is False when nothing needed writing.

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
    servers[EXAMPLE_RETRIEVAL_REPO_SERVER_NAME]["timeout"] = EXAMPLE_RETRIEVAL_REPO_MCP_TOOL_TIMEOUT_MS
    atomic_write_bytes(config_path, json.dumps(data, indent=2, ensure_ascii=False).encode("utf-8"))
    resolution_journal.record_resolution(
        WRITE_SURFACE.writer_id, 0, [WriteSurfaceEntry(kind="file-path", path=str(config_path))],
    )
    return {"applied": True}
