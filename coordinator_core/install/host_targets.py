"""Pure per-host install planner for the Codex and agy foreign hosts.

plan(host, home, env) answers "what would an install change, what must the host provide, and what
can we not reach" for one host. No writes, no subprocess: paths derive from home/env, binary
detection is shutil.which (Codex also via resolve_codex). The per-host writers and the setup step
consume HostPlan.
"""
from __future__ import annotations

import os
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Optional

from coordinator_core.codex_runner.resolve import CodexUnavailable, resolve_codex

from coordinator_core.install import host_registry
from coordinator_core.rag_servers import LOOKUP_SERVERS, RAG_SERVER

HOSTS = host_registry.FOREIGN
HOST_CODEX, HOST_AGY, HOST_GROK, HOST_MISTRAL = "codex", "agy", "grok", "mistral"

#: Managed MCP servers the writers own, each at <base url>/<name>. index-builder is registered by hand only.
MCP_SERVER_NAMES = LOOKUP_SERVERS
MCP_SERVERS_LABEL = " and ".join(MCP_SERVER_NAMES)
#: The single entry the writers used to own, at the base url.
RETIRED_MCP_SERVER_NAME = RAG_SERVER


def server_urls(base: str) -> dict[str, str]:
    """The address of each managed MCP server under the daemon's base MCP url."""
    return {name: f"{base}/{name}" for name in MCP_SERVER_NAMES}


def foreign_differences(path: Path, found: Mapping[str, Optional[str]], urls: Mapping[str, str]) -> list[str]:
    """One note per server in `urls` that the operator's own entries `{name: url or None}` do not reach."""
    notes = []
    for name, want in urls.items():
        if name not in found:
            notes.append(f"{path}: no {name} entry beside the foreign one; not written")
        elif found[name] != want:
            notes.append(f"{path}: foreign {name} entry differs from {want} (found {found[name] or 'a non-url transport'}); not overwritten")
    return notes


def retired_entry_note(path: Path) -> str:
    return f"{path}: foreign {RETIRED_MCP_SERVER_NAME} entry left in place; it lists the same tools again under their old names"


@dataclass(frozen=True)
class HostPlan:
    """What an install onto one host changes, needs and cannot reach.

    config_path is the host's MCP config file, hooks_path the host's own hooks file (never written
    by agent-klabauter). binary is the detected host executable argv head, or None when the host is not
    installed.
    """

    host: str
    binary: Optional[str]
    config_path: Path
    hooks_path: Path
    instructions_path: Path
    skills_dir: Path
    changes: tuple[str, ...]
    host_provides: tuple[str, ...]
    unreachable: tuple[str, ...]


def _is_windows(platform: Optional[str]) -> bool:
    return (platform or sys.platform).startswith("win")


def resolve_home(env: Mapping[str, str], platform: Optional[str] = None) -> Path:
    """USERPROFILE on Windows, HOME elsewhere, else Path.home()."""
    key = "USERPROFILE" if _is_windows(platform) else "HOME"
    raw = env.get(key)
    return Path(raw) if raw else Path.home()


def _detect(
    host: str, env: Mapping[str, str], platform: Optional[str], home: Optional[Path] = None
) -> Optional[str]:
    path = env.get("PATH", "")
    if host == HOST_AGY and not _is_windows(platform):
        # agy installs to <home>/.local/bin, which a spawned setup child's PATH may lack.
        user_home = Path(home) if home is not None else None
        if user_home is None and env.get("HOME"):
            user_home = Path(env["HOME"])
        if user_home is not None:
            path = os.pathsep.join(p for p in (path, str(user_home / ".local" / "bin")) if p)
    if host == HOST_CODEX:
        try:
            return resolve_codex(platform, dict(env))[-1]  # argv is [node, codex_js] under fnm, else [codex]
        except CodexUnavailable:
            return shutil.which("codex", path=path)
    # The Mistral CLI is `vibe`, not `mistral`: detect against the registry's binaries, first match wins.
    for name in host_registry.spec(host).binaries:
        found = shutil.which(name, path=path)
        if found:
            return found
    return None


def plan(
    host: str,
    home: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
    platform: Optional[str] = None,
) -> HostPlan:
    """Return the HostPlan for `host`; raise ValueError for a host outside HOSTS."""
    if host not in HOSTS:
        raise ValueError(f"unknown host {host!r}; expected one of {HOSTS}")
    injected_env = env is not None
    env = os.environ if env is None else env
    detect_home = Path(home) if home is not None else None
    home = detect_home if detect_home is not None else resolve_home(env, platform)
    if detect_home is None and not injected_env:
        detect_home = home
    binary = _detect(host, env, platform, detect_home)
    if host == HOST_CODEX:
        root = Path(env["CODEX_HOME"]) if env.get("CODEX_HOME") else home / ".codex"
        return HostPlan(
            host=host,
            binary=binary,
            config_path=root / "config.toml",
            hooks_path=root / "hooks.json",
            instructions_path=root / "AGENTS.md",
            skills_dir=root / "skills",
            changes=(
                f"managed [mcp_servers.*] block for {MCP_SERVERS_LABEL} in {root / 'config.toml'} "
                "(skipped when either entry already exists)",
            ),
            host_provides=(
                "hooks.json PreToolUse/SessionStart wiring, trusted by hash in config.toml",
                "SKILL.md skills discovery under $CODEX_HOME/skills",
                "MCP stdio and HTTP servers via [mcp_servers.*]",
                "AGENTS.md doctrine loading",
            ),
            unreachable=(
                f"{root / 'hooks.json'}: wiring is DoE's, never written here (hook-hash trust)",
                "AGENTS.md doctrine delivery and per-host skill rendering (DoE-owned)",
                "agent_id in hook payloads: no Codex subagent-identity analogue",
            ),
        )
    if host == HOST_GROK:
        root = Path(env["GROK_HOME"]) if env.get("GROK_HOME") else home / ".grok"
        return HostPlan(
            host=host,
            binary=binary,
            config_path=root / "config.toml",
            hooks_path=root / "hooks" / "coordinator.json",
            instructions_path=root / "AGENTS.md",
            skills_dir=root / "skills",
            changes=(
                f"{root / 'trusted_folders.toml'} [folders.'<checkout>'] entry for the checkout",
            ),
            host_provides=(
                "hooks/*.json Claude-shaped hook discovery",
                "SKILL.md skills discovery under $GROK_HOME/skills",
                "MCP stdio servers via [mcp_servers.*]",
            ),
            unreachable=(
                f"{root / 'hooks' / 'coordinator.json'}: wiring is DoE's, never written here",
                "AGENTS.md doctrine delivery and per-host skill rendering (DoE-owned)",
            ),
        )
    gemini = home / ".gemini"
    if host == HOST_MISTRAL:
        root = Path(env["VIBE_HOME"]) if env.get("VIBE_HOME") else home / ".vibe"
        return HostPlan(
            host=host,
            binary=binary,
            config_path=root / "config.toml",
            hooks_path=root / "hooks.toml",
            instructions_path=root / "AGENTS.md",
            skills_dir=root / "skills",
            changes=(
                f"managed [[mcp_servers]] block for {MCP_SERVERS_LABEL} appended to {root / 'config.toml'} "
                "(streamable-http; skipped when either entry already exists)",
            ),
            host_provides=(
                "hooks.toml pre_tool/session_start wiring with JSON stdin and structured decisions",
                "SKILL.md skills discovery under ~/.vibe/skills and ~/.agents/skills",
                "MCP stdio and streamable-http servers via [[mcp_servers]]",
                "AGENTS.md doctrine loading",
                "trusted folders via ~/.vibe/trusted_folders.toml (decided interactively or at trust prompt)",
            ),
            unreachable=(
                f"{root / 'hooks.toml'}: wiring is DoE's, never written here",
                "AGENTS.md doctrine delivery and per-host skill rendering (DoE-owned)",
                "hooks fail open by default; a guard shim needs strict = true",
                "no durable session-id env var: callers set COORDINATOR_AGENT_VENDOR/SESSION; "
                "hooks receive session_id on stdin, headless runs report it in the JSON output",
            ),
        )
    return HostPlan(
        host=host,
        binary=binary,
        config_path=gemini / "config" / "mcp_config.json",
        hooks_path=gemini / "config" / "hooks.json",
        instructions_path=gemini / "GEMINI.md",
        skills_dir=gemini / "config" / "skills",
        changes=(
            f"managed {MCP_SERVERS_LABEL} entries merged into {gemini / 'config' / 'mcp_config.json'}",
        ),
        host_provides=(
            "mcp_config.json mcpServers loading",
            # Per the live agy self-report (2026-11-04): tool events group under matcher/hooks; SessionStart takes flat handlers.
            "hooks.json events SessionStart/PreToolUse/PostToolUse/PreInvocation/PostInvocation/Stop",
            "skills/<name>/SKILL.md and .agents/rules discovery",
            "plugin import route (agy plugin import claude)",
        ),
        unreachable=(
            f"{gemini / 'config' / 'hooks.json'}: wiring is DoE's, never written here",
            "GEMINI.md/AGENTS.md doctrine delivery and skill rendering (DoE-owned)",
            "Claude-tier model mapping and subagent dispatch semantics",
        ),
    )
