"""Terse subagent reply contract: shorten the reply, point at the sidecar.

The full report lives in the agent's sidecar; the reply to the EM is one status
line plus the sidecar path, with a flag line when the sidecar verdict is blank.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Union

TERSE_REPLY_MAX_CHARS = 600

SHORTENING_GUARD_TEXT = (
    "Reply shortened to a status line; the full text is in your sidecar at {sidecar_path}. "
    "We want your opinions and feedback, and the sidecar makes them easy to share and act on."
)

SIDECAR_INVITE_TEXT = (
    "Your sidecar is for whatever you want to say: findings, opinions and feedback. "
    "We want them, and the sidecar makes them easy to share and act on. "
    "Reply with a status line and the sidecar path."
)

_VERDICT_FRONTMATTER_RE = re.compile(r"^verdict:[ \t]*(.*)$", re.MULTILINE)
_VERDICT_HEADING_RE = re.compile(r"^#{1,6}[ \t]+verdict[ \t]*$", re.MULTILINE | re.IGNORECASE)
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_EMPTY_VALUES = {"", "null", "~", "none", "''", '""', "[]"}


def is_over_budget(text: str) -> bool:
    """True when ``text`` exceeds ``TERSE_REPLY_MAX_CHARS``."""
    return len(text) > TERSE_REPLY_MAX_CHARS


def compose_terse_reply(status_line: str, sidecar_path: str, verdict_blank: bool) -> str:
    """Status line, ``sidecar: <path>``, and a ``sidecar verdict: blank`` flag line when blank."""
    first = " ".join(status_line.split())
    lines = [first, f"sidecar: {sidecar_path}"]
    if verdict_blank:
        lines.append("sidecar verdict: blank")
    return "\n".join(lines)


def sidecar_verdict_blank(sidecar_path: Union[str, Path]) -> bool:
    """True when the sidecar's verdict is absent or empty.

    The verdict is a frontmatter ``verdict:`` value or the body of a ``## Verdict``
    section; an unreadable or missing file is blank.
    """
    try:
        text = Path(sidecar_path).read_text(encoding="utf-8")
    except OSError:
        return True
    text = _HTML_COMMENT_RE.sub("", text)
    match = _VERDICT_FRONTMATTER_RE.search(text)
    if match and match.group(1).strip().lower() not in _EMPTY_VALUES:
        return False
    heading = _VERDICT_HEADING_RE.search(text)
    if heading:
        rest = text[heading.end():]
        nxt = re.search(r"^#{1,6}[ \t]+\S", rest, re.MULTILINE)
        body = rest[: nxt.start()] if nxt else rest
        if body.strip():
            return False
    return True
