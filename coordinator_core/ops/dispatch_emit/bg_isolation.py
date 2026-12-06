"""Vocabulary for the harness background-session isolation refusal: detection, in-band reply parsing, halt text.

Stdlib-only leaf; every other row imports from here. A subagent's reply is never a file write, so the
in-band route is always open when the harness refuses the report path.
"""
from __future__ import annotations

import re
from typing import Optional

HALT_BG_ISOLATION_REFUSED = "bg_isolation_refused"
INBAND_TOKEN = "REPORT-INBAND"
REFUSED_TOKEN = "BG-ISOLATION-REFUSED"

# trap: JS-compatible source (embedded in the row loop script, tested against JSON.stringify output);
# `\\u2019` is the literal text a JSON encoder emits for a curly apostrophe, `\\'` an escaped straight one.
_APOSTROPHE = r"(?:['‘’]|\\+u2019|\\+u2018|\\+u0027|\\+')"
REFUSAL_JS_RE = (
    r"(?:(?:parent\s+bg|background)\s+session\s+hasn" + _APOSTROPHE + r"t\s+isolated"
    + r'|(?:^"?|\n|\\n)' + REFUSED_TOKEN + r":[ \t]*(?!\\n)[^\s])"
)
REFUSAL_JS_FLAGS = "i"

_REFUSAL_RE = re.compile(REFUSAL_JS_RE, re.IGNORECASE)
_STATUS_LINE_RE = re.compile(r"^(DONE|PARTIAL|BLOCKED|CHECKPOINT)\b", re.IGNORECASE | re.MULTILINE)
_DONE_LINE_RE = re.compile(r"\A\s*DONE\b", re.IGNORECASE)
_INBAND_LINE_RE = re.compile(r"^" + INBAND_TOKEN + r":[ \t]*(.*)$", re.MULTILINE)

INBAND_CLAUSE = (
    "Background-isolation refusal: when Write/Edit is refused with the background-session isolation message, "
    "do not retry the path by Bash, heredoc, another directory, a worktree or a settings change. "
    "Report or sidecar path refused: the row's status is decided by its work; reply `<STATUS>: <row id>`, "
    f"then `{INBAND_TOKEN}:`, then the full report. "
    f"A path in the row's own writes refused: reply BLOCKED with `{REFUSED_TOKEN}: <path>`, then the in-band report. "
    f"Any `gate-blocker:` line goes before `{INBAND_TOKEN}:`."
)

NEXT_ACTION = (
    "The engine resumes this run itself from a foreground session: the harness background-session isolation guard "
    "refused a write to the shared checkout, and a resume from this session reproduces it. "
    "Whether to change the harness isolation setting is the user's decision."
)


def is_refusal(text: object) -> bool:
    """True when `text` carries the harness isolation-refusal phrase or a line-anchored REFUSED_TOKEN with a value."""
    return isinstance(text, str) and _REFUSAL_RE.search(text) is not None


def inband_text(reply: object) -> Optional[str]:
    """The in-band report carried by `reply`, or None when it carries none.

    A status line followed by a line-anchored `REPORT-INBAND:` returns the text after that line. A DONE reply
    that is_refusal but carries no token returns whole: the agent ignored the clause and still reported.
    """
    if not isinstance(reply, str):
        return None
    status = _STATUS_LINE_RE.search(reply)
    if status is not None:
        token = _INBAND_LINE_RE.search(reply, status.end())
        if token is not None:
            body = (token.group(1) + reply[token.end():]).strip()
            return body or None
    if _DONE_LINE_RE.match(reply) and is_refusal(reply):
        return reply
    return None
