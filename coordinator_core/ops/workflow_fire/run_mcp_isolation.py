"""Run-scoped example-retrieval-repo MCP isolation: validate the spec, build per-backend argv, write the stage receipt.

A run's isolation spec names one private loopback example-retrieval-repo listener. Codex also keeps the managed
hook transport. The stage receipt records the applied arguments.
"""
from __future__ import annotations

import json
import os
import socket
import time
import tomllib
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from coordinator_core.install.host_install_codex import expected_url
from coordinator_core.install.host_targets import MCP_SERVER_NAME
from coordinator_core.install.example_retrieval_repo_mcp_timeout import EXAMPLE_RETRIEVAL_REPO_SERVER_NAME
from coordinator_core.ops.workflow_fire.worker_mcp_config import fenced_entry
from coordinator_core.rag_servers import LOOKUP_SERVERS, RAG_SERVER

FIELD = "mcp_isolation"
_KEYS = frozenset({"example_retrieval_repo_url"})
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
RECEIPT_NAME = "mcp-isolation.json"
MCP_STARTUP_TIMEOUT_SEC = 120
_POLL_INTERVAL_S = 1.0
ORDINARY_PROBE_DEADLINE_S = 3.0
_HOOK_SERVER = "mcp_servers.coordinator-hooks"
_HOOK_BLOCK_BEGIN = f"# >>> coordinator-managed {_HOOK_SERVER} >>>"
_HOOK_BLOCK_END = f"# <<< coordinator-managed {_HOOK_SERVER} <<<"


def _port(url: str) -> int | None:
    parts = urlsplit(url)
    port = parts.port
    if port is None:
        port = {"http": 80, "https": 443}.get(parts.scheme)
    return port


def validate(value: Any) -> dict[str, str] | None:
    """``None`` for ``None``; else ``{"example_retrieval_repo_url": url}``.

    Raises ``ValueError`` naming ``mcp_isolation`` when ``value`` is not a dict, carries an unknown
    key, names a non-http(s) or non-loopback url, or names the shared listener's port on any
    loopback spelling (the shared address is ``host_install_codex.expected_url`` under the environment and under the default).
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
        shared_ports = {_port(expected_url(os.environ)), _port(expected_url({}))}
    except ValueError as exc:
        raise ValueError(f"{FIELD}.example_retrieval_repo_url is not a valid url: {exc}") from exc
    if parts.scheme not in ("http", "https"):
        raise ValueError(f"{FIELD}.example_retrieval_repo_url must be an http(s) url")
    if (parts.hostname or "").lower() not in _LOOPBACK_HOSTS:
        raise ValueError(f"{FIELD}.example_retrieval_repo_url must name a loopback host (127.0.0.1, localhost, ::1)")
    if port is not None and port in shared_ports:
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


def required_argv(name: str) -> list[str]:
    """Codex ``-c`` pairs marking one declared server required, with the cold-start deadline.

    trap: without ``required`` Codex 0.178 starts the first turn while the server is still handshaking and
    omits it ("startup still pending"); ``startup_timeout_sec`` alone does not change that. With ``required``
    the session waits for the handshake and exits when the server is down or past the deadline.
    """
    return [
        "-c", f"mcp_servers.{name}.required=true",
        "-c", f"mcp_servers.{name}.startup_timeout_sec={MCP_STARTUP_TIMEOUT_SEC}",
    ]


def server_argv(name: str, url: str) -> list[str]:
    """Codex ``-c`` pairs declaring one required MCP server at ``url``."""
    return ["-c", f"mcp_servers.{name}.url=" + json.dumps(url), *required_argv(name)]


def declared_urls(env: Mapping[str, str]) -> dict[str, str]:
    """``{server: http url}`` for each code-index lookup server the worker's effective Codex config declares.

    Reads ``config.toml`` under the child's ``CODEX_HOME`` (default ``~/.codex``). Leaves out a server that is
    absent, disabled, not url-transport, or whose url is not http(s); empty when the file is unreadable.
    """
    home = env.get("CODEX_HOME")
    base = Path(home) if home else Path(env.get("HOME") or env.get("USERPROFILE") or Path.home()) / ".codex"
    try:
        servers = tomllib.loads((base / "config.toml").read_text(encoding="utf-8"))["mcp_servers"]
    except (OSError, ValueError, KeyError, TypeError):
        return {}
    urls = {}
    for name in (RAG_SERVER, *LOOKUP_SERVERS):
        entry = servers.get(name) if isinstance(servers, dict) else None
        url = entry.get("url") if isinstance(entry, dict) else None
        if not isinstance(url, str) or "command" in entry or entry.get("enabled") is False:
            continue
        if urlsplit(url).scheme in ("http", "https"):
            urls[name] = url
    return urls


def ordinary_argv(env: Mapping[str, str], *, probe_deadline_s: float = ORDINARY_PROBE_DEADLINE_S) -> tuple[list[str], str | None]:
    """``(argv, note)`` for an ordinary worker: required-marking pairs once every declared server answers.

    ``([], None)`` when the config declares no code-index url. ``([], note)`` when one is declared but does not
    answer within ``probe_deadline_s``: the worker launches as before and ``note`` says why it runs without it.
    """
    urls = declared_urls(env)
    if not urls:
        return [], None
    try:
        wait_ready(urls, deadline_s=probe_deadline_s)
    except McpServerUnavailable as exc:
        return [], f"{exc}; the worker launched without waiting for it and may run without example-retrieval-repo"
    return [arg for name in urls for arg in required_argv(name)], None


def _codex_hook_argv(config: Path) -> list[str]:
    try:
        lines = config.read_text(encoding="utf-8").splitlines()
        begin = lines.index(_HOOK_BLOCK_BEGIN)
        end = lines.index(_HOOK_BLOCK_END, begin + 1)
        parsed = tomllib.loads("\n".join(lines[begin + 1 : end]))
        entry = parsed["mcp_servers"]["coordinator-hooks"]
        command, args, env_vars = (entry[key] for key in ("command", "args", "env_vars"))
    except (OSError, ValueError, KeyError, TypeError):
        return []
    if not isinstance(command, str) or not command or not all(
        isinstance(values, list) and all(isinstance(value, str) for value in values)
        for values in (args, env_vars)
    ):
        return []
    argv = []
    for key, value in (("command", command), ("args", args), ("env_vars", env_vars)):
        argv.extend(("-c", f"{_HOOK_SERVER}.{key}=" + json.dumps(value, ensure_ascii=False)))
    return argv


def codex_argv(spec: dict[str, str] | None, *, config: Path | None = None) -> list[str]:
    """Clear MCP servers, restore the managed hooks, and optionally add the private example-retrieval-repo URL.

    Blank first: overriding only ``.url`` would merge into a foreign user entry and leave its other keys live.
    """
    argv = ["-c", "mcp_servers={}"]
    if config is not None:
        argv.extend(_codex_hook_argv(config))
    if spec is not None:
        argv.extend(server_argv(MCP_SERVER_NAME, spec["example_retrieval_repo_url"]))
    return argv


class McpServerUnavailable(RuntimeError):
    """A required MCP server was still unreachable at the startup deadline; the message names it."""


def required_servers(url: str) -> dict[str, str]:
    """Map each required server to its url: the one example-retrieval-repo server."""
    return {MCP_SERVER_NAME: url}


def assert_declared(argv: list[str], servers: Mapping[str, str]) -> None:
    """Raise ``McpServerUnavailable`` naming a required server whose url is not set in the worker argv."""
    for name, url in servers.items():
        if f"mcp_servers.{name}.url=" + json.dumps(url) not in argv:
            raise McpServerUnavailable(f"required MCP server {name} is not declared in the worker config")


def tcp_probe(url: str) -> bool:
    """True when the url's host and port accept a TCP connection."""
    parts = urlsplit(url)
    port = _port(url)
    if not parts.hostname or port is None:
        return False
    try:
        with socket.create_connection((parts.hostname, port), timeout=1.0):
            return True
    except OSError:
        return False


def wait_ready(
    servers: Mapping[str, str],
    *,
    deadline_s: float = MCP_STARTUP_TIMEOUT_SEC,
    probe: Callable[[str], bool] | None = None,
    sleep: Callable[[float], None] | None = None,
    clock: Callable[[], float] | None = None,
) -> None:
    """Block until every ``{name: url}`` server is reachable, polling until ``deadline_s`` elapses.

    Raises ``McpServerUnavailable`` naming each server still unreachable at the deadline.
    """
    check = probe if probe is not None else tcp_probe
    sleep = sleep if sleep is not None else time.sleep
    clock = clock if clock is not None else time.monotonic
    end = clock() + deadline_s
    pending = dict(servers)
    while True:
        pending = {name: url for name, url in pending.items() if not check(url)}
        if not pending:
            return
        if clock() >= end:
            named = ", ".join(f"{name} ({url})" for name, url in pending.items())
            raise McpServerUnavailable(
                f"required MCP server unavailable after {deadline_s:g}s startup deadline: {named}")
        sleep(min(_POLL_INTERVAL_S, max(0.0, end - clock())))


def write_receipt(agent_dir: Path, backend: str, spec: dict[str, str], argv_tail: list[str]) -> Path:
    """Write ``agent_dir/mcp-isolation.json`` recording the backend, private url, applied argv and refused shared url."""
    path = Path(agent_dir) / RECEIPT_NAME
    receipt = {
        "backend": backend,
        "example_retrieval_repo_url": spec["example_retrieval_repo_url"],
        "applied": list(argv_tail),
        "shared_url_refused": expected_url(os.environ),
    }
    path.write_text(json.dumps(receipt, indent=2), encoding="utf-8")
    return path
