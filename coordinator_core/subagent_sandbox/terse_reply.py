"""Terse subagent reply contract: shorten the reply, point at the sidecar.

The full report lives in the agent's sidecar; the reply to the EM is one status
line plus the sidecar path, with a flag line when the sidecar verdict is blank.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Iterable, Optional, Union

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

SIDECAR_MARKER = "Sidecar: "

SHAPING_ENABLED: bool = False

ADVISORY_TEXT = (
    "Reply is over budget or carries the report body inline; the full text is in your sidecar at {sidecar_path}. "
    "We want your opinions and feedback, and the sidecar makes them easy to share and act on. "
    "Reply with a status line and the sidecar path."
)

_MARKER_RE = re.compile(r"^Sidecar:[ \t]*(\S.*?)[ \t]*$", re.MULTILINE)
_EXIT_STATUS_RE = re.compile(r"^(?:<exit-status>.*?</exit-status>|exit-status:.*)$", re.IGNORECASE)
_STRUCTURED_PREFIXES = ("revise_items:", "gate-blocker:")
_NODE_ID_RE = re.compile(r"^(?:FAILED[ \t]+)?[\w./\\-]+\.py::\S+")
_HEADING_RE = re.compile(r"^#{1,6}[ \t]+\S")
_INLINE_BODY_MAX_PROSE_LINES = 3

_VERDICT_FRONTMATTER_RE = re.compile(r"^verdict:[ \t]*(.*)$", re.MULTILINE)
_VERDICT_HEADING_RE = re.compile(r"^#{1,6}[ \t]+verdict[ \t]*$", re.MULTILINE | re.IGNORECASE)
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_EMPTY_VALUES = {"", "null", "~", "none", "''", '""', "[]"}


def is_over_budget(text: str) -> bool:
    """True when ``text`` exceeds ``TERSE_REPLY_MAX_CHARS``."""
    return len(text) > TERSE_REPLY_MAX_CHARS


def compose_terse_reply(
    status_line: str, sidecar_path: str, verdict_blank: bool, fields: Iterable[str] = ()
) -> str:
    """Status line, ``Sidecar: <path>``, the structured ``fields`` and a ``sidecar verdict: blank`` flag when blank."""
    first = " ".join(status_line.split())
    lines = [first, f"{SIDECAR_MARKER}{sidecar_path}"]
    lines.extend(" ".join(f.split()) for f in fields if f.strip())
    if verdict_blank:
        lines.append("sidecar verdict: blank")
    return "\n".join(lines)


_FENCE_RE = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})(.*)$")


def scan_fences(text: str) -> list[tuple[str, bool]]:
    """Every line of ``text`` with a flag that is True inside a backtick or tilde fence.

    The opening and closing fence lines are flagged fenced; an unclosed fence runs to the end.
    The one scan shared by status selection, field extraction, marker parsing and inline-body detection.
    """
    out: list[tuple[str, bool]] = []
    opener: Optional[str] = None
    for ln in text.splitlines():
        match = _FENCE_RE.match(ln)
        if opener is None:
            if match:
                opener = match.group(1)
            out.append((ln, opener is not None))
            continue
        out.append((ln, True))
        if match and match.group(1)[0] == opener[0] and len(match.group(1)) >= len(opener) and not match.group(2).strip():
            opener = None
    return out


def _unfenced_lines(text: str) -> list[str]:
    return [ln for ln, fenced in scan_fences(text) if not fenced]


def parse_sidecar_marker(text: str) -> Optional[str]:
    """The path of the last ``Sidecar: <path>`` line outside a fence in ``text``, or None when absent."""
    found = _MARKER_RE.findall("\n".join(_unfenced_lines(text)))
    return found[-1] if found else None


def _is_structured(line: str) -> bool:
    stripped = line.strip()
    return bool(
        _EXIT_STATUS_RE.match(stripped)
        or stripped.lower().startswith(_STRUCTURED_PREFIXES)
        or _NODE_ID_RE.match(stripped)
    )


def extract_structured_fields(text: str) -> list[str]:
    """The engine-consumed lines of ``text``: exit-status, revise_items JSON, gate-blocker and failing node ids.

    Prose, the ``Sidecar:`` marker, everything inside a fence and everything else are dropped; order is kept.
    """
    return [ln.strip() for ln in _unfenced_lines(text) if _is_structured(ln)]


def select_status_line(text: str, default: str = "Done.", max_chars: int = 160) -> str:
    """The first prose line of ``text`` outside any fence, not a heading, marker or structured field."""
    for ln in _unfenced_lines(text):
        stripped = ln.strip()
        if not stripped or _HEADING_RE.match(stripped) or _MARKER_RE.match(stripped) or _is_structured(stripped):
            continue
        return stripped[:max_chars]
    return default


def _has_inline_body(text: str) -> bool:
    prose = 0
    for ln, fenced in scan_fences(text):
        if fenced:
            return True
        stripped = ln.strip()
        if not stripped or _is_structured(stripped) or _MARKER_RE.match(stripped):
            continue
        if _HEADING_RE.match(stripped):
            return True
        prose += 1
    return prose > _INLINE_BODY_MAX_PROSE_LINES


def needs_shaping(text: str) -> bool:
    """True when ``text`` is over budget or carries the report body inline."""
    return is_over_budget(text) or _has_inline_body(text)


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
