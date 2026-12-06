"""Claude Code host adapter for Unimatrix."""
from __future__ import annotations

import os
from pathlib import Path

from _unimatrix.paths import sessions_dir
from _unimatrix.session_role import may_enroll


def own_session(env=None) -> str | None:
    """Native Claude session id from CLAUDE_SESSION_ID / CLAUDE_CODE_SESSION_ID, else None."""
    environ = os.environ if env is None else env
    return environ.get("CLAUDE_SESSION_ID") or environ.get("CLAUDE_CODE_SESSION_ID") or None


class ClaudeAdapter:
    vendor = "claude"

    def own_session(self, env=None) -> str | None:
        return own_session(env)

    def discover_peers(self, **kwargs) -> list[dict]:
        return []  # Claude sessions register directly in ~/.claude/sessions

    def may_enroll(self, payload, env=None) -> bool:
        """True only when session_role proves the Claude hook payload an EM; a payload with an agent id or parent session is a subagent."""
        return may_enroll("claude", payload, env)

    async def deliver(self, peer: dict, text: str, **kwargs) -> str:
        raise NotImplementedError("Claude delivery uses native session sockets via roster/relay")

    def owned_endpoints(self, state_root=None) -> set[str]:
        return set()


__all__ = ["ClaudeAdapter", "own_session", "sessions_dir"]
