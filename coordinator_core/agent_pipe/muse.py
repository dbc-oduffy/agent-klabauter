"""agent_pipe.muse -- Adapter for headless Muse (`muse exec --json`) sessions.

Every entry is `muse exec --json --contributor-mode off --session-id <uuid> <prompt>`; the session id
is ours (`--session-id`), so a resume is the same argv on the same id. `--json` emits one durable event per
line; the reply is `payload.text` of the `run.terminal.completed` line, the session id is `stream.id`.
"""
from __future__ import annotations

import json
import uuid
from typing import Optional

from coordinator_core.agent_pipe.model_tiers import MUSE_EFFORTS
from coordinator_core.agent_pipe.start_context import reduction

MUSE_HEADLESS_FLAGS = ("--json", "--contributor-mode", "off")


def muse_exec_argv(
    prompt: str, session: Optional[str] = None, *, effort: Optional[str] = None, profile: Optional[str] = None,
) -> list[str]:
    """`muse exec --json --contributor-mode off [<start_context flags for profile>] [--session-id S] [--reasoning-effort E] <prompt>`.

    `profile` None adds no reduction (a resume). Effort outside MUSE_EFFORTS raises ValueError.
    """
    if effort is not None and effort not in MUSE_EFFORTS:
        raise ValueError(f"muse effort must be one of {sorted(MUSE_EFFORTS)}, got {effort!r}")
    argv = ["muse", "exec", *MUSE_HEADLESS_FLAGS]
    if profile:
        argv += reduction("muse", profile)
    if session:
        argv += ["--session-id", session]
    if effort:
        argv += ["--reasoning-effort", effort]
    return [*argv, prompt]


class MuseAdapter:
    """Adapter for `muse exec`. `parse_line` is stateless: the session id rides on every event."""

    def spawn_argv(self, prompt: str, conversation: Optional[str] = None, *, profile: str = "code") -> list[str]:
        """`muse exec --json --contributor-mode off <start_context flags> --session-id <new uuid> <prompt>`; a given `conversation` is a resume, unreduced. Muse's own approval and sandbox stay on."""
        if conversation:
            return self.resume_argv(conversation, prompt)
        return muse_exec_argv(prompt, str(uuid.uuid4()), profile=profile)

    def resume_argv(self, conversation: str, text: str) -> list[str]:
        """The unreduced argv on the same `--session-id`."""
        return muse_exec_argv(text, conversation)

    def parse_line(self, line: str) -> Optional[tuple[str, str]]:
        """(session id, text) for a completed run's terminal event; None for every other line, malformed ones included."""
        line = line.strip()
        if not line:
            return None
        try:
            ev = json.loads(line)
        except ValueError:
            return None
        if not isinstance(ev, dict) or ev.get("payload_type") != "run.terminal.completed":
            return None
        payload = ev.get("payload")
        stream = ev.get("stream")
        if not isinstance(payload, dict) or payload.get("terminal") != "completed" or not isinstance(stream, dict):
            return None
        session, text = stream.get("id"), payload.get("text")
        if not isinstance(session, str) or not session or not isinstance(text, str) or not text.strip():
            return None
        return (session, text)
