"""Run-scoped example-retrieval-repo MCP isolation: validate the spec, build per-backend argv, write the stage receipt.

A run's ``mcp_isolation`` spec names one private loopback example-retrieval-repo listener. ``claude_argv`` and
``codex_argv`` replace the user's MCP set for one spawn with only that listener; ``write_receipt``
records what the stage launched with.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from coordinator_core.install.host_install_codex import DEFAULT_PORT, expected_url
from coordinator_core.install.example_retrieval_repo_mcp_timeout import EXAMPLE_RETRIEVAL_REPO_SERVER_NAME
from coordinator_core.ops.workflow_fire.worker_mcp_config import fenced_entry

FIELD = "mcp_isolation"
_KEYS = frozenset({"example_retrieval_repo_url"})
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
RECEIPT_NAME = "mcp-isolation.json"


def _port(url: str) -> int | None:
    parts = urlsplit(url)
    port = parts.port
    if port is None:
        port = {"http": 80, "https": 443}.get(parts.scheme)
    return port


def forbidden_ports() -> list[int]:
    """Sorted ports no private listener may use: the held shared default plus the env-derived shared port.

    The default port comes from the module constant, never from env, so a process-local
    ``PROJECT_RAG_HTTP_PORT`` cannot un-forbid it.
    """
    ports = {int(DEFAULT_PORT)}
    env_port = _port(expected_url(os.environ))
    if env_port is not None:
        ports.add(env_port)
    return sorted(ports)


def validate(value: Any) -> dict[str, str] | None:
    """``None`` for ``None``; else ``{"example_retrieval_repo_url": url}``.

    Raises ``ValueError`` naming ``mcp_isolation`` when ``value`` is not a dict, carries an unknown
    key, names a non-http(s) or non-loopback url, or names the shared listener's port on any
    loopback spelling (the shared address is ``host_install_codex.expected_url(os.environ)``).
    """
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError(f"{FIELD} must be an object with example_retrieval_repo_url")
    unknown = sorted(set(value) - _KEYS)
    if unknown:
        raise ValueError(f"{FIELD} has unknown keys {unknown}; allowed: {sorted(_KEYS)}")
    url = value.get("example_retrieval_repo_url")
    if not isinstance(url, str) or not url.strip():
        raise ValueError(f"{FIELD}.example_retrieval_repo_url must be a non-empty string")
    url = url.strip()
    try:
        parts = urlsplit(url)
        port = _port(url)
        forbidden = forbidden_ports()
    except ValueError as exc:
        raise ValueError(f"{FIELD}.example_retrieval_repo_url is not a valid url: {exc}") from exc
    if parts.scheme not in ("http", "https"):
        raise ValueError(f"{FIELD}.example_retrieval_repo_url must be an http(s) url")
    if (parts.hostname or "").lower() not in _LOOPBACK_HOSTS:
        raise ValueError(f"{FIELD}.example_retrieval_repo_url must name a loopback host (127.0.0.1, localhost, ::1)")
    if port is not None and port in forbidden:
        raise ValueError(f"{FIELD}.example_retrieval_repo_url names the shared example-retrieval-repo listener (port {port})")
    return {"example_retrieval_repo_url": url}


def claude_argv(spec: dict[str, str], agent_dir: Path) -> list[str]:
    """Write ``agent_dir/mcp.json`` naming only example-retrieval-repo at the private url; return the strict-config argv."""
    entry = fenced_entry(EXAMPLE_RETRIEVAL_REPO_SERVER_NAME, {"type": "http", "url": spec["example_retrieval_repo_url"]})
    path = Path(agent_dir) / "mcp.json"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump({"mcpServers": {EXAMPLE_RETRIEVAL_REPO_SERVER_NAME: entry}}, handle, indent=2)
    return ["--strict-mcp-config", "--mcp-config", str(path)]


def codex_argv(spec: dict[str, str]) -> list[str]:
    """Blank the user's MCP servers, then add the private example-retrieval-repo url.

    Blank first: overriding only ``.url`` would merge into a foreign user entry and leave its other keys live.
    """
    return [
        "-c", "mcp_servers={}",
        "-c", f"mcp_servers.{EXAMPLE_RETRIEVAL_REPO_SERVER_NAME}.url=" + json.dumps(spec["example_retrieval_repo_url"]),
    ]


def write_receipt(agent_dir: Path, backend: str, spec: dict[str, str], argv_tail: list[str]) -> Path:
    """Write ``agent_dir/mcp-isolation.json`` recording the backend, private url, applied argv and forbidden ports."""
    path = Path(agent_dir) / RECEIPT_NAME
    receipt = {
        "backend": backend,
        "example_retrieval_repo_url": spec["example_retrieval_repo_url"],
        "applied": list(argv_tail),
        "forbidden_ports": forbidden_ports(),
    }
    path.write_text(json.dumps(receipt, indent=2), encoding="utf-8")
    return path
