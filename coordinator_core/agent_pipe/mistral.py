"""agent_pipe.mistral -- Adapter for headless Mistral Vibe (`vibe -p ... --output streaming`) sessions.

Every entry (spawn and resume) is `vibe -p <text> --output streaming --auto-approve`
(resume adds `--resume <sessionId>` first). Verified against vibe 3.1.5: `--output streaming`
emits newline-delimited JSON, one session-entry object per line; assistant replies are
`{"type": "message", "role": "assistant", "sessionId": "<uuid>", "content": [{"type": "text", "text": ...}]}`.
(`--output json` pretty-prints the whole run as one array spanning many lines, which the
line-oriented relay worker cannot consume — hence streaming.)
"""
from __future__ import annotations

import json
from typing import Optional

from coordinator_core.agent_pipe.contract import KIND_MISTRAL

_HEADLESS_FLAGS = ("--output", "streaming", "--auto-approve")


class MistralAdapter:
    """Adapter for `vibe`. `parse_line` is stateless: the sessionId rides on every entry."""

    def spawn_argv(self, prompt: str, conversation: Optional[str] = None) -> list[str]:
        """`vibe -p <prompt> --output streaming --auto-approve`; a given `conversation` resumes it instead."""
        if conversation:
            return self.resume_argv(conversation, prompt)
        return ["vibe", "-p", prompt, *_HEADLESS_FLAGS]

    def resume_argv(self, conversation: str, text: str) -> list[str]:
        """`vibe --resume <sessionId> -p <text> --output streaming --auto-approve`."""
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
