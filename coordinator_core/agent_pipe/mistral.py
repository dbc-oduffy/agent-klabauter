"""agent_pipe.mistral -- Adapter for headless Mistral Vibe (`vibe -p ... --output streaming`) sessions.

Spawn pins model and thinking for the role. Spawn and resume use `--output streaming --auto-approve`.
Resume includes `--resume <sessionId>`. Verified against vibe 3.1.5: `--output streaming`
emits newline-delimited JSON, one session-entry object per line; assistant replies are
`{"type": "message", "role": "assistant", "sessionId": "<uuid>", "content": [{"type": "text", "text": ...}]}`.
(`--output json` pretty-prints the whole run as one array spanning many lines, which the
line-oriented relay worker cannot consume — hence streaming.)
"""
from __future__ import annotations

import json
from typing import Optional

from coordinator_core.agent_pipe.model_tiers import effort_for_role, model_for_agent, served_mistral_model
from coordinator_core.agent_pipe.start_context import reduction

_HEADLESS_FLAGS = ("--output", "streaming", "--auto-approve")


class MistralAdapter:
    """Adapter for `vibe`. `parse_line` is stateless: the sessionId rides on every entry."""

    def __init__(self, *, role: str = "executor", model: str | None = None) -> None:
        """Select the launch role and optionally override its model."""
        self._role = role
        self._model = model

    def spawn_argv(self, prompt: str, conversation: Optional[str] = None, *, profile: str = "code") -> list[str]:
        """Start a headless Vibe conversation with the profile's start_context flags, or resume the given conversation unreduced.

        trap: the profile's VIBE_* environment words (start_context.reduction_env) are not in argv; the spawner sets them.
        """
        if conversation:
            return self.resume_argv(conversation, prompt)
        model = self._model if self._model is not None else model_for_agent("mistral", self._role)
        model = served_mistral_model(model)
        effort = effort_for_role("mistral", self._role)
        return ["vibe", "-p", prompt, *_HEADLESS_FLAGS, *reduction("mistral", profile), "--model", model, "--thinking", effort]

    def resume_argv(self, conversation: str, text: str) -> list[str]:
        """Send text to an existing headless Vibe conversation."""
        # Vibe restores the session settings and rejects --model and --thinking on resume.
        return ["vibe", "--resume", conversation, "-p", text, *_HEADLESS_FLAGS]

    def parse_line(self, line: str) -> Optional[tuple[str, str]]:
        """(sessionId, text) for an assistant message entry; None for every other line, malformed ones included.

        Stderr notices (keychain/config warnings) never reach stdout, but any non-JSON line fails safe.
        """
        line = line.strip()
        if not line:
            return None
        try:
            ev = json.loads(line)
        except ValueError:
            return None
        if not isinstance(ev, dict):
            return None
        if ev.get("type") != "message" or ev.get("role") != "assistant":
            return None
        session = ev.get("sessionId")
        content = ev.get("content")
        if not isinstance(session, str) or not session or not isinstance(content, list):
            return None
        parts = [
            block.get("text", "")
            for block in content
            if isinstance(block, dict) and block.get("type") == "text"
        ]
        text = "\n".join(p for p in parts if p)
        if not text.strip():
            return None
        return (session, text)
