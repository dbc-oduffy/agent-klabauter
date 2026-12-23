"""
coordinator_core.hooks.guard_manufactured_blocker — Stop-hook engine op,
the manufactured-blocker check (off-altitude items in end-of-turn PM
handoffs).

Purpose: warm command/native-door counterpart of coordinator-content-repo's
`coordinator/hooks/scripts/guard-manufactured-blocker.py` (936 lines).
Verbatim port of that script's detection logic (C5 altitude test, C6
decidability check, C10 declarative-stall check, and the A13 exemptions) —
see the DoE source's own module docstring for the full worked rationale
behind each clause; kept in lockstep with that file's helper names so a
future diff against the source is mechanical.

NOT COMPOSED into `hooks.stop_dispatch`'s own fan-in (that module's own
docstring, leg 3, explicitly excludes this guard: BLOCKING-class per
`DR-warm-hook-miss-policy`, and `warm/hook_http.py::BLOCKING_EVENTS` does not
cover `Stop`, so an http-flipped registration would fail open against a dead
engine). This chunk's row is command/native-door only (per the W4-C1
verdict) — DoE registers `<settings-bin>/hook-run hooks.guard_manufactured_blocker`
as its own, separate `Stop` hooks.json entry (unchanged from today's
subprocess registration, just re-pointed at hook-run instead of `python3`
this script directly) rather than folding into the `stop_dispatch` fan-in;
that registration edit is DoE's, not this chunk's (per the plan's own exit
criterion).

Op contract: `params` reaches this op in either shape a `hooks.*` handler
receives — wrapped as `params["payload"]` by both engine doors, flat by the
cold chain; `_envelope.payload_of` reads both, supplying the Stop payload
dict (`session_id`, `transcript_path`, `cwd`, `stop_hook_active`,
`agent_id`, ...) — never `os.environ` or this process's own `cwd`. Returns
one `hookSpecificOutput`
envelope: `deny("Stop", text)` at a blocking posture (`default`/
`substrate-free`) when the C5 altitude check fires unexempted; `post_advisory(text)`
for every other text-carrying verdict (C5 at `precision`, the unconditional
C6/C10 advisories); `no_advisory()` (empty dict) when nothing fires —
matching `stop_dispatch._extract_advisory`'s own uniform reading of every
composed leg's return shape.

Graceful degradation: any failure to read the transcript, parse posture, or
resolve a repo root falls through toward silence (`no_advisory()`), matching
the source script's own fail-open contract (exit 0 on every failure path).

Firing cadence: an altitude-check trigger fires AT MOST ONCE PER SESSION
(`_has_fired_this_session`, a git-common-dir sentinel under
`.coordinator-local/coordinator-sessions/<session>/`, mirroring `em_report_altitude`'s own
per-session tally shape) and self-discharges (`_auto_discharge_fire` records
both the fire and its discharge in the block-discharge ledger in the same
call) -- no manual `block-discharge record` round trip. A repeat trigger in
the same session is silent (`no_advisory()`).

Declared operator acts: a line starting `Hands-on task:` or `Operator action:`
(optionally bulleted or bolded) names a physical act only the operator can do
and is removed before any check runs (`_strip_declared_operator_actions`).

Trigger predicates (`_HANDOFF_PATTERNS`/`_POSSESSIVE_PATTERNS`/
`_OWNERSHIP_CUE_PATTERNS`) skip a match sitting in a negated clause
("nothing is waiting on you") or inside a quoted span ("your call" quoted
from another session) -- see `_pattern_matches`.

Spec backlink: docs/plans/2026-09-18-doe-holds-no-scripts.md § W4-C14
DoE source: coordinator/hooks/scripts/guard-manufactured-blocker.py
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Mapping, Optional

from coordinator_core import block_discharge as _block_discharge
from coordinator_core._hook_envelope import event_advisory
from coordinator_core.hooks._envelope import deny, no_advisory, payload_of
from coordinator_core.hooks.support.posture import resolve_posture
from coordinator_core.hooks.support.touch_record import _touch_lines
from coordinator_core.ipc import register_op
from coordinator_core.machine_profile import apply_guard_level
from coordinator_core.session.record_homes import is_sizing_path
from coordinator_core.session_hub_path import session_dir_for
from coordinator_core import request_cwd

GUARD_NAME = "guard-manufactured-blocker"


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

_PATTERN_GROUPS = (_HANDOFF_PATTERNS, _POSSESSIVE_PATTERNS)

_OWNERSHIP_CUE_PATTERNS = [
    re.compile(r"\b(?:is|'s)\s+yours\b", re.IGNORECASE),
    re.compile(r"\byours\s+to\s+\w+", re.IGNORECASE),
]

# A trigger match is disqualified when it sits in a negated clause
# ("nothing is waiting on you") or inside a quotation (a hand-up quoted
# from another session's transcript, not made by this turn's speaker).
_NEGATION_RE = re.compile(
    r"\b(?:nothing|no|not|never|none)\b|\b\w+n['’]t\b", re.IGNORECASE
)
_CLAUSE_SPLIT_RE = re.compile(r"[,;]")
_QUOTE_CHARS = "\"“”`"


def _quote_parity_odd(span: str) -> bool:
    return sum(1 for ch in span if ch in _QUOTE_CHARS) % 2 == 1


def _inside_quote(prefix: str) -> bool:
    """Line-scoped: a quoted span holding a comma is split into clauses by
    `_pattern_matches`, so clause-local parity alone misses its tail."""
    return _quote_parity_odd(prefix[prefix.rfind("\n") + 1:])


# "waiting on you" in a sentence that neither asks a question nor requests a
# decision is a status line describing a gate, not a hand-up.
_PROGRESSIVE_WAIT_RE = re.compile(r"\bwaiting\s+on\s+you\b", re.IGNORECASE)
_HANDOFF_REQUEST_RE = re.compile(
    r"\?|\b(?:decide|decision|approve|approval|authori[sz]\w*|confirm|go-ahead|sign-off"
    r"|your\s+(?:call|input|go)|please|need\s+you|can\s+you|could\s+you|let\s+me\s+know"
    r"|tell\s+me|should\s+I|want\s+me)\b",
    re.IGNORECASE,
)
_SENTENCE_BREAK_RE = re.compile(r"[.!?\n]")


def _status_line_wait(text: str, start: int, end: int) -> bool:
    left = max((text.rfind(ch, 0, start) for ch in ".!?\n"), default=-1) + 1
    tail = _SENTENCE_BREAK_RE.search(text, end)
    right = tail.end() if tail else len(text)
    if text[end:end + 1] == ":":
        return False
    return not _HANDOFF_REQUEST_RE.search(text[left:right])


# Reported speech: the call is attributed to a named party or an existing
# ruling ("Angelique ruled ...", "per the APM ruling", "the APM's call was")
# or sits in past tense ("was your call"). Scoped to the text since the last
# sentence/semicolon/contrast boundary so a fresh handoff after "; but" fires.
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


# Third-party subject: a clause whose subject is a named other party ("coordinator-content-repo-55
# is waiting on you") reports that party's state, not this turn's hand-up. A
# first-person or this-session marker anywhere in the clause keeps the trigger live.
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


def _pattern_matches(pattern: "re.Pattern", text: str) -> bool:
    """True iff `pattern` fires in `text` outside any negated clause, quoted
    span, or reported-speech attribution -- the shared trigger predicate for
    the hand-up patterns. Undecidable cases stay silent: the guard fires at
    most once per session, so a missed handoff is cheaper than a false stop."""
    offset = 0
    for clause in _CLAUSE_SPLIT_RE.split(text):
        for m in pattern.finditer(clause):
            prefix = clause[: m.start()]
            if _NEGATION_RE.search(prefix):
                continue
            if _quote_parity_odd(prefix):
                continue
            at = offset + m.start()
            if _inside_quote(text[:at]):
                continue
            if _PROGRESSIVE_WAIT_RE.fullmatch(m.group(0)) and _status_line_wait(
                text, at, offset + m.end()
            ):
                continue
            if _reported_speech(text[:at]):
                continue
            if _third_party_clause(text[:at]):
                continue
            return True
        offset +=len(clause) + 1
    return False


def _any_pattern_matches(patterns, text: str) -> bool:
    return any(_pattern_matches(p, text) for p in patterns)

_BARE_IDENTIFIER_PATTERNS = [
    re.compile(r"\bchunk\s+C\d+\b", re.IGNORECASE),
    re.compile(r"\bAC\s+A\d+\b", re.IGNORECASE),
    re.compile(r"[(/]\s*[AC]\d+\b"),
    re.compile(r"\bdocs/plans/\S+"),
    re.compile(r"\b[0-9a-f]{7,40}\b", re.IGNORECASE),
    re.compile(r"\b(?:dlv|pln)-\S+", re.IGNORECASE),
]

_CATEGORY_CALL_RE = re.compile(
    r"\ba\s+(?:scope|product|direction|prioritization)\s+call\b", re.IGNORECASE
)

_RECOMMENDATION_RE = re.compile(
    r"\bI\s+recommend\b"
    r"|\bI'?d\s+suggest\b"
    r"|\bI\s+would\s+suggest\b"
    r"|\bmy\s+read\s+is\b"
    r"|\bI\s+lean\b"
    r"|\bunless\s+you'?d\s+rather\b"
    r"|\bunless\s+you\s+would\s+rather\b",
    re.IGNORECASE,
)

_DECIDABILITY_CORRECTION_TEXT = (
    "[guard] This is a PM call, but not decidable as written -- presume zero "
    "retained PM context: no bare identifiers up front, state the choice in "
    "plain words, the options, and a recommendation with its cost (this "
    "repo's reporting doctrine). Restate it so the PM can answer cold.\n"
)

_EXTERNAL_ACTION_PENDING_RE = re.compile(
    r"ask-before-external-action"
    r"|external[- ]action\b.{0,40}\b(?:pending|awaiting|authoriz)"
    r"|(?:may\s+i|requesting\s+(?:your\s+)?(?:authorization|permission))\b.{0,60}"
    r"\b(?:push|force[- ]push|delete|deploy|merge|commit)\b"
    r"|before\s+i\s+(?:push|force[- ]push|delete|deploy|commit)\b.{0,40}"
    r"(?:\bok\b|\bokay\b|\bconfirm|authoriz|permission)",
    re.IGNORECASE,
)

_WRONG_SIGNATORY_PATTERNS = [
    re.compile(r"\bwrong\s+signat(?:ure|ory)\b", re.IGNORECASE),
    re.compile(r"\bratify(?:ing)?\s+my\s+own\b", re.IGNORECASE),
    re.compile(r"\bmy\s+own\s+authorship\b", re.IGNORECASE),
    re.compile(r"\bapprove\s+my\s+own\b", re.IGNORECASE),
    re.compile(r"\bsign(?:ing)?\s+off\s+on\s+my\s+own\b", re.IGNORECASE),
    re.compile(r"\btwo-decider\b", re.IGNORECASE),
    re.compile(r"\bnamed\s+deciders\b", re.IGNORECASE),
    re.compile(r"\bthe\s+record'?s\s+deciders\b", re.IGNORECASE),
    re.compile(r"\bboth\s+deciders\b", re.IGNORECASE),
]

_AUTHORSHIP_ADMISSION_RE = re.compile(
    r"\bI\s+(?:wrote|authored)\s+\S+\b"
    r"|\bI(?:'m|\s+am)\s+one\s+of\s+the\s+named\s+deciders\b",
    re.IGNORECASE,
)

_RATIFICATION_VOCAB_RE = re.compile(
    r"\bsign[- ]?off\b|\bratif\w*\b|\bapprove\b", re.IGNORECASE
)

_APPETITE_DIVERGENCE_DETENT = "appetite_exceeded"
_POST_SIZE_PROMPT_DETENT = "post_size_prompt_pending"

_TAIL_WINDOW_BYTES = 200_000

_CORRECTION_TEXT = (
    "[guard] Stop hands the PM nothing actionable: finish it, or ask the real "
    "question. Operator acts: `Hands-on task:` or `Operator action:` line.\n"
)

_SIZING_TOPIC_PATTERNS = [
    re.compile(r"\bt-?shirt\b", re.IGNORECASE),
    re.compile(r"\bappetite\b", re.IGNORECASE),
    re.compile(r"\bxl[_ -]?exit\b", re.IGNORECASE),
    re.compile(r"\bpm-decision\b", re.IGNORECASE),
    re.compile(r"\b(?:XS|XL|XXL)\b"),
    re.compile(r"\b(?:cut|split)\s+it\b", re.IGNORECASE),
    re.compile(r"\bgo\s+with\s+that\b", re.IGNORECASE),
    re.compile(r"\bmulti-session\b", re.IGNORECASE),
    re.compile(r"\bsizing\s+lobby\b", re.IGNORECASE),
    re.compile(r"\bsized\s+it\b", re.IGNORECASE),
    re.compile(r"\bpost_size_prompt\b", re.IGNORECASE),
]

_DECLARATIVE_STALL_PATTERNS = [
    re.compile(r"^\s*(?:now\s+|so\s+)?proceeding\s+with\b", re.IGNORECASE),
    re.compile(r"^\s*(?:now\s+)?(?:starting|beginning)\s+(?:on|with|the)\b", re.IGNORECASE),
    re.compile(
        r"\bI'?ll\s+(?:now\s+)?(?:start|begin|get\s+on\s+with|move\s+on\s+to|"
        r"crack\s+on\s+with|kick\s+off|pick\s+up)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\bnext\s+(?:up\b|I'?ll\b)", re.IGNORECASE),
    re.compile(r"\bI'?ll\s+stop\s+\w+ing\b", re.IGNORECASE),
    # A claimed block that names no blocker: "blocked"/"waiting" not followed
    # by what it is blocked on.
    re.compile(
        r"\bI(?:['’]m|\s+am)\s+(?:currently\s+|now\s+)?(?:blocked|stuck|waiting)\b"
        r"(?!\s+(?:on|by|because|until|for|from|at|due|in)\b)",
        re.IGNORECASE,
    ),
]

_DECLARATIVE_STALL_CORRECTION_TEXT = (
    "[guard] This turn announces the next action instead of taking it. If "
    "available, take it and report what happened; if blocked, name the "
    "blocker and recommendation. See "
    "coordinator/snippets/em-operating-doctrine.md.\n"
)

_BULLET_CONTINUATION_LINE_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")


_DECLARED_OPERATOR_ACTION_RE = re.compile(
    r"^[ \t]*(?:(?:[-*+>]|\d+[.)])[ \t]+)?(?:\*\*|__)?"
    r"(?:hands-on[ \t]+task|operator[ \t]+action)[ \t]*:",
    re.IGNORECASE,
)


def _strip_declared_operator_actions(text: str) -> str:
    """Drop lines that declare an operator-only physical act (`Hands-on task:`
    / `Operator action:`) so no trigger or decidability check reads them."""
    return "\n".join(
        ln for ln in text.split("\n") if not _DECLARED_OPERATOR_ACTION_RE.match(ln)
    )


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


_STEP0_RECONCILE_CONFLICT_RE = re.compile(
    r"^RECONCILE-CONFLICT branch=\S+[ \t]*$", re.MULTILINE
)


def _block_strings(content) -> "list[str]":
    if isinstance(content, str):
        return [content]
    out: "list[str]" = []
    if isinstance(content, list):
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text" and isinstance(block.get("text"), str):
                out.append(block["text"])
            elif block.get("type") == "tool_result":
                out.extend(_block_strings(block.get("content")))
    return out


def _is_tool_result_only(content) -> bool:
    return (
        isinstance(content, list)
        and bool(content)
        and all(isinstance(b, dict) and b.get("type") == "tool_result" for b in content)
    )


def _turn_has_step0_reconcile_conflict(transcript_path: str) -> bool:
    """True when the current turn (after the last human user message) carries
    the pinned Step 0 `RECONCILE-CONFLICT branch=<b>` outcome line; its
    A/B/C ask is skill-mandated, never a manufactured blocker."""
    turn: "list[str]" = []
    for line in _tail_text(transcript_path).splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        msg = entry.get("message")
        content = msg.get("content") if isinstance(msg, dict) else None
        if entry.get("type") == "user" and not _is_tool_result_only(content):
            turn = []
            continue
        turn.extend(_block_strings(content))
    return any(_STEP0_RECONCILE_CONFLICT_RE.search(s) for s in turn)


def _matches_manufactured_blocker(text: str) -> bool:
    return any(_any_pattern_matches(patterns, text) for patterns in _PATTERN_GROUPS)


def _external_action_pending(text: str) -> bool:
    return bool(_EXTERNAL_ACTION_PENDING_RE.search(text))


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


def _extract_scalar(lines: "list[str]", key: str) -> "Optional[str]":
    prefix = key + ":"
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith(prefix):
            value = stripped[len(prefix):].strip()
            if "#" in value:
                value = value.split("#", 1)[0].strip()
            value = value.strip("'\"")
            return value
    return None


def _extract_detents(lines: "list[str]") -> "list[str]":
    values: "list[str]" = []
    collecting = False
    for raw_line in lines:
        stripped = raw_line.strip()
        if not collecting:
            if not stripped.startswith("detents:"):
                continue
            rest = stripped[len("detents:"):].strip()
            if rest.startswith("[") and rest.endswith("]"):
                inner = rest[1:-1]
                return [item.strip().strip("'\"") for item in inner.split(",") if item.strip()]
            collecting = True
            continue
        if stripped.startswith("- "):
            values.append(stripped[2:].strip().strip("'\""))
        elif stripped == "":
            continue
        else:
            break
    return values


def _is_null_scalar(value: "Optional[str]") -> bool:
    return value is None or value in ("null", "~", "None", "")


def _sizing_topic_in_scope(scope: str) -> bool:
    return any(pattern.search(scope) for pattern in _SIZING_TOPIC_PATTERNS)


def _sizing_object_exempts(repo_root: str, rel_path: str) -> bool:
    try:
        with open(os.path.join(repo_root, rel_path), "r", encoding="utf-8") as fh:
            lines = fh.readlines()
    except OSError:
        return True

    route = _extract_scalar(lines, "route")
    fork = _extract_scalar(lines, "fork")
    xl_exit = _extract_scalar(lines, "xl_exit")
    detents = _extract_detents(lines)

    if any(line.strip().startswith("pm_resolution:") for line in lines):
        return False

    fork_open = (
        _APPETITE_DIVERGENCE_DETENT in detents or _POST_SIZE_PROMPT_DETENT in detents
    ) and _is_null_scalar(fork)
    xl_open = route == "pm-decision" and _is_null_scalar(xl_exit)
    return fork_open or xl_open


def _sizing_exemption_applies(payload: Mapping) -> bool:
    session_id = payload.get("session_id")
    if not isinstance(session_id, str) or not session_id.strip():
        return False
    repo_root = _repo_root(payload)
    if repo_root is None:
        return False
    git_dir = _resolve_git_dir(os.path.join(repo_root, ".git"))
    if not git_dir:
        return False
    sizing_paths = [
        rel for rel in _touch_lines(git_dir, session_id) if is_sizing_path(rel)
    ]

    return any(_sizing_object_exempts(repo_root, rel) for rel in sizing_paths)


def _wrong_signatory_pending(scope: str, full_text: str) -> bool:
    if any(pattern.search(scope) for pattern in _WRONG_SIGNATORY_PATTERNS):
        return True
    return bool(
        _AUTHORSHIP_ADMISSION_RE.search(full_text)
        and _RATIFICATION_VOCAB_RE.search(full_text)
    )


def _split_sentences(text: str) -> "list[str]":
    pieces = re.split(r"(?<=[.!?])\s+|\n+", text)
    return [p.strip() for p in pieces if p.strip()]


def _trigger_window_idxs(text: str) -> "tuple[list[str], set]":
    sentences = _split_sentences(text)
    if not sentences:
        return sentences, set()
    trigger_idxs = set()
    for i, sentence in enumerate(sentences):
        for patterns in _PATTERN_GROUPS:
            if _any_pattern_matches(patterns, sentence):
                trigger_idxs.add(i)
                break
    if not trigger_idxs:
        return sentences, set()
    window_idxs = set()
    for i in trigger_idxs:
        window_idxs.update(range(max(0, i - 1), min(len(sentences), i + 2)))
    return sentences, window_idxs


_EM_ONLY_MARKER_PATTERNS = [
    re.compile(r"\b[AC]\d+\b"),
    re.compile(r"\b[A-Z][a-z0-9]+(?:[A-Z][a-z0-9]+)+\b"),
    re.compile(r"\b[a-z][a-z0-9]*_[a-z0-9_]+\b"),
    re.compile(r"\b\w+\(\)"),
    re.compile(r"(?<![\w-])--[a-z][\w-]*"),
    re.compile(r"\b[\w.-]+/[\w./-]+\.(?:py|md|ya?ml|json|sh|js|toml)\b"),
    re.compile(r"\b\w[\w-]*\.(?:py|md|ya?ml|json|sh|js|toml)\b"),
    re.compile(
        r"\bexit[- ]codes?\b|\bnegative-spec\b|\bexecute-plan\b|\bauthorization\s+gate\b"
        r"|\b(?:hook|guard|tripwire|sidecar|nonce|executor|subagent|worktree"
        r"|frontmatter|dispatch(?:ed)?)s?\b",
        re.IGNORECASE,
    ),
]

# A concrete quantity the PM can weigh (size, time, money). Drive-letter paths
# are deliberately not EM-only markers: they name the PM's own disks.
_QUANTITY_RE = re.compile(
    r"\d[\d,.]*\s*(?:[KMGT]i?B|%|hours?|hrs?|minutes?|mins?|days?|weeks?|seconds?)\b"
    r"|[$£€]\s*\d",
    re.IGNORECASE,
)


def _window_names_em_only_things(scope: str) -> bool:
    return _any_pattern_matches(_BARE_IDENTIFIER_PATTERNS, scope) or any(
        p.search(scope) for p in _EM_ONLY_MARKER_PATTERNS
    )


def _plain_noun_handoff(text: str) -> bool:
    """A handoff whose trigger window states a quantified choice and carries no
    EM-only marker. A quantity-free plain handoff stays on the altitude block."""
    sentences, window_idxs = _trigger_window_idxs(text)
    if not window_idxs:
        return False
    scope = " ".join(sentences[i] for i in sorted(window_idxs))
    return bool(_QUANTITY_RE.search(scope)) and not _window_names_em_only_things(scope)


def _final_sentence(text: str) -> str:
    sentences = _split_sentences(text)
    return sentences[-1] if sentences else ""


def _any_exemption_applies(payload: Mapping, text: str) -> bool:
    sentences, window_idxs = _trigger_window_idxs(text)
    scope = " ".join(sentences[i] for i in sorted(window_idxs)) if window_idxs else text

    final_idx = len(sentences) - 1 if sentences else -1
    final_sentence_eligible = bool(window_idxs) and final_idx == max(window_idxs) + 1
    sizing_in_scope = _sizing_topic_in_scope(scope) or (
        final_sentence_eligible and _sizing_topic_in_scope(_final_sentence(text))
    )
    return (
        _external_action_pending(scope)
        or (sizing_in_scope and _sizing_exemption_applies(payload))
        or _wrong_signatory_pending(scope, text)
    )


def _candidate_ownership_sentence(text: str) -> "Optional[str]":
    groups = (_HANDOFF_PATTERNS, _POSSESSIVE_PATTERNS, _OWNERSHIP_CUE_PATTERNS)
    for sentence in _split_sentences(text):
        for patterns in groups:
            if _any_pattern_matches(patterns, sentence):
                return sentence
    return None


def _has_bare_identifier(sentence: str) -> bool:
    return any(pattern.search(sentence) for pattern in _BARE_IDENTIFIER_PATTERNS)


def _has_category_call(sentence: str) -> bool:
    return bool(_CATEGORY_CALL_RE.search(sentence))


def _has_recommendation(full_text: str) -> bool:
    return bool(_RECOMMENDATION_RE.search(full_text))


def _fails_decidability(sentence: str, full_text: str) -> bool:
    return (
        _has_bare_identifier(sentence)
        or _has_category_call(sentence)
        or not _has_recommendation(full_text)
    )


def _final_stall_unit(text: str) -> str:
    paragraphs = [p for p in re.split(r"\n\s*\n", text.strip()) if p.strip()]
    if not paragraphs:
        return ""
    lines = [ln for ln in paragraphs[-1].splitlines() if ln.strip()]
    if len(lines) > 1 and _BULLET_CONTINUATION_LINE_RE.match(lines[-1]):
        idx = len(lines) - 1
        while idx > 0 and _BULLET_CONTINUATION_LINE_RE.match(lines[idx]):
            idx -= 1
        if not _BULLET_CONTINUATION_LINE_RE.match(lines[idx]):
            return lines[idx].strip()
    return _final_sentence(text)


def _is_declarative_stall(text: str) -> bool:
    unit = _final_stall_unit(text)
    if not unit:
        return False
    return any(pattern.search(unit) for pattern in _DECLARATIVE_STALL_PATTERNS)


def _emit_declarative_stall_verdict(text: str) -> dict:
    if _is_declarative_stall(text):
        return event_advisory("Stop", _DECLARATIVE_STALL_CORRECTION_TEXT)
    return no_advisory()


def _emit_decidability_verdict(candidate: str, text: str) -> dict:
    if _fails_decidability(candidate, text):
        return event_advisory("Stop", _DECIDABILITY_CORRECTION_TEXT)
    return no_advisory()


_GUARD_NAME = "guard-manufactured-blocker"
_AUTO_DISCHARGE_ACTION = "auto-discharged: this guard fires at most once per session"
_FIRED_MARKER_FILENAME = "guard-manufactured-blocker-fired.json"


def _fired_marker_path(payload: Mapping, filename: str = _FIRED_MARKER_FILENAME) -> "Optional[str]":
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


def _has_fired_this_session(payload: Mapping, filename: str = _FIRED_MARKER_FILENAME) -> bool:
    path = _fired_marker_path(payload, filename)
    if not path:
        return False
    try:
        return os.path.isfile(path)
    except OSError:
        return False


def _mark_fired_this_session(payload: Mapping, filename: str = _FIRED_MARKER_FILENAME) -> None:
    path = _fired_marker_path(payload, filename)
    if not path:
        return
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write("1")
    except OSError:
        pass


def _auto_discharge_fire(payload: Mapping) -> None:
    """Record this fire AND its discharge in the same call -- no manual
    `block-discharge record` round trip is needed, since this guard now
    fires at most once per session (`_has_fired_this_session` gates every
    repeat). Best-effort: any read/write failure is swallowed, matching
    this module's fail-open contract."""
    session_id = payload.get("session_id")
    if not isinstance(session_id, str) or not session_id.strip():
        session_id = "unknown-session"
    repo_root = _repo_root(payload)
    if repo_root is None:
        return
    try:
        nonce = _block_discharge.record_fire(repo_root, session_id, _GUARD_NAME, _CORRECTION_TEXT)
        if nonce is not None:
            _block_discharge.record_discharge(repo_root, session_id, nonce, _AUTO_DISCHARGE_ACTION)
    except Exception:
        pass


@register_op("hooks.guard_manufactured_blocker")
def _handler(params: dict, repo_root=None) -> dict:
    payload = payload_of(params)

    if payload.get("agent_id"):
        return no_advisory()
    if payload.get("stop_hook_active"):
        return no_advisory()

    transcript_path = payload.get("transcript_path")
    if not isinstance(transcript_path, str) or not transcript_path:
        return no_advisory()

    text = _final_assistant_text(transcript_path)
    if not text:
        return no_advisory()

    text = _strip_declared_operator_actions(text)
    if not text.strip():
        return no_advisory()

    if _turn_has_step0_reconcile_conflict(transcript_path):
        return no_advisory()

    if not _matches_manufactured_blocker(text):
        candidate = _candidate_ownership_sentence(text)
        if candidate is None:
            return _emit_declarative_stall_verdict(text)
        return _emit_decidability_verdict(candidate, text)

    if _any_exemption_applies(payload, text) or _plain_noun_handoff(text):
        candidate = _candidate_ownership_sentence(text) or text
        return _emit_decidability_verdict(candidate, text)

    if _has_fired_this_session(payload):
        return no_advisory()

    try:
        posture = resolve_posture(_repo_root(payload))
    except Exception:
        posture = "precision"

    _mark_fired_this_session(payload)
    _auto_discharge_fire(payload)

    if posture in ("default", "substrate-free"):
        return apply_guard_level(GUARD_NAME, deny("Stop", _CORRECTION_TEXT)) or no_advisory()

    return event_advisory("Stop", _CORRECTION_TEXT)
