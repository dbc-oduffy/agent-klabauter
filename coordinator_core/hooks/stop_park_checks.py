"""The two Stop park checks, ported from DoE's ``stop-refuse-false-pm-park.py`` and
``stop-park-names-blocker.py``. Patterns and message texts match those scripts.

Both are advisory: no irreversible class covers a park, so neither may call ``deny()``.
"""

from __future__ import annotations

import json
import os
import re
from typing import Mapping, Optional

_FALSE_PARK_KILL_SWITCH = "COORDINATOR_HOOK_STOP_REFUSE_FALSE_PM_PARK_DISABLED"
_NAMES_BLOCKER_KILL_SWITCH = "COORDINATOR_HOOK_STOP_PARK_NAMES_BLOCKER_DISABLED"
_TAIL_BYTES = 262144

TOKEN = "A-SESSION-PARKS-ON-THE-PM-ONLY-FOR-THE-PMS-OWN-HANDS"

_PM = r"(?:you\b|your\b|the\s+PM\b|PM\b|O['’]Duffy\b)"
_PM_PARK_PATTERNS = [
    re.compile(
        r"\b(?:wait(?:s|ing)|blocked|parked|paused|holding|held|stalled|gated)\b"
        r"(?:\s+[\w'’-]+){0,3}?\s+(?:on|for|by|until|pending)\s+" + _PM,
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:needs?|requires?)\s+(?:you\b|the\s+PM\b|your\s+(?:\w+\s+){0,2}?"
        r"(?:hands|call|answer|decision|ruling|input|go|approval|sign[- ]?off|log[- ]?in|sign[- ]?in|reply|eyes|look))",
        re.IGNORECASE,
    ),
    re.compile(r"\bblocker\s*(?:is|:)\s*" + _PM, re.IGNORECASE),
    re.compile(r"\bover\s+to\s+you\b|\byour\s+(?:call|move)\s*(?:$|on\b|whether\b|which\b|if\b)", re.IGNORECASE),
    re.compile(
        r"\b(?:once|when|after|until)\s+you\s+(?:sign|log|answer|decide|confirm|approve|reply|rule|"
        r"choose|pick|weigh)\b",
        re.IGNORECASE,
    ),
]

_QUESTION_ASK_RE = re.compile(
    r"\b(?:should|shall|do|would|can|could|may)\s+(?:I|we)\b|\b(?:do|would|will|can|could)\s+you\b|"
    r"\byou\s+(?:want|prefer|rather)\b|\b(?:which|whether)\b[^?]*\byou\b",
    re.IGNORECASE,
)
_SENTENCE_RE = re.compile(r"[^.!?\n]*[.!?]?")

# invariant: a park clause states this session's own wait; a mention of one (a check that refuses
# "a park on you", a peer that was waiting on the PM) is a report, not a wait.
_DESCRIPTIVE_PREFIX_RE = re.compile(
    r"\b(?:a|an|any|every|each|if|whether|sessions?|stops?|turns?|messages?)\s*$|"
    r"\b(?:refus\w*|detect\w*|flag\w*|catch\w*|was|were|had\s+been)\b",
    re.IGNORECASE,
)

_NEGATION_RE = re.compile(r"\b(?:nothing|no|not|never|none|nobody)\b|\b\w+n['’]t\b", re.IGNORECASE)
_CLAUSE_SPLIT_RE = re.compile(r"[,;:.!?\n]")
_QUOTE_CHARS = "\"“”`"

_PM_HANDS_LINE_RE = re.compile(
    r"^[ \t]*(?:(?:[-*+>]|\d+[.)])[ \t]+)?(?:\*\*|__)?pm[- ]hands[ \t]*(?:\*\*|__)?[ \t]*:(?P<act>.*)$",
    re.IGNORECASE | re.MULTILINE,
)
_HANDS_ACT_RE = re.compile(
    r"\b(?:log[- ]?in|sign[- ]?in|signs?\s+in|logs?\s+in|authenticat\w*|re-?auth\w*|2fa|mfa|oauth|"
    r"licen[cs]\w*|spend\w*|purchas\w*|pay(?:ment|s|ing)?|billing|budget|subscription|credit)\b",
    re.IGNORECASE,
)
_RULING_ACT_RE = re.compile(r"\b(?:direction|ruling|rule|scope|priority)\b", re.IGNORECASE)
_APM_RE = re.compile(r"\bAPM\b|coordinator:apm")

REFUSAL = (
    f"[park] {TOKEN}: this stop parks on the PM for an act that does not need the PM's own hands. "
    "Route a scope, direction or priority question to the APM (coordinator:apm), a blocker another "
    "session can clear to that peer or the G-EM, and keep working on everything not behind the wait. "
    "Name the PM as your blocker only on a `PM-hands:` line naming an interactive login, a licence "
    "or spend call, or a direction ruling the APM could not make (name the APM's answer on that line)."
)

_PARK_RE = re.compile(
    r"\b(?:park(?:ing)?|hold)\b[^.!?\n]*\b(?:until|once|pending)\b"
    r"|\brefire once\b",
    re.IGNORECASE,
)
_RECORD_PATH_RE = re.compile(r"\b(?:state|docs)/\S+\.(?:md|ya?ml)\b")

ADVISORY = (
    "[park] A-PARK-NAMES-ITS-BLOCKER-IN-A-DURABLE-RECORD: this message parks or holds work "
    "but cites no record path. Name the blocker, write it to a durable record (handoff, "
    "queue row or plan row, by repo-relative path) and surface the park to the PM."
)


def _final_assistant_text(transcript_path: str) -> str:
    # trap: open(<int>) takes over and closes that descriptor of the shared server process.
    if not isinstance(transcript_path, str) or not transcript_path or not os.path.isfile(transcript_path):
        return ""
    size = os.path.getsize(transcript_path)
    with open(transcript_path, "rb") as fh:
        if size > _TAIL_BYTES:
            fh.seek(size - _TAIL_BYTES)
        tail = fh.read().decode("utf-8", "replace")
    last = ""
    for line in tail.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict) or entry.get("type") != "assistant":
            continue
        msg = entry.get("message")
        content = msg.get("content") if isinstance(msg, dict) else None
        if not isinstance(content, list):
            continue
        parts = [b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"]
        last = "\n".join(parts) if parts else ""
    return last


def _parks_on_pm(text: str) -> bool:
    for line in text.splitlines():
        offset = 0
        for clause in _CLAUSE_SPLIT_RE.split(line):
            for pattern in _PM_PARK_PATTERNS:
                for m in pattern.finditer(clause):
                    prefix = clause[: m.start()]
                    if _NEGATION_RE.search(prefix) or _DESCRIPTIVE_PREFIX_RE.search(prefix):
                        continue
                    if sum(ch in _QUOTE_CHARS for ch in line[: offset + m.start()]) % 2:
                        continue
                    return True
            offset += len(clause) + 1
    return _asks_pm(text)


def _asks_pm(text: str) -> bool:
    for line in text.splitlines():
        for m in _SENTENCE_RE.finditer(line):
            sentence = m.group()
            if not sentence.endswith("?") or sum(ch in _QUOTE_CHARS for ch in line[: m.end() - 1]) % 2:
                continue
            if _QUESTION_ASK_RE.search(sentence):
                return True
    return False


def _declares_pm_hands(text: str) -> bool:
    for m in _PM_HANDS_LINE_RE.finditer(text):
        act = m.group("act")
        if _HANDS_ACT_RE.search(act):
            return True
        if _RULING_ACT_RE.search(act) and _APM_RE.search(act):
            return True
    return False


def is_false_pm_park(text: str) -> bool:
    """True when ``text`` parks on the PM and declares no ``PM-hands:`` act."""
    # invariant: only a declared PM-hands line exempts a PM park; prose naming a login does not.
    stripped = _PM_HANDS_LINE_RE.sub("", text)
    return _parks_on_pm(stripped) and not _declares_pm_hands(text)


def is_unanchored_park(text: str) -> bool:
    """True when ``text`` parks or holds work and cites no record path."""
    # invariant: the record path is the durable-record test; a blocker name is only the advisory's ask.
    return bool(_PARK_RE.search(text)) and not _RECORD_PATH_RE.search(text)


def _disabled(payload: Mapping, name: str) -> bool:
    env = payload.get("env")
    if isinstance(env, Mapping) and name in env:
        return env[name] == "1"
    return os.environ.get(name) == "1"


def refuse_false_pm_park(payload: Mapping) -> Optional[str]:
    """The refusal text for a false PM park, else None. Silent for a subagent
    Stop and a re-entrant one. Never raises."""
    try:
        if _disabled(payload, _FALSE_PARK_KILL_SWITCH):
            return None
        if payload.get("agent_id") or payload.get("stop_hook_active"):
            return None
        text = _final_assistant_text(payload.get("transcript_path") or "")
        return REFUSAL if text and is_false_pm_park(text) else None
    except Exception:
        return None


def park_names_blocker(payload: Mapping) -> Optional[str]:
    """The advisory text for a park citing no record path, else None. Silent for
    a subagent Stop only; a re-entrant Stop is still checked. Never raises."""
    try:
        if _disabled(payload, _NAMES_BLOCKER_KILL_SWITCH):
            return None
        if payload.get("agent_id"):
            return None
        text = _final_assistant_text(payload.get("transcript_path") or "")
        return ADVISORY if text and is_unanchored_park(text) else None
    except Exception:
        return None
