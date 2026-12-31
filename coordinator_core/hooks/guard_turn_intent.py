"""Record turn intent at Stop, using the final assistant text for the fallback and a session marker for the go-ask advisory."""

from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping, Optional

from coordinator_core import request_cwd
from coordinator_core._hook_envelope import event_advisory
from coordinator_core.hooks._envelope import deny, no_advisory, payload_of
from coordinator_core.hooks.support import turn_intent as _turn_intent
from coordinator_core.hooks.support.cockpit_session import under_cockpit
from coordinator_core.hooks.support.git_common_dir import resolve_git_common_dir
from coordinator_core.hooks.support.session_hub import ensure_session_dir, session_id_is_real
from coordinator_core.ipc import register_op
from coordinator_core.machine_profile import apply_guard_level
from coordinator_core.session_hub_path import session_dir_for

_HANDOFF_PATTERNS = [
    re.compile(r"\bwait(?:s|ing)?\s+on\s+you\b", re.IGNORECASE),
    re.compile(r"\bblocks?\s+on\s+you\b", re.IGNORECASE),
    re.compile(r"\byour\s+call\b", re.IGNORECASE),
    re.compile(
        r"\bneeds?\s+your\s+(?:look|go|yes|approval|review|eyes|decision|input|sign-off)\b",
        re.IGNORECASE,
    ),
    # A softener ("genuinely", "still", "only") ahead of these never excuses
    # them: it is the tell of a hand-up dressed as a courtesy.
    re.compile(r"\bneeds?\s+you\b", re.IGNORECASE),
    re.compile(r"\b(?:two|three|\d+)\s+things?\s+need\s+you\b", re.IGNORECASE),
    re.compile(r"\bfor\s+you\s+to\s+(?:decide|approve|look)\b", re.IGNORECASE),
    re.compile(r"\byes[- ](?:or|/)[- ]no\s+for\s+you\b", re.IGNORECASE),
    re.compile(r"\bover\s+to\s+you\b", re.IGNORECASE),
    re.compile(r"\bnow\s+wait\s+on\s+you\b", re.IGNORECASE),
]
_POSSESSIVE_PATTERNS = [
    re.compile(r"\bgenuinely\s+yours\b", re.IGNORECASE),
    re.compile(r"\bgenuinely\s+unresolved\b", re.IGNORECASE),
    re.compile(r"\bstill\s+yours\b", re.IGNORECASE),
    re.compile(r"\bone\s+item\s+that'?s\s+actually\s+yours\b", re.IGNORECASE),
    re.compile(r"that'?s\s+a\s+PM\s+call,?\s*not\s+mine\b", re.IGNORECASE),
    re.compile(r"\bis\s+yours\s+to\s+(?:decide|disposition|call)\b", re.IGNORECASE),
]
_OWNERSHIP_CUE_PATTERNS = [
    re.compile(r"\b(?:is|'s)\s+yours\b", re.IGNORECASE),
    re.compile(r"\byours\s+to\s+\w+", re.IGNORECASE),
]
_QUOTE_CHARS = "\"“”`"
_ATTRIBUTION_RE = re.compile(
    r"\b(?:ruled|rules|ruling|rulings|decided|determined|signed\s+off|"
    r"approved|answered)\b"
    r"|\bper\s+(?:the\s+)?[\w'-]+(?:\s+[\w'-]+)?\s+(?:call|decision|answer)\b"
    r"|['’]s\s+(?:call|decision)\b",
    re.IGNORECASE,
)
_PAST_COPULA_TAIL_RE = re.compile(r"\b(?:was|were|had\s+been)\s+$", re.IGNORECASE)
_ATTRIBUTION_SCOPE_BOUNDARY_RE = re.compile(
    r"[.!?;\n]|\b(?:but|however|though|although)\b", re.IGNORECASE
)


def _reported_speech(prefix: str) -> bool:
    if _PAST_COPULA_TAIL_RE.search(prefix):
        return True
    boundaries = list(_ATTRIBUTION_SCOPE_BOUNDARY_RE.finditer(prefix))
    scope = prefix[boundaries[-1].end():] if boundaries else prefix
    return bool(_ATTRIBUTION_RE.search(scope))


_THIRD_PARTY_OPENER_RE = re.compile(
    r"^\W*(?:(?:the|that|a|another|your|their)\s+)?"
    r"(?:(?=[\w-]*\d)[a-z][a-z0-9]*(?:-[a-z0-9]+){2,}|peers?|sessions?|group\s+ems?)\b",
    re.IGNORECASE,
)
_FIRST_PERSON_RE = re.compile(r"\b(?:I|we|this\s+session)\b|\b(?:I|we)['’]", re.IGNORECASE)


def _third_party_clause(prefix: str) -> bool:
    """Mirrors DoE b352ba90d's predicate byte-for-byte; keep the two in step.
    A session name needs two hyphens and a digit, so "DR-242" is not one."""
    boundaries = list(_ATTRIBUTION_SCOPE_BOUNDARY_RE.finditer(prefix))
    clause = prefix[boundaries[-1].end():] if boundaries else prefix
    return bool(_THIRD_PARTY_OPENER_RE.match(clause)) and not _FIRST_PERSON_RE.search(clause)


_TAIL_WINDOW_BYTES = 200_000


def _tail_text(path: str, max_bytes: int = _TAIL_WINDOW_BYTES) -> str:
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
                fh.readline()
            raw = fh.read()
        return raw.decode("utf-8", errors="replace")
    except OSError:
        return ""


def _final_assistant_text(transcript_path: str) -> str:
    text = _tail_text(transcript_path)
    if not text:
        return ""
    last_text = ""
    for line in text.splitlines():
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
        parts = [
            block.get("text", "")
            for block in content
            if isinstance(block, dict) and block.get("type") == "text"
        ]
        last_text = "\n".join(parts) if parts else ""
    return last_text


def _repo_root(payload: Mapping) -> "Optional[str]":
    cwd = payload.get("cwd") or request_cwd.current()
    if not isinstance(cwd, str):
        return None
    probe = os.path.abspath(cwd)
    while True:
        if os.path.exists(os.path.join(probe, ".git")):
            return probe
        parent = os.path.dirname(probe)
        if parent == probe:
            return None
        probe = parent


def _resolve_git_dir(dot_git: str) -> "Optional[str]":
    if os.path.isdir(dot_git):
        return dot_git
    try:
        with open(dot_git, "r", encoding="utf-8", errors="replace") as fh:
            pointer = fh.read().strip()
    except OSError:
        return None
    if not pointer.startswith("gitdir:"):
        return None
    target = pointer[len("gitdir:"):].strip()
    if not target:
        return None
    if not os.path.isabs(target):
        target = os.path.join(os.path.dirname(dot_git), target)
    return os.path.normpath(target)


def _split_sentences(text: str) -> "list[str]":
    pieces = re.split(r"(?<=[.!?])\s+|\n+", text)
    return [p.strip() for p in pieces if p.strip()]


def _fired_marker_path(payload: Mapping, filename: str) -> "Optional[str]":
    """Per-session has-fired sentinel path, mirroring
    `em_report_altitude._tally_path`'s shape (git-common-dir
    `.coordinator-local/coordinator-sessions/<session>/`, not `state/`, so this stays session
    bookkeeping rather than tracked repo content). None when no home is
    resolvable or `session_id` is unsafe as a path segment."""
    session_id = payload.get("session_id")
    if not isinstance(session_id, str) or not session_id.strip():
        return None
    safe_session = session_id.strip()
    if "/" in safe_session or "\\" in safe_session or safe_session.startswith("."):
        return None
    repo_root = _repo_root(payload)
    if repo_root is None:
        return None
    git_dir = _resolve_git_dir(os.path.join(repo_root, ".git"))
    if not git_dir:
        return None
    return os.path.join(str(session_dir_for(Path(git_dir), safe_session)), filename)


def _has_fired_this_session(payload: Mapping, filename: str) -> bool:
    path = _fired_marker_path(payload, filename)
    if not path:
        return False
    try:
        return os.path.isfile(path)
    except OSError:
        return False


def _mark_fired_this_session(payload: Mapping, filename: str) -> None:
    path = _fired_marker_path(payload, filename)
    if not path:
        return
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write("1")
    except OSError:
        pass


_PATTERN_GROUPS = (_HANDOFF_PATTERNS, _POSSESSIVE_PATTERNS)

_NEGATION_BEFORE = re.compile(
    r"\b(?:nothing|no|not|never|none|\w+n't)\b(?:\s+[\w']+){0,3}\s*$", re.IGNORECASE
)
_PROGRESSIVE_WAIT_RE = re.compile(r"\bwaiting\s+on\s+you\b", re.IGNORECASE)
_HANDOFF_REQUEST_RE = re.compile(
    r"\?|\b(?:decide|decision|approve|approval|authori[sz]\w*|confirm|go-ahead|sign-off|your\s+(?:call|input|go)"
    r"|please|need\s+you|can\s+you|could\s+you|let\s+me\s+know|tell\s+me|should\s+I|want\s+me)\b",
    re.IGNORECASE,
)
_SENTENCE_BREAK_RE = re.compile(r"[.!?\n]")

_GO_ASK_PATTERNS = [
    re.compile(
        r"\b(?:waiting|awaiting|wait)\s+(?:on|for)\s+your\s+"
        r"(?:go|go-ahead|say-so|word|nod|ok|okay|green\s*light)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\bon\s+your\s+(?:go|go-ahead)\b", re.IGNORECASE),
    re.compile(r"\bsay\s+(?:go|the\s+word)\b", re.IGNORECASE),
    re.compile(r"\bgive\s+(?:me\s+)?the\s+(?:go|go-ahead|green\s*light)\b", re.IGNORECASE),
    re.compile(r"\bready\s+when\s+you\s+are\b", re.IGNORECASE),
    re.compile(
        r"\bshould\s+I\s+(?:go\s+ahead|proceed|fix|ship|file|push|start|continue|do)\b[^.?!\n]*\?",
        re.IGNORECASE,
    ),
    re.compile(r"\b(?:want|would\s+you\s+like)\s+me\s+to\b[^.?!\n]*\?", re.IGNORECASE),
]
_GO_ASK_TAIL_SENTENCES = 2

# The go-ask advisory (DoE `_emit_go_ask_advisory`): advisory only, never a block. Gated on the
# Group EM heartbeat so a session with no live holder may still end on a question.
_GROUP_EM_WATCH_REL = ("state", "group-em-watch.json")
_GROUP_EM_LIVE_SECONDS = 15 * 60
_GO_ASK_FIRED_MARKER = "guard-go-ask-fired.json"
_GO_ASK_ADVISORY_TEXT = (
    "Turn ends asking for a go while a Group EM is live. "
    "Edit the tail to state what you did or will do, or route the question to the Group EM."
)


def _inside_quote(prefix: str) -> bool:
    line = prefix[prefix.rfind("\n") + 1:]
    return sum(1 for ch in line if ch in _QUOTE_CHARS) % 2 == 1


def _status_line_wait(text: str, start: int, end: int) -> bool:
    """True when the progressive 'waiting on you' sits in a sentence that neither asks a
    question nor requests a decision: a status line describing a gate, not a handoff."""
    left = max((text.rfind(ch, 0, start) for ch in ".!?\n"), default=-1) + 1
    tail = _SENTENCE_BREAK_RE.search(text, end)
    right = tail.end() if tail else len(text)
    if text[end:end + 1] == ":":
        return False
    return not _HANDOFF_REQUEST_RE.search(text[left:right])


def _fires(pattern: "re.Pattern[str]", text: str) -> bool:
    for m in pattern.finditer(text):
        prefix = text[:m.start()]
        if _NEGATION_BEFORE.search(prefix[-60:]):
            continue
        if _PROGRESSIVE_WAIT_RE.fullmatch(m.group(0)) and _status_line_wait(text, m.start(), m.end()):
            continue
        if _inside_quote(prefix) or _reported_speech(prefix) or _third_party_clause(prefix):
            continue
        return True
    return False


def _matches_manufactured_blocker(text: str) -> bool:
    return any(_fires(p, text) for patterns in _PATTERN_GROUPS for p in patterns)


def _candidate_ownership_sentence(text: str) -> "Optional[str]":
    groups = (_HANDOFF_PATTERNS, _POSSESSIVE_PATTERNS, _OWNERSHIP_CUE_PATTERNS)
    for sentence in _split_sentences(text):
        for patterns in groups:
            for pattern in patterns:
                if _fires(pattern, sentence):
                    return sentence
    return None


def _heuristic_turn_intent(text: str) -> "tuple[bool, str]":
    """Label-only classifier for a turn that declared no intent: needs_pm iff
    a shipped handoff/go-ask/ownership pattern fires; ask is that sentence."""
    candidate = _candidate_ownership_sentence(text)
    if candidate is not None:
        return True, candidate[:_turn_intent.ASK_MAX]
    for sentence in _split_sentences(text)[-_GO_ASK_TAIL_SENTENCES:]:
        if any(_fires(p, sentence) for p in _GO_ASK_PATTERNS):
            return True, sentence[:_turn_intent.ASK_MAX]
    return (True, "") if _matches_manufactured_blocker(text) else (False, "")


def _go_ask_tail(text: str) -> bool:
    tail = _split_sentences(text)[-_GO_ASK_TAIL_SENTENCES:]
    return any(_fires(p, s) for s in tail for p in _GO_ASK_PATTERNS)


def _group_em_live(payload: dict) -> bool:
    """True iff the watch heartbeat names a holder and ticked within `_GROUP_EM_LIVE_SECONDS`.
    Any read or parse failure is "not live"."""
    try:
        repo_root = _repo_root(payload)
        if repo_root is None:
            return False
        with open(os.path.join(repo_root, *_GROUP_EM_WATCH_REL), encoding="utf-8") as fh:
            watch = json.load(fh)
        if not isinstance(watch, dict) or not str(watch.get("holder_session_id") or "").strip():
            return False
        ticked = datetime.fromisoformat(str(watch["last_tick_at"]).replace("Z", "+00:00"))
        if ticked.tzinfo is None:
            ticked = ticked.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - ticked).total_seconds() <= _GROUP_EM_LIVE_SECONDS
    except Exception:
        return False


def _go_ask_advisory(payload: dict, text: str) -> dict:
    """Once per session; the marker is written only when the advisory is returned."""
    if not _go_ask_tail(text) or not _group_em_live(payload):
        return no_advisory()
    if _has_fired_this_session(payload, _GO_ASK_FIRED_MARKER):
        return no_advisory()
    _mark_fired_this_session(payload, _GO_ASK_FIRED_MARKER)
    return event_advisory("Stop", _GO_ASK_ADVISORY_TEXT)


def _git_root_walk(start: str) -> "Optional[str]":
    try:
        origin = Path(start).resolve()
        for candidate in (origin, *origin.parents):
            if (candidate / ".git").exists():
                return str(candidate)
    except Exception:
        pass
    return None


def _turn_intent_step(payload: dict, text: str) -> bool:
    """Record this stop's turn intent; True iff the stop must be blocked for a
    missing tail. Blocks only with a durable counter, and only with a role marker
    or a final turn that announces unrun work."""
    session_id = payload.get("session_id")
    cwd = payload.get("cwd")
    if not text.strip() or not isinstance(cwd, str) or not cwd:
        return False
    if not session_id_is_real(session_id):
        return False
    git_root = _git_root_walk(cwd)
    git_dir = resolve_git_common_dir(git_root) if git_root else ""
    if not git_dir:
        return False
    directory = _turn_intent.session_dir(git_dir, session_id)
    if not ensure_session_dir(directory, session_id):
        return False
    decision = _turn_intent.decide(
        text,
        _turn_intent.read_blocks(directory),
        # A session started under Cockpit and resumed in a terminal keeps its marker, so the marker alone is not the gate.
        _turn_intent.role_marker_present(directory) and under_cockpit(),
        _heuristic_turn_intent,
        _turn_intent.announces_unexecuted_work(text) and under_cockpit(),
    )
    if decision.block:
        count = _turn_intent.bump_blocks(directory)
        return _turn_intent.read_blocks(directory) == count
    if decision.record is not None:
        needs_pm, ask, source = decision.record
        _turn_intent.write_record(directory, session_id, needs_pm, ask, source, time.time())
    return False


@register_op("hooks.guard_turn_intent")
def _handler(params: dict, repo_root=None) -> dict:
    payload = payload_of(params)
    try:
        if payload.get("agent_id"):
            return no_advisory()
        last_message = payload.get("last_assistant_message")
        if isinstance(last_message, str) and last_message.strip():
            text = last_message
        else:
            transcript_path = payload.get("transcript_path")
            has_transcript = isinstance(transcript_path, str) and bool(transcript_path)
            text = _final_assistant_text(transcript_path) if has_transcript else ""
        if _turn_intent_step(payload, text):
            reason = (
                _turn_intent.ANNOUNCE_BLOCK_REASON
                if _turn_intent.announces_unexecuted_work(text)
                else _turn_intent.BLOCK_REASON
            )
            return apply_guard_level("guard-turn-intent", deny("Stop", reason)) or no_advisory()
        advice = _go_ask_advisory(payload, text)
        if payload.get("hook_event_name") == "Stop":
            from coordinator_core.agent_pipe.mailbox_advisory import StopReply

            return StopReply(advice, payload)
        return advice
    except Exception:
        pass
    return no_advisory()
