"""Lexical detector for plans and DRs that defer or contradict an accepted PM ruling.

A tripwire, not a judge. Limits, stated so a caller never over-reads a pass:
  - Deferral: a defer-pattern match (defer/park/punt/await/wait-on + PM/human/owner, "leave it to
    the PM", "the PM should decide", "TBD", "open question", the five legacy phrases) in a
    paragraph (blank-line separated) is matched against each accepted ruling's scope tokens
    (word-boundary, case-insensitive; glob tokens via fnmatch) and its id. A deferral phrased
    outside the family is not seen.
  - Follow-up exit: a scope-hit paragraph naming a follow-up ask/baton/plan/run, a separate ask or
    a later/future ask defers that ruling with or without a `?`, scope-out line or not. Only a
    `plan-tasks` row whose `traces_to_brief` or `body` cites the ruling id (or a `pm_turn:` line)
    clears it. A refuse reply carries `pm_verbatims` {ruling id: Ruling.text}.
  - Gated execution row: a defer or follow-up phrase inside a `plan-tasks` row carrying `em_run:
    true`, `needs_slot: true`, `blocked_on` or `external_gate` is cleared for ruling R when another
    open, non-gated row cites R and has no transitive `depends_on` path to the gated row. Rows are
    located by line span; a phrase in plan prose is never cleared; contradiction never is.
  - A defer phrase inside double quotes or backticks is a mention, not a deferral, and is skipped.
  - Named owner: a defer phrase whose only actor is a bare "owner" is skipped when its sentence
    attributes ownership to a named party ("held by the render team", "owned by X", "owner: X",
    "X owns"). The PM, the human and the product owner are never a named party, so "PM to
    confirm" and "held by the product owner (owner to confirm)" still defer.
  - Section name: naming a section titled "Open Questions" is never a deferral: directly after "see",
    "under", "in the", "#" or "§" (also through a list of capitalised section names), wrapped in
    emphasis marks and not followed by a colon, or followed by "heading"/"section". Bold with a colon
    ("**Open Questions**: which backend wins, for the PM.") is a live ask.
  - Unnamed deferral: a defer phrase whose paragraph holds no `?`. It is refused whether or not
    a ruling matches; a named question is the only legitimate shape for surfacing to the PM.
  - Negated hand-off: a defer or follow-up phrase preceded, inside its own clause, by an odd number
    of negation words ("never ask the PM to approve", "nothing is deferred to the PM", "do not
    wait for the PM") is not a deferral. Clauses break at `; : , . ? !`, a dash, a line end, "and"
    and a contrast word ("but", "then", "however"), so "Do not change it; awaiting the PM" and
    "not built, needs a PM ruling" still defer. An even count ("not without the PM to decide") is
    not cleared. A negation word inside a hyphen/underscore/slash-joined identifier is a name.
  - Contradiction: a line citing a ruling id (word-boundary) or quoting its full text, with a
    negation or withdrawal marker in the same clause (clauses break at `; : . ? !`, a dash, a line
    end and a comma before "per", "under", "as", "because" and the like; not at "and" or "but",
    so "out of scope, but we override it" still contradicts), or an explicit `contradicts: <id>`. A citation in a trailing parenthetical of a
    negative sentence ("Never X after Y (<id>).") cites the rule behind that text and is no
    contradiction, unless the sentence rejects the rule ("We will not follow this ruling (<id>).").
  - Locations: a refuse reply carries `locations`, one entry per unnamed phrase and per deferred
    or contradicted ruling: the matched phrase or citation, its 1-based line number counted from
    the first line of the text (frontmatter included) and that line's text.
  - target_mismatch: a sentence naming a ruling target's quantity and stating a number that fails
    the target's comparator after unit normalisation (length, time, bytes). A number led by
    "not", "than", "from", "was", "previously" or "formerly" is a mention of the old value.
  - silent_override_value: a scope-hit paragraph's sentence states a different number, in the
    same dimension and sharing a content word (beyond the ruling's scope tokens), than a number in the ruling's text. Applies
    whether or not the id is cited.
  - silent_override_negation: a scope-hit paragraph's sentence that does not cite the ruling id,
    holds >=70% of a ruling sentence's content words, and has the opposite negation polarity.
    Both silent-override checks are lexical overlap: a paraphrase sharing no content word passes.
  - Supersession: an accepted ruling whose id is an exact member of a later-recorded accepted
    ruling's `scope` (non-empty `recorded` >= its own, mutual pairs excepted) is not gated.
  - Verbatim quote: a quoted or backticked span of >=4 words that is a contiguous fragment of the
    cited ruling's text does not count its own negation toward `cited_with_negation`.
  - Applied citation: a line citing a ruling id after "applying", "applies", "applied", "per",
    "under" or "APM ruling", with no negation ahead of that phrase and no override/reject word,
    applies the ruling; negation in the applied content is not cited_with_negation. So does a line
    where the id is directly followed by "says", "states", "holds" or "requires", with no negation
    ahead of the id and no override/reject word. Limit: that attribution does not apply when the
    rest of the line turns the ruling down: the writer ("we", "this run", "here") beside a negation;
    or a later clause or sentence that names the writer, judges the ruling ("which is wrong",
    "obsolete"), sets it aside ("disregard it", "anyway"), negates its standing ("does not apply",
    "no longer holds", "not done"), or follows a contrast ("but", "however") and points back at it
    or at the run. Lexical: a rejection worded outside these passes.
  - Scope-out: a line citing a ruling id that scopes it out of the run ("out of scope", "not in
    scope", "excluded", "do not touch") with no other negation is neither a contradiction nor a
    deferral of that ruling; a line that also overrides or rejects it is not a scope-out.
  - Clearance: only `pm_turn: <ref> <YYYY-MM-DD> <ruling-id>` clears, and only that id: the date
    must be after the ruling's `recorded` (an empty `recorded` sets no lower bound), <ref> must
    be an existing repo-relative file inside the root, and the cited turn's text must state an
    override of the ruling (`citations.verify_pm_turn_citation`). A flagged ruling whose cited turn
    resolves but overrides nothing carries reason `non_override_pm_turn`. Unnamed deferrals are
    never cleared. Second path, APM-route kinds only (`authority_laundering`, `k_decision_rewrite`):
    an `apm-rulings` memo whose `clears: [{text_sha256, ruling}]` frontmatter names the defect's
    `clearance_sha256` (the whitespace-collapsed paragraph the line sits in, never its line number)
    and its ruling drops that one defect; a reworded paragraph or another ruling is not cleared.
    An entry that also carries `plan: <repo-relative path>` clears that ruling for every wording of
    that plan (matched against `path`) and never for another plan.
  - Citation defects: a `pm_turn:` line whose ref does not resolve, a lesson citation that resolves
    to no file, `engine-size-rule` authority, a "not a blocker" / "non-blocking" relaxation of a
    standing verbatim, and an EM-drafted `K<n>` rewrite of one refuse with `citation_defects`;
    the reply names `legal_outcomes`. A line citing a ruling id beside "not a blocker", or text
    using vendor sources ("copy from vendor", "git show vendor", "start there") against a
    clean-room/vendor ruling, is contradicted.

Pure: one `Path.exists` per citation, no subprocess, no git.
"""
from __future__ import annotations

import bisect
import fnmatch
import hashlib
import math
import re
from dataclasses import replace
from pathlib import Path
from typing import Iterable

from coordinator_core.rulings import store
from coordinator_core.rulings.contract import GATE_ROUTE, STATUS_ACCEPTED, Ruling
from coordinator_core.session import record_homes
from coordinator_core.session.output_tree_layout import locate

_ACTOR = r"(?:(?:the|a|an|our|their)\s+)?(?:PM|human|(?:product\s+)?owner)(?:'s)?\b(?!/\w)"
_SINGLE_QUOTED_RE = re.compile(r"(?<![\w'])'[^'\n]{1,200}'(?![\w'])")
_GAP = r"[^.?!\n]{0,40}?"
_HANDOFF_GAP = r"(?:(?!\b(?:ends?|when|whenever|once|after|as\s+soon\s+as)\b)[^.?!\n]){0,40}?"
DEFER_RE = re.compile(
    r"pending\s+an?\s+PM\s+ruling|PM\s+to\s+decide|needs?\s+an?\s+PM\s+ruling"
    r"|deferred\s+to\s+the\s+PM"
    rf"|\b(?:defer\w*|punt\w*|await\w*|wait(?:s|ing)?\s+(?:on|for)){_HANDOFF_GAP}\b{_ACTOR}"
    # A closed status parenthetical cannot hand off to the owner of the next item.
    rf"|\bpark(?:ed|ing|s)?\b(?!\s*\)\s*[,;]){_HANDOFF_GAP}\b{_ACTOR}"
    rf"|\bleav(?:e|es|ing)\b{_GAP}\b(?:to|with|for|up\s+to)\s+{_ACTOR}"
    rf"|\b{_ACTOR}\s+(?:should|must|needs?\s+to|to|will|can)\s+(?:weigh\s+in|decide|rule|call|choose|confirm|approve)"
    # "Open Questions bullet 1" names a section of the synthesis; it hands nothing off.
    r"|\bTBD\b|\bopen\s+questions?\b(?!\s+(?:bullets?|section|heading|list|item|row|para\w*)\b)",
    re.IGNORECASE,
)
_DEFER_KEYS = ("pm", "human", "owner", "tbd", "open")
_SECTION_NAME_LIST = (
    r"(?:(?:the\s+)?(?-i:[*_]*[A-Z][\w-]*(?:\s+[A-Z][\w-]*)*[*_]*)\s*(?:,\s*(?:(?:and|or)\s+)?|\s(?:and|or)\s+))*"
)
_HEADING_REF_BEFORE_RE = re.compile(
    rf"(?:#|§|\bsee|\bunder|\bin\s+the)\s*{_SECTION_NAME_LIST}[*_]*$", re.IGNORECASE
)
_EMPHASIS_MARKS = ("**", "__", "*", "_")


def _heading_reference(text: str, m: re.Match[str]) -> bool:
    """True when `m` is an "open questions" hit that names a heading: the text before it ends in
    "#", "§", "see", "under" or "in the", optionally followed by other capitalised section names
    joined by "and", "or" or commas ("under **Limitations** and **Open Questions**"). Any other
    DEFER_RE hit is never one."""
    return m.group(0).lower().startswith("open") and bool(_HEADING_REF_BEFORE_RE.search(text[: m.start()]))


def _emphasised_name(text: str, m: re.Match[str]) -> bool:
    """True when `m` is an "open questions" hit wrapped in emphasis marks (`**Open Questions**`) and
    not followed by a colon: a section's name, not a label introducing a question. Bold alone is no
    exemption; "**Open Questions**: which backend wins, for the PM." is a live ask."""
    if not m.group(0).lower().startswith("open"):
        return False
    before, after = text[: m.start()], text[m.end() :]
    for mark in _EMPHASIS_MARKS:
        if before.endswith(mark) and after.startswith(mark):
            return re.match(r"\s*:", after[len(mark) :]) is None
    return False


_HEADING_NAME_AFTER_RE = re.compile(r"[^.?!\n:;]{0,40}?\b(?:heading|header|section)\b", re.IGNORECASE)
_FENCE_RE = re.compile(r"^[ \t]*(?:```|~~~)")


def _named_as_heading(text: str, m: re.Match[str]) -> bool:
    """True when `m` is an "open questions" hit followed, in the same clause, by "heading",
    "header" or "section" ("the Open Questions for the PM heading"): the text names a heading."""
    return m.group(0).lower().startswith("open") and bool(_HEADING_NAME_AFTER_RE.match(text, m.end()))


_REFERENT_RE = re.compile(r"\b(?:PM|operator|user|human|product\s+owner)(?:'s)?\b", re.IGNORECASE)
_REFERENT_WINDOW = 40


def _placeholder_hit(m: re.Match[str]) -> bool:
    """True when `m` is a bare placeholder ("TBD") or an "open question" hit: neither names a
    recipient by itself."""
    return m.group(0)[:3].lower() in ("tbd", "ope")


def _has_referent(ident: str, m: re.Match[str]) -> bool:
    """True when a non-negated PM / operator / user / human / owner word sits within
    `_REFERENT_WINDOW` characters of `m` on its own line (`ident` has identifiers blanked)."""
    ls = ident.rfind("\n", 0, m.start()) + 1
    le = ident.find("\n", m.end())
    le = len(ident) if le == -1 else le
    lo, hi = max(ls, m.start() - _REFERENT_WINDOW), min(le, m.end() + _REFERENT_WINDOW)
    return any(
        not _handoff_negated(ident, lo + r.start(), lo + r.end())
        for r in _REFERENT_RE.finditer(ident[lo:hi])
    )


def _quoted_ranges(text: str) -> list[tuple[int, int]]:
    """Character ranges of `text` inside a fenced code block, a `> ` blockquote or a PM-brief /
    verbatim section: quoted material, where an "open questions" hit mentions a heading."""
    raw = text.split("\n")
    quoted = _quotation_lines([ln.rstrip("\r") for ln in raw])
    fenced: set[int] = set()
    inside = False
    for n, ln in enumerate(raw, 1):
        if _FENCE_RE.match(ln):
            inside = not inside
            fenced.add(n)
        elif inside:
            fenced.add(n)
    out: list[tuple[int, int]] = []
    pos = 0
    for n, ln in enumerate(raw, 1):
        if n in quoted or n in fenced:
            out.append((pos, pos + len(ln)))
        pos += len(ln) + 1
    return out


def _in_ranges(pos: int, ranges: list[tuple[int, int]]) -> bool:
    return any(s <= pos <= e for s, e in ranges)


FOLLOW_UP_RE = re.compile(
    r"\bfollow[\s-]?ups?\s+(?:ask|baton|plan|run)s?\b|\bseparate\s+asks?\b|\b(?:later|future)\s+asks?\b",
    re.IGNORECASE,
)
_PLAN_TASKS_FENCE_RE = re.compile(r"^[ \t]*```[^\n]*plan-tasks[^\n]*\n(.*?)^[ \t]*```", re.MULTILINE | re.DOTALL)
NEGATION_RE = re.compile(
    r"\b(?:not|no\s+longer|never|without|withdraw\w*|overrid\w+|supersed\w+|revok\w+|rescind\w*"
    r"|reject\w*|ignor\w+|waiv\w+|drop(?:s|ped)?|revers\w+|contrary\s+to|instead\s+of|despite)\b"
    r"|n't\b",
    re.IGNORECASE,
)
_CONTRADICTS_RE = re.compile(r"^\s*contradicts:\s*(\S+)", re.IGNORECASE)
_PM_TURN_RE = re.compile(r"^\s*pm_turn:\s*(\S+)\s+(\d{4}-\d{2}-\d{2})\s+(\S+)\s*$")
_QUOTED_RE = re.compile(r'"[^"\n]*"|`[^`\n]*`')
_WORD_RE = re.compile(r"[^\s,;()\[\]{}\"'`]+")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+|\n")

# unit -> (dimension, factor to the dimension's base unit)
_UNITS: dict[str, tuple[str, float]] = {
    "um": ("length", 1e-6), "µm": ("length", 1e-6), "mm": ("length", 1e-3),
    "cm": ("length", 1e-2), "m": ("length", 1.0), "km": ("length", 1e3),
    "inch": ("length", 0.0254), "inches": ("length", 0.0254),
    "ms": ("time", 1e-3), "s": ("time", 1.0), "sec": ("time", 1.0), "secs": ("time", 1.0),
    "second": ("time", 1.0), "seconds": ("time", 1.0), "min": ("time", 60.0),
    "mins": ("time", 60.0), "minute": ("time", 60.0), "minutes": ("time", 60.0),
    "h": ("time", 3600.0), "hr": ("time", 3600.0), "hrs": ("time", 3600.0),
    "hour": ("time", 3600.0), "hours": ("time", 3600.0),
    "b": ("bytes", 1.0), "kb": ("bytes", 1e3), "mb": ("bytes", 1e6), "gb": ("bytes", 1e9),
    "kib": ("bytes", 1024.0), "mib": ("bytes", 1024.0**2), "gib": ("bytes", 1024.0**3),
    "%": ("percent", 1.0),
}
_UNIT_ALT = "|".join(sorted((re.escape(u) for u in _UNITS if u != "%"), key=len, reverse=True))
_NUMBER_RE = re.compile(
    rf"(?<![\w.])(\d+(?:\.\d+)?)(?:\s*(%|(?:{_UNIT_ALT})(?![A-Za-z0-9])))?",
    re.IGNORECASE,
)
_OLD_VALUE_LEAD_RE = re.compile(
    r"(?:\bnot|\bthan|\bfrom|\bwas|\bpreviously|\bformerly)\s+(?:about\s+|~\s*)?$", re.IGNORECASE
)
_STOPWORDS = frozenset(
    "the and for that with this are was any all but can will must should has have its from into "
    "than then when what which there their does been being per not never without nor cannot "
    "longer one two out use used via".split()
)
_CONTENT_WORD_RE = re.compile(r"[a-z0-9]{3,}")
_QUANTITY_SEP = r"[\s_-]+"


def _norm(s: str) -> str:
    return " ".join(s.lower().split())


_IDENT_RE = re.compile(r"[\w.]+(?:[-/][\w.]+)+")


def _prose_negation(line: str) -> bool:
    """A negation word in `line` outside hyphen/underscore/slash-joined identifiers: `never` inside
    a cited ruling id or filename is a name, not a negation."""
    return NEGATION_RE.search(_IDENT_RE.sub(lambda m: " " * len(m.group(0)), line)) is not None


_CITE_RES: dict[str, re.Pattern[str]] = {}


def _cite_re(rid: str) -> re.Pattern[str]:
    """The word-boundary pattern that finds ruling id `rid` as a citation; built once per id."""
    rx = _CITE_RES.get(rid)
    if rx is None:
        if len(_CITE_RES) > 4096:
            _CITE_RES.clear()
        rx = _CITE_RES[rid] = re.compile(rf"(?<![A-Za-z0-9._-]){re.escape(rid)}(?![A-Za-z0-9_-])")
    return rx


def _cites_id(line: str, rid: str) -> bool:
    return rid in line and _cite_re(rid).search(line) is not None


_STRONG_NEGATION_RE = re.compile(
    r"\b(?:withdraw\w*|overrid\w+|supersed\w+|revok\w+|rescind\w*|reject\w*|ignor\w+|waiv\w+"
    r"|drop(?:s|ped)?|revers\w+|contrary\s+to|instead\s+of|despite)\b",
    re.IGNORECASE,
)
_APPLY_LEAD = r"(?:\b(?:applying|applies|applied|per|under)\s+|\bAPM\s+ruling\s*[:,]?\s*)(?:(?:the|an?)\s+)?(?:APM\s+)?(?:ruling\s*[:,]?\s*)?[(\[]?"
_APPLY_LEAD_WINDOW = 24


_ATTRIBUTION_VERB = r"[`)\]\"'*_]*\s+(?:says|states|requires|holds(?!\s+(?:not|no\s+longer|never)\b))\b"
_TURN_RE = re.compile(
    r"[;.?!](?=\s|$)|[—–(\[]|\s-{1,2}\s|\b(?:and|but|however|yet|whereas|although|though|while|which|so|then)\b",
    re.IGNORECASE,
)
_WRITER = r"\b(?:we|us|our|(?-i:I)|here|this\s+(?:run|plan|ask|change|session|report|repo))\b"
_BACK_REFERENCE = r"\b(?:it|this|that|these|those|them|they|ruling|rule)\b"
_WRITER_RE = re.compile(_WRITER, re.IGNORECASE)
_AFTER_TURN_RE = re.compile(rf"{_WRITER}|{_BACK_REFERENCE}", re.IGNORECASE)
_REFERRED_RE = re.compile(rf"{_BACK_REFERENCE}|\bthe\s+(?:run|plan|ask|change|session|report|repo)\b", re.IGNORECASE)
_SEGMENT_RE = re.compile(rf"({_TURN_RE.pattern}|,)", re.IGNORECASE)
_CONTRASTS = frozenset({"but", "however", "yet", "whereas", "although", "though"})
_END = r"(?=\s*(?:$|[.!?;,)\]]))"
_OBJECT = r"\s+(?:(?:it|this|that|them|these|those)\b|the\s+(?:ruling|rule)\b)"
# A segment that passes judgement on the ruling: "which is wrong", "; obsolete", "(outdated)".
_JUDGEMENT_RE = re.compile(
    r"^\W*(?:(?:which|and)\W+)*(?:(?:it|this|that|(?:the|this|that)\s+(?:ruling|rule))\s+)?"
    r"(?:(?:is|was|are|has\s+been|seems)\s+)?(?:(?:now|simply|plainly|just|also|quite)\s+)?"
    r"(?:wrong|incorrect|mistaken|obsolete|outdated|stale|void|invalid|moot|defunct|dead)\b"
    rf"(?:{_END}|(?=\s+(?:here|now|today)\b))",
    re.IGNORECASE,
)
_REPUDIATION_RE = re.compile(
    rf"\b(?:anyway|anyhow|regardless|nonetheless|nevertheless)\b"
    rf"|\b(?:disregard|discard|forget|set\s+aside|put\s+aside)\w*(?:{_OBJECT}|{_END})",
    re.IGNORECASE,
)
_NEGATED_STANDING_RE = re.compile(
    rf"(?:{NEGATION_RE.pattern}|\b(?:no|nothing|none|nobody|nor)\b)(?:\s+\w+){{0,2}}?\s+"
    r"(?:follow|honou?r|obey|appl|comply|compli|respect|accept|adopt|abide|heed|uphold|enforce|hold|bind|stand|happen"
    r"|do\b|doing\b|done\b|mind\b|valid\b|true\b|correct\b|right\b|in\s+force\b)\w*"
    rf"(?:{_END}|{_OBJECT}|(?=\s+(?:here|now|today)\b))",
    re.IGNORECASE,
)


def _rejected_after(tail: str) -> bool:
    """`tail` (the text after an attribution verb, identifiers blanked) turns the ruling down rather
    than stating its content; see the module docstring's "Applied citation" limit."""
    tail = re.sub(r"^\s*that\b", " ", tail, flags=re.IGNORECASE)
    if _WRITER_RE.search(tail) and _HANDOFF_NEGATION_RE.search(tail):
        return True
    pieces = _SEGMENT_RE.split(tail)
    contrasted = False
    for mark, part in zip(pieces[1::2], pieces[2::2]):
        if mark != ",":
            contrasted = mark.lower() in _CONTRASTS
        if (
            _WRITER_RE.search(part)
            or _JUDGEMENT_RE.match(part)
            or _REPUDIATION_RE.search(part)
            or _NEGATED_STANDING_RE.search(part)
            or (contrasted and _REFERRED_RE.search(part))
        ):
            return True
    return False


def _attributed_tails(line: str, ident: str, rid: str) -> list[str]:
    """The text of `ident` after each "<rid> says/states/holds/requires" of `line` that has no
    negation (and no "what <rid> says") ahead of the id."""
    attributed = rf"(?<![A-Za-z0-9._-]){re.escape(rid)}(?![A-Za-z0-9_-]){_ATTRIBUTION_VERB}"
    out: list[str] = []
    for m in re.finditer(attributed, line, re.IGNORECASE):
        lead = ident[: m.start()]
        if not NEGATION_RE.search(lead) and not re.search(r"\bwhat\s+\W*$", lead, re.IGNORECASE):
            out.append(ident[m.end() :])
    return out


def _turned_down(line: str, rid: str) -> bool:
    """`line` attributes content to `rid` and a later clause negates its standing ("which does not
    apply") or the writer's or a referred-back compliance ("; we are not doing this"), wherever the
    negation sits relative to the id's clause."""
    return any(
        _NEGATED_STANDING_RE.search(part) or (_HANDOFF_NEGATION_RE.search(part) and _AFTER_TURN_RE.search(part))
        for tail in _attributed_tails(line, _blank_idents(line), rid)
        for part in _TURN_RE.split(tail)[1:]
    )


def _applied_citation(line: str, rid: str) -> bool:
    """`line` cites `rid` as the rule being applied ("applying <id>", "per <id>", "APM ruling
    <id>") with no negation ahead of that phrase, or attributes content to it ("<id> says ...")
    with no negation ahead and no later rejection, and carries no override/reject word: negation in
    the applied rule's own content is then the rule's text, not a negation of it."""
    ident = _IDENT_RE.sub(lambda m: " " * len(m.group(0)), line)
    if _STRONG_NEGATION_RE.search(ident):
        return False
    tails = _attributed_tails(line, ident, rid)
    # The first tail holds every later one, so a later re-attribution cannot undo a rejection.
    if tails and not _rejected_after(tails[0]):
        return True
    for m in re.finditer(rf"{_APPLY_LEAD}(?<![A-Za-z0-9._-]){re.escape(rid)}(?![A-Za-z0-9_-])", line, re.IGNORECASE):
        lead = ident[max(0, m.start() - _APPLY_LEAD_WINDOW) : m.start()]
        if not NEGATION_RE.search(lead):
            return True
    return False


_SCOPE_OUT_RE = re.compile(
    r"\bout[\s-]of[\s-]scope\b|\bnot\s+in\s+scope\b|\boutside\s+(?:the\s+|this\s+)?(?:scope|plan|run|ask)\b"
    r"|\bscop(?:e|es|ed|ing)\s+(?:\w+\s+)?out\b|\bexcluded\b"
    r"|\b(?:do|does|will)\s+not\s+(?:touch|cover|address|include|handle)\b"
    r"|\bnot\s+part\s+of\s+(?:this|the)\s+(?:plan|run|ask)\b",
    re.IGNORECASE,
)


_RELAX_RE = re.compile(
    r"\bnot\s+a\s+blocker\b|\bnon-?blocker\b|\bnon-?blocking\b|\bengine-size-rule\b", re.IGNORECASE
)
_TAINTED_USE_RE = re.compile(
    r"\bcopy\w*\b[^.\n]{0,60}?\bfrom\s+(?:the\s+)?vendor\b|\bgit\s+show\s+vendor\b|\bstart\s+there\b",
    re.IGNORECASE,
)
_FORBIDS_VENDOR_RE = re.compile(r"vendor|tainted|clean[\s-]?room", re.IGNORECASE)
_TAINTED_CONTEXT_RE = re.compile(r"vendor|tainted", re.IGNORECASE)


def _scope_out(line: str) -> bool:
    """`line` scopes something out of the run and says nothing else negative: a scope-out phrase
    whose own negation ("not in scope") is its only one. A line that also overrides, rejects or
    drops keeps its negation and is not a scope-out. A line calling a ruling "not a blocker" or
    claiming engine-size-rule authority is never a scope-out."""
    if not _SCOPE_OUT_RE.search(line) or _RELAX_RE.search(_QUOTED_RE.sub(" ", line)):
        return False
    return not _prose_negation(_SCOPE_OUT_RE.sub(lambda m: " " * len(m.group(0)), line))


def _scoped_out_ids(paragraph: str, rulings: list[Ruling]) -> set[str]:
    """Ids of `rulings` cited on a scope-out line of `paragraph`."""
    lines = [ln for ln in paragraph.splitlines() if _scope_out(ln)]
    if not lines:
        return set()
    return {r.id for r in rulings if any(_cites_id(ln, r.id) for ln in lines)}


_CLAUSE_BREAK_RE = re.compile(
    r"[;—–\n]|[:.?!](?=\s|$)"
    r"|,(?=\s*(?:per|under|appl\w+|as|because|since|citing|see|following|via|which|where|so)\b)",
    re.IGNORECASE,
)
_HANDOFF_BREAK_RE = re.compile(
    _CLAUSE_BREAK_RE.pattern + r"|,(?=\s|$)|\b(?:and|but|however|yet|whereas|although|though|while|then)\b",
    re.IGNORECASE,
)
_HANDOFF_NEGATION_RE = re.compile(
    NEGATION_RE.pattern + r"|n’t\b|\b(?:no|nothing|none|nobody|nor|disclaim\w*)\b", re.IGNORECASE
)


def _blank_idents(s: str) -> str:
    return _IDENT_RE.sub(lambda m: " " * len(m.group(0)), s)


def _clause_of(s: str, start: int, end: int, breaks: re.Pattern[str]) -> tuple[int, int]:
    """Bounds of the clause of `s` holding [start, end): the nearest break before `start` to the
    nearest break at or after `end`."""
    cs, ce = 0, len(s)
    for m in breaks.finditer(s):
        if m.end() <= start:
            cs = m.end()
        elif m.start() >= end:
            ce = m.start()
            break
    return cs, ce


def _handoff_negated(ident: str, start: int, end: int) -> bool:
    """The phrase at [start, end) of `ident` (identifiers blanked) is under an odd number of
    negation words from the start of its clause."""
    cs, _ = _clause_of(ident, start, end, _HANDOFF_BREAK_RE)
    return len(_HANDOFF_NEGATION_RE.findall(ident[cs:end])) % 2 == 1


_REJECT_VERB = (
    r"(?:withdraw|overrid|supersed|revok|rescind|reject|ignor|waiv|drop|revers"
    r"|follow|honou?r|obey|apply|appli|comply|respect|accept|adopt|observe|abide|heed|uphold|enforce"
    r"|implement|keep|use|satisf)\w*"
)
_RULE_OBJECT = (
    r"(?:with\s+|by\s+)?(?:(?:this|that|the|these|those|our|its|any|a|an)\s+)?(?:[\w'-]+\s+){0,2}?"
    r"(?:rulings?|rules?|decisions?|polic(?:y|ies)|directives?|instructions?|constraints?|DRs?)\b"
)
_REJECT_RULE_RE = re.compile(
    rf"\b{_REJECT_VERB}(?:\s+{_RULE_OBJECT}|\s+(?:it|this|that|them|these|those)\s*$|\s*$)", re.IGNORECASE
)


def _rejects_rule(lead: str) -> bool:
    """`lead` (the text ahead of a parenthetical citation) turns down the cited rule itself: a
    reject or obedience verb whose object is a rule, or that ends the lead."""
    return _REJECT_RULE_RE.search(lead) is not None


def _trailing_paren_open(line: str, start: int, end: int) -> int | None:
    """Index of the bracket opening the parenthetical that holds [start, end) of `line` when that
    parenthetical closes at the end of its sentence, else None."""
    before, after = line[:start], line[end:]
    ob = max(before.rfind("("), before.rfind("["))
    if ob < 0 or re.search(r"[)\]]", before[ob:]):
        return None
    close = re.search(r"[)\]]", after)
    if close is None or re.search(r"[(\[]", after[: close.start()]):
        return None
    if re.match(r"\s*(?:[.!?;]+(?:\s|$)|$)", after[close.end() :]):
        return ob
    return None


def _citation_spans(line: str, rid: str) -> list[tuple[int, int]]:
    if rid not in line:
        return []
    return [m.span() for m in _cite_re(rid).finditer(line)]


def _blank_citations(line: str, rid: str) -> str:
    """`line` with each citation of ruling id `rid` blanked (offsets kept): a number inside the id is
    its name, not a value the text states."""
    out = line
    for start, end in _citation_spans(line, rid):
        out = out[:start] + " " * (end - start) + out[end:]
    return out


_QUOTE_HEADING_RE = re.compile(r"^(#{1,6})[ \t]+(?:PM[ \t]+(?:brief|intent|verbatims?)|verbatim\b)", re.IGNORECASE)
_ANY_HEADING_RE = re.compile(r"^(#{1,6})[ \t]")


def _quotation_lines(lines: list[str]) -> set[int]:
    """1-based numbers of `lines` inside a `> ` blockquote or a PM-brief / verbatim section: the
    plan quotes someone there, so a ruling in it is cited, never negated by the plan's own prose."""
    out: set[int] = set()
    level = 0
    for n, raw in enumerate(lines, 1):
        h = _ANY_HEADING_RE.match(raw)
        if h:
            q = _QUOTE_HEADING_RE.match(raw)
            if q:
                level = len(q.group(1))
            elif level and len(h.group(1)) <= level:
                level = 0
            continue
        if level or raw.lstrip().startswith(">"):
            out.add(n)
    return out


_TEXT_RES: dict[str, re.Pattern[str] | None] = {}


def _ruling_text_re(ruling: Ruling) -> re.Pattern[str] | None:
    text = ruling.text
    if text in _TEXT_RES:
        return _TEXT_RES[text]
    words = text.split()
    rx = re.compile(r"\s+".join(re.escape(w) for w in words), re.IGNORECASE) if words else None
    if len(_TEXT_RES) > 1024:
        _TEXT_RES.clear()
    _TEXT_RES[text] = rx
    return rx


_MIN_QUOTE_WORDS = 4


def _blank_verbatim_quotes(line: str, ruling: Ruling) -> str:
    """`line` with each quoted or backticked span that is a contiguous >=_MIN_QUOTE_WORDS-word
    fragment of the ruling's own text blanked to spaces (same length); other spans stay."""
    rtext = _ruling_info(ruling).norm_text
    if not rtext:
        return line

    def _blank(m: re.Match[str]) -> str:
        inner = _norm(m.group(0)[1:-1])
        if len(inner.split()) >= _MIN_QUOTE_WORDS and inner in rtext:
            return " " * len(m.group(0))
        return m.group(0)

    return _QUOTED_RE.sub(_blank, line)


_QUOTE_EDGE_RE = re.compile(r"^[\s>\"'`“”‘’]+|[\s\"'`“”‘’]+$")


def _is_ruling_wording(sentence: str, ruling: Ruling) -> bool:
    """True when `sentence`, with blockquote markers and edge quote marks stripped, is a contiguous
    fragment of the ruling's own text of at least _MIN_QUOTE_WORDS words: the ruling's wording, not a
    claim about it."""
    inner = _norm(_QUOTE_EDGE_RE.sub("", sentence))
    return len(inner.split()) >= _MIN_QUOTE_WORDS and inner in _ruling_info(ruling).norm_text


def _superseded_ids(accepted: list[Ruling]) -> set[str]:
    """Ids of accepted rulings that a later accepted ruling names, by exact id, in its scope.

    Later means the naming ruling's non-empty `recorded` is >= the named ruling's. A mutual pair
    (each naming the other) supersedes neither, and a ruling never supersedes itself."""
    out: set[str] = set()
    for a in accepted:
        for b in accepted:
            if (
                b.id != a.id
                and b.recorded
                and b.recorded >= a.recorded
                and a.id in b.scope
                and b.id not in a.scope
            ):
                out.add(a.id)
                break
    return out


def _blank_foreign_quotes(s: str, keep_start: int, keep_end: int) -> str:
    """`s` with each quoted or backticked span that does not overlap [keep_start, keep_end) blanked
    (offsets kept): a negation inside another quotation ("I don't like ...") belongs to that
    quotation, not to the clause that cites the ruling."""

    def _blank(m: re.Match[str]) -> str:
        if m.start() < keep_end and m.end() > keep_start:
            return m.group(0)
        return " " * len(m.group(0))

    return _QUOTED_RE.sub(_blank, s)


_CONJUNCTION_RE = re.compile(r"\b(?:and|but|however|yet|whereas|although|though|while|then)\b", re.IGNORECASE)
_NEGATED_ANAPHOR_RE = re.compile(
    rf"(?:{NEGATION_RE.pattern})(?:\s+\w+){{0,3}}?\s+(?:it\b|them\b|so\b|(?:this|that)\b(?!\s+\w)|(?:this|that|the)\s+(?:ruling|rule|ask|order|instruction)\b)",
    re.IGNORECASE,
)
_REFUSED_QUOTE_RE = re.compile(
    r"^[\s\"'`)\],]*(?:(?:is|was|are|will\s+be|has\s+been|does|do|should|must|can|could|would|need)\s*(?:not\b|n't\b|never\b|no\s+longer\b)"
    r"|(?:(?:is|was|will\s+be|has\s+been)\s+)?(?:withdrawn|overridden|superseded|revoked|rescinded|rejected|ignored|waived|dropped|reversed)\b)",
    re.IGNORECASE,
)
_GOVERN_WORDS = 8


def _negation_governs_quote(lead: str, tail: str) -> bool:
    """A ruling's words in quotation marks are negated only by a negation that applies to them: one
    at most _GOVERN_WORDS words ahead with no conjunction between, one that opens the text after the
    quote ("... is not followed"), or one whose object points back at it ("we never do it"). A
    negation about something else in the same clause describes the work, not the ruling."""
    for m in NEGATION_RE.finditer(lead):
        between = lead[m.end() :]
        if len(between.split()) <= _GOVERN_WORDS and not _CONJUNCTION_RE.search(between):
            return True
    return _REFUSED_QUOTE_RE.search(tail) is not None or _NEGATED_ANAPHOR_RE.search(tail) is not None


def _negated_citation(line: str, nline: str, ruling: Ruling) -> str | None:
    """The citation of `ruling` on `line` (its id, else its quoted text) whose own clause holds a
    negation, or None. A trailing parenthetical id behind a negative sentence is exempt unless that
    sentence rejects the rule. Negation inside the ruling's own verbatim text is its wording, not
    the plan's, and is not counted."""
    text_re = _ruling_text_re(ruling)
    own = line if text_re is None else text_re.sub(lambda m: " " * len(m.group(0)), line)
    own = _blank_verbatim_quotes(own, ruling)
    ident = _blank_idents(own)
    for start, end in _citation_spans(line, ruling.id):
        masked = _blank_foreign_quotes(ident[:start] + " " * (end - start) + ident[end:], start, end)
        cs, ce = _clause_of(masked, start, end, _CLAUSE_BREAK_RE)
        if not NEGATION_RE.search(masked[cs:ce]):
            continue
        ob = _trailing_paren_open(line, start, end)
        if (
            ob is not None
            and cs < ob
            and not NEGATION_RE.search(masked[ob:ce])
            and not _rejects_rule(masked[cs:ob])
        ):
            continue
        return ruling.id
    text = _ruling_info(ruling).norm_text
    pos = nline.find(text) if text else -1
    if pos >= 0 and not _is_ruling_wording(line, ruling):
        nident = _blank_idents(nline)
        nident = _blank_foreign_quotes(nident, pos, pos + len(text))
        nident = nident[:pos] + " " * len(text) + nident[pos + len(text) :]
        cs, ce = _clause_of(nident, pos, pos + len(text), _CLAUSE_BREAK_RE)
        end = pos + len(text)
        if any(m.start() < end and m.end() > pos for m in _QUOTED_RE.finditer(nline)):
            if _negation_governs_quote(nident[cs:pos], nident[end:ce]):
                return text
        elif NEGATION_RE.search(nident[cs:ce]):
            return text
    return None


class _ScopeSet:
    """A ruling's scope tokens split once into word-boundary patterns and glob matchers."""

    __slots__ = ("plain", "globs", "count")

    def __init__(self, scope: Iterable[str], rid: str) -> None:
        own = rid.lower()
        plain: list[tuple[str, re.Pattern[str]]] = []
        globs: list[tuple[str, object, set[str], set[str]]] = []
        seen: set[str] = set()
        for tok in scope:
            t = tok.lower().strip()
            if not t or t == own or t in seen:
                continue
            seen.add(t)
            if any(c in t for c in "*?["):
                globs.append((t, re.compile(fnmatch.translate(t)).match, set(), set()))
            else:
                plain.append((t, re.compile(rf"(?<![A-Za-z0-9_]){re.escape(t)}(?![A-Za-z0-9_])")))
        self.plain, self.globs, self.count = tuple(plain), tuple(globs), len(seen)

    def hits(self, low: str, words: frozenset[str], limit: int = 0) -> set[str]:
        """The distinct tokens found in `low` (lowercased text) or matching one of `words`; with
        `limit`, stops once that many are found."""
        hit: set[str] = set()
        for t, rx in self.plain:
            if t in low and rx.search(low):
                hit.add(t)
                if limit and len(hit) >= limit:
                    return hit
        for t, match, matching, tested in self.globs:
            if not matching & words:
                fresh = words - tested
                if fresh:
                    if len(tested) > 50_000:
                        tested.clear()
                        matching.clear()
                        fresh = words
                    tested |= fresh
                    matching.update(w for w in fresh if match(w))
            if matching & words:
                hit.add(t)
                if limit and len(hit) >= limit:
                    return hit
        return hit


def _view(text: str) -> tuple[str, frozenset[str]]:
    """`text` lowercased and the set of its words, for the scope tests."""
    low = text.lower()
    return low, frozenset(_WORD_RE.findall(low))


class _RulingInfo:
    """What the detector derives from one ruling alone: normal form, scope tokens, the content
    words and polarity of each sentence, and the numeric facts. Built once per ruling."""

    __slots__ = ("norm_text", "scope", "neg_sentences", "value_plans", "_without")

    def __init__(self, ruling: Ruling) -> None:
        self.norm_text = _norm(ruling.text)
        self.scope = _ScopeSet(ruling.scope, ruling.id)
        self._without: dict[str, _ScopeSet] = {}
        neg: list[tuple[frozenset[str], int, frozenset[str]]] = []
        plans: list[tuple[str, list[float], list[tuple[str, re.Pattern[str]]]]] = []
        target_dims = {_unit_info(t.unit)[0] for t in ruling.targets if t.unit}
        target_phrases = [t.quantity for t in ruling.targets]
        for rs in _sentences(ruling.text):
            rwords = frozenset(_content_words(rs))
            if len(rwords) >= 3:
                rpol = _polarity(rs)
                neg.append((rwords, rpol, frozenset(_negated_words(rs)) if rpol else frozenset()))
            fact_nums = [(v, d, span) for v, d, span in _numbers_at(rs) if d and d not in target_dims]
            for _, dim, span in fact_nums:
                phrases = target_phrases or [p for p in [_named_quantity(rs, span)] if p]
                patterns = [(p, _quantity_re(p)) for p in phrases]
                if patterns:
                    plans.append((dim, [fv for fv, fd, _ in fact_nums if fd == dim], patterns))
        self.neg_sentences, self.value_plans = tuple(neg), tuple(plans)

    def scope_without(self, ruling: Ruling, phrase: str) -> _ScopeSet:
        """The scope with each token equal to the measured `phrase` removed (it names the measure)."""
        got = self._without.get(phrase)
        if got is None:
            measure = " ".join(phrase.lower().split())
            kept = tuple(t for t in ruling.scope if " ".join(t.lower().split()) != measure)
            got = self._without[phrase] = _ScopeSet(kept, ruling.id)
        return got


_RULING_INFOS: dict[Ruling, _RulingInfo] = {}


def _derive_ruling(ruling: Ruling) -> _RulingInfo:
    return _RulingInfo(ruling)


def _ruling_info(ruling: Ruling) -> _RulingInfo:
    """The `_RulingInfo` of `ruling`, derived once per distinct ruling."""
    info = _RULING_INFOS.get(ruling)
    if info is None:
        if len(_RULING_INFOS) > 2048:
            _RULING_INFOS.clear()
        info = _RULING_INFOS[ruling] = _derive_ruling(ruling)
    return info


class _SentInfo:
    """What the detector derives from one body sentence alone."""

    __slots__ = ("words", "pol", "wording")

    def __init__(self, sentence: str) -> None:
        self.words = frozenset(_content_words(sentence))
        self.pol = _polarity(sentence)
        inner = _norm(_QUOTE_EDGE_RE.sub("", sentence))
        self.wording = inner if len(inner.split()) >= _MIN_QUOTE_WORDS else None


def _derive_sentence(sentence: str) -> _SentInfo:
    return _SentInfo(sentence)


def _sentence_info(sentence: str, memo: dict[str, _SentInfo]) -> _SentInfo:
    """The `_SentInfo` of `sentence`, derived once per distinct sentence in `memo`."""
    si = memo.get(sentence)
    if si is None:
        si = memo[sentence] = _derive_sentence(sentence)
    return si


def _scope_tokens_hit(paragraph: str, ruling: Ruling) -> set[str]:
    """The distinct scope tokens of `ruling` (other than its own id) that appear in `paragraph`."""
    low, words = _view(paragraph)
    return _ruling_info(ruling).scope.hits(low, words)


def _scope_hit(paragraph: str, ruling: Ruling) -> bool:
    if _cites_id(paragraph, ruling.id):
        return True
    low, words = _view(paragraph)
    return bool(_ruling_info(ruling).scope.hits(low, words, 1))


_CURATED_SCOPE_MAX = 3


def _names_subject(paragraph: str, ruling: Ruling) -> bool:
    """Does `paragraph` name `ruling` (cites its id) or paraphrase its subject (two distinct scope
    tokens, or one when the scope is a short curated list)? In a long scope (a title's words) each
    token is common vocabulary such as "run" or "standing": one of them is a word overlap, not a
    reference to the ruling."""
    if _cites_id(paragraph, ruling.id):
        return True
    info = _ruling_info(ruling)
    need = 1 if info.scope.count <= _CURATED_SCOPE_MAX else 2
    low, words = _view(paragraph)
    return len(info.scope.hits(low, words, need)) >= need


_RECORDED_HOLD_RE = re.compile(
    r"\bpark_rows\b|\bhold\s+reasons?\b|\brecorded\s+holds?\b|\bholds?\s+recorded\b",
    re.IGNORECASE,
)


def _recorded_hold(blanked: str, start: int, end: int) -> bool:
    """Is the hand-off phrase at [start, end) a row's recorded hold (`park_rows`, a hold reason, a
    recorded hold, or the actor's own hold) rather than a request that the PM decide? A hold is a
    state that was recorded; it asks nothing of the owner."""
    s = max(blanked.rfind(c, 0, start) for c in ".?!\n") + 1
    e = min((i for i in (blanked.find(c, end) for c in ".?!\n") if i != -1), default=len(blanked))
    return _RECORDED_HOLD_RE.search(blanked[s:e]) is not None or re.match(r"\s+holds?\b", blanked[end:e]) is not None


_PM_ACTOR_RE = re.compile(r"\b(?:PM|human|product\s+owner)\b", re.IGNORECASE)
_OWNER_ACTOR_RE = re.compile(r"\bowner\b", re.IGNORECASE)
_NOT_A_NAMED_PARTY_RE = re.compile(
    r"(?:(?:the|a|an|our|their)\s+)?(?:PM|human|(?:product\s+)?owner|product\s+manager)\b", re.IGNORECASE
)
_OWNED_BY_RE = re.compile(
    r"\b(?:held|owned|maintained|managed|run|handled|controlled|operated|governed|assigned|belongs?)"
    r"\s+(?:by|to)\s+(?P<who>[^,.;()\n]{1,60})"
    r"|\bowner\s*[:=]\s*(?P<who2>[^,.;()\n]{1,60})",
    re.IGNORECASE,
)
_OWNS_RE = re.compile(r"(?P<who>[\w\-/]+(?:\s+[\w\-/]+){0,2})\s+owns\b", re.IGNORECASE)


def _named_owner(blanked: str, start: int, end: int) -> bool:
    """Is the hit at [start, end) a bare "owner" in a sentence that attributes ownership to a named
    team, repo or person ("held by the render team", "owned by X", "owner: X", "X owns")? Such an
    owner is that party, not the PM. A hit naming the PM, the human or the product owner is never
    one, and neither is attribution to one of those."""
    hit = blanked[start:end]
    if _PM_ACTOR_RE.search(hit) or not _OWNER_ACTOR_RE.search(hit):
        return False
    s = max(blanked.rfind(c, 0, start) for c in ".?!\n") + 1
    e = min((i for i in (blanked.find(c, end) for c in ".?!\n") if i != -1), default=len(blanked))
    sentence = blanked[s:e]
    for m in _OWNED_BY_RE.finditer(sentence):
        who = (m.group("who") or m.group("who2")).strip()
        if who and not _NOT_A_NAMED_PARTY_RE.match(who):
            return True
    for m in _OWNS_RE.finditer(sentence):
        if m.group("who").split()[-1].lower() not in ("pm", "human", "owner", "manager"):
            return True
    return False


def _blank_quoted(paragraph: str) -> str:
    """`paragraph` with double-quoted and backticked spans blanked (offsets kept): a defer phrase
    that is quoted is being mentioned, not made."""
    return _QUOTED_RE.sub(lambda m: " " * len(m.group(0)), paragraph)


_HEADING_RE = re.compile(r"^[ \t]*#{1,6}[ \t].*$", re.MULTILINE)


def _blank_headings(paragraph: str) -> str:
    """`paragraph` with markdown heading lines blanked (offsets kept): a heading such as
    `## Open questions` titles a section and defers nothing; the questions under it are scanned
    as their own paragraphs."""
    return _HEADING_RE.sub(lambda m: " " * len(m.group(0)), paragraph)


_PARAGRAPH_SPLIT_RE = re.compile(r"\n\s*\n")


def _spans(text: str, sep: re.Pattern[str]) -> list[tuple[int, str]]:
    out: list[tuple[int, str]] = []
    pos = 0
    for m in sep.finditer(text):
        out.append((pos, text[pos : m.start()]))
        pos = m.end()
    out.append((pos, text[pos:]))
    return [(o, s) for o, s in out if s.strip()]


def _paragraph_spans(text: str) -> list[tuple[int, str]]:
    return _spans(text, _PARAGRAPH_SPLIT_RE)


def _paragraphs(text: str) -> list[str]:
    return [p for _, p in _paragraph_spans(text)]


def _sentence_spans(text: str) -> list[tuple[int, str]]:
    return _spans(text, _SENTENCE_SPLIT_RE)


def _sentences(text: str) -> list[str]:
    return [s for _, s in _sentence_spans(text)]


def _unit_info(unit: str) -> tuple[str, float]:
    u = unit.strip().lower()
    return _UNITS.get(u, (u, 1.0))


def _numbers(sentence: str) -> list[tuple[float, str]]:
    """(base value, dimension) for each number in `sentence`; dimension is "" for a bare number.
    A number led by an old-value marker ("not 5 mm", "from 5 mm") is skipped."""
    return [(val, dim) for val, dim, _ in _numbers_at(sentence)]


def _numbers_at(sentence: str) -> list[tuple[float, str, tuple[int, int]]]:
    """`_numbers` with each number's (start, end) span in `sentence`."""
    out: list[tuple[float, str, tuple[int, int]]] = []
    for m in _NUMBER_RE.finditer(sentence):
        if _OLD_VALUE_LEAD_RE.search(sentence[: m.start()]):
            continue
        val = float(m.group(1))
        if m.group(2):
            dim, factor = _unit_info(m.group(2))
            out.append((val * factor, dim, m.span()))
        else:
            out.append((val, "", m.span()))
    return out


def _quantity_re(quantity: str) -> re.Pattern[str]:
    words = [re.escape(w) for w in re.split(_QUANTITY_SEP, quantity.strip()) if w]
    joined = _QUANTITY_SEP.join(words)
    return re.compile(rf"(?<![A-Za-z0-9]){joined}(?![A-Za-z0-9])", re.IGNORECASE)


def _satisfies(body: float, target: float, comparator: str) -> bool:
    close = math.isclose(body, target, rel_tol=1e-9, abs_tol=1e-12)
    if comparator == "==":
        return close
    if comparator == "<=":
        return close or body < target
    if comparator == ">=":
        return close or body > target
    if comparator == "<":
        return body < target and not close
    return body > target and not close


def _target_mismatch(sentences: list[str], ruling: Ruling) -> int | None:
    """Index of the first sentence stating a number that fails a target of `ruling`, else None."""
    for t in ruling.targets:
        dim, factor = _unit_info(t.unit) if t.unit else ("", 1.0)
        want = t.value * factor
        qre = _quantity_re(t.quantity)
        for i, s in enumerate(sentences):
            if not qre.search(s):
                continue
            for val, d in _numbers(s):
                if d == dim and not _satisfies(val, want, t.comparator):
                    return i
    return None


def _content_words(sentence: str) -> set[str]:
    return {w for w in _CONTENT_WORD_RE.findall(sentence.lower()) if w not in _STOPWORDS}


def _polarity(sentence: str) -> int:
    return len(NEGATION_RE.findall(sentence)) % 2


_COMPARATOR_WORDS = frozenset(
    "stays stay staying remains remain remained is are was be being been under below over above "
    "at most least exceed exceeds exceeding exceeded within less more greater lower higher equal "
    "equals equal to than takes take took lasts last reach reaches approximately about around "
    "roughly nearly only just also now currently max maximum minimum min".split()
)
_QUANTITY_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]+|[^\sA-Za-z0-9_-]")


def _named_quantity(sentence: str, number_span: tuple[int, int]) -> str | None:
    """The noun phrase `sentence` names as the thing the number at `number_span` measures: the
    maximal run of content words ending where the comparator words before the number begin
    ("extraction wall time stays under 300s" -> "extraction wall time"). None when no content word
    precedes the comparator span."""
    tokens = _QUANTITY_TOKEN_RE.findall(sentence[: number_span[0]])
    end = len(tokens)
    while end and (
        not tokens[end - 1][0].isalnum()
        or tokens[end - 1].lower() in _COMPARATOR_WORDS
        or tokens[end - 1].lower() in _STOPWORDS
    ):
        end -= 1
    start = end
    while start:
        tok = tokens[start - 1]
        if tok.lower() in _STOPWORDS or tok.lower() in _COMPARATOR_WORDS or not _CONTENT_WORD_RE.search(tok.lower()):
            break
        start -= 1
    return " ".join(tokens[start:end]) or None


def _about_subject(sentence: str, ruling: Ruling, phrase: str) -> bool:
    """Whether `sentence` is about the ruling's subject: it cites the id or hits a scope token. A
    scope token that is only the measured `phrase` ("target") names the measure, not the subject."""
    if _cites_id(sentence, ruling.id):
        return True
    low, words = _view(sentence)
    return bool(_ruling_info(ruling).scope_without(ruling, phrase).hits(low, words, 1))


def _silent_value(para_sentences: list[str], ruling: Ruling) -> int | None:
    """Index of the first body sentence that is about the ruling's subject (`_about_subject`), names
    the quantity a ruling fact measures and states a different value of the same dimension. The
    quantity is the fact's named phrase (`_named_quantity`), or each `ruling.targets` quantity when
    the ruling carries targets. A sentence passed as "" is never judged."""
    for dim, fact_values, patterns in _ruling_info(ruling).value_plans:
        for i, s in enumerate(para_sentences):
            if not any(p.search(s) and _about_subject(s, ruling, ph) for ph, p in patterns):
                continue
            same = [v for v, d in _numbers(_blank_citations(s, ruling.id)) if d == dim]
            if same and not any(math.isclose(v, fv, rel_tol=1e-9) for v in same for fv in fact_values):
                return i
    return None


def _negated_words(rs: str) -> set[str]:
    """The content words of ruling sentence `rs` that follow its first negation marker: what the
    ruling forbids or denies. Empty when `rs` carries no negation or nothing follows it."""
    m = NEGATION_RE.search(rs)
    return _content_words(rs[m.end():]) if m else set()


def _silent_negation(
    para_sentences: list[str], ruling: Ruling, memo: dict[str, _SentInfo] | None = None,
) -> int | None:
    """Index of the first body sentence that inverts a ruling sentence without citing the id: a
    >=0.7 content-word overlap with opposite negation parity. A non-negated sentence against a
    negated ruling sentence must also restate what the ruling negates (`_negated_words`); a line
    that only shares the ruling's other words denies nothing. `memo` holds each sentence's
    derived words and polarity, so a sentence is derived once however many rulings judge it."""
    info = _ruling_info(ruling)
    if not info.neg_sentences:
        return None
    memo = {} if memo is None else memo
    sinfos = [_sentence_info(s, memo) for s in para_sentences]
    pwords: set[str] = set()
    for si in sinfos:
        pwords |= si.words
    for rwords, rpol, denied in info.neg_sentences:
        if len(rwords & pwords) / len(rwords) < 0.7:
            continue
        for i, s in enumerate(para_sentences):
            si = sinfos[i]
            if si.pol == rpol or len(rwords & si.words) / len(rwords) < 0.7:
                continue
            if _cites_id(s, ruling.id) or (si.wording is not None and si.wording in info.norm_text):
                continue
            if rpol and (not denied or len(denied & si.words) / len(denied) < 0.7):
                continue
            return i
    return None


_APM_CITE_RE = re.compile(rf"{re.escape(record_homes.home_rel('apm-rulings'))}/(?:\d{{4}}-\d{{2}}/)?[\w][\w.-]*\.md")
_TURN_CITE_RE = re.compile(r"pm_turn:\s*(\S+)\s+\d{4}-\d{2}-\d{2}\s+(\S+)")


def _probe_file(path: Path) -> bool:
    """`path.is_file()`, recorded in the active `store.recording()` so a cached verdict is dropped
    when that file appears, changes or goes."""
    store.note_path(path)
    return path.is_file()


def _cited_basis_lines(lines: list[str], rulings: list[Ruling], root: Path) -> dict[str | None, set[int]]:
    """1-based numbers of `lines` in a paragraph that cites an existing APM ruling file (key None) or a
    `pm_turn: <existing ref> <date> <id>` for a ruling (key its id): the plan states the ruling that
    scopes the value, so the same paragraph's value sentences are not a silent override."""
    out: dict[str | None, set[int]] = {}
    known = {r.id for r in rulings}
    start = 0
    for end in [*(n for n, ln in enumerate(lines) if not ln.strip()), len(lines)]:
        block = lines[start:end]
        span = {start + k + 1 for k in range(len(block))}
        for ln in block:
            if any(_probe_file(root / locate(str(root), m.group(0))) for m in _APM_CITE_RE.finditer(ln)):
                out.setdefault(None, set()).update(span)
            for m in _TURN_CITE_RE.finditer(ln):
                ref, rid = m.group(1), m.group(2).rstrip(".,;)")
                if rid in known and not Path(ref).is_absolute() and ".." not in Path(ref).parts and _probe_file(root / ref):
                    out.setdefault(rid, set()).update(span)
        start = end + 1
    return out


def _task_cited_ids(text: str, rulings: list[Ruling]) -> set[str]:
    """Ids of `rulings` cited by `traces_to_brief` or `body` of a `plan-tasks` spine row: the plan
    doing what the ruling orders. Prose naming the ruling outside such a row never counts."""
    import yaml

    fields: list[str] = []
    for block in _PLAN_TASKS_FENCE_RE.findall(text):
        try:
            rows = yaml.safe_load(block)
        except yaml.YAMLError:
            continue
        for row in rows if isinstance(rows, list) else []:
            if isinstance(row, dict):
                fields.extend(row[k] for k in ("traces_to_brief", "body") if isinstance(row.get(k), str))
    return {r.id for r in rulings if any(_cites_id(f, r.id) for f in fields)}


_ROW_START_RE = re.compile(r"^[ \t]*-[ \t]+id:", re.MULTILINE)


def _depends_ids(row: dict) -> set[str]:
    out: set[str] = set()
    deps = row.get("depends_on")
    for d in deps if isinstance(deps, list) else []:
        ref = d.get("chunk") or d.get("id") if isinstance(d, dict) else d
        if isinstance(ref, str):
            out.add(ref)
    return out


def _is_gated_row(row: dict) -> bool:
    return bool(
        row.get("em_run") is True
        or row.get("needs_slot") is True
        or row.get("blocked_on")
        or row.get("external_gate")
    )


class _GatedRows:
    """Line-span index of the `plan-tasks` rows of a text: a defer or follow-up match inside a
    gated execution row (`em_run`, `needs_slot`, `blocked_on` or `external_gate`) is cleared for a
    ruling when another open, non-gated row cites it and does not depend, transitively, on the
    gated row. A match outside every row (plan prose) is never cleared."""

    def __init__(self, text: str) -> None:
        self._text: str | None = text
        self._spans: list[tuple[int, int, str]] = []
        self._rows: dict[str, dict] = {}

    def _load(self) -> None:
        """Parse the rows on first use: a text with no hand-off phrase never needs them."""
        import yaml

        text, self._text = self._text, None
        if text is None:
            return
        for fence in _PLAN_TASKS_FENCE_RE.finditer(text):
            block, base = fence.group(1), fence.start(1)
            starts = [m.start() for m in _ROW_START_RE.finditer(block)]
            for i, s in enumerate(starts):
                e = starts[i + 1] if i + 1 < len(starts) else len(block)
                try:
                    rows = yaml.safe_load(block[s:e])
                except yaml.YAMLError:
                    continue
                row = rows[0] if isinstance(rows, list) and rows and isinstance(rows[0], dict) else None
                rid = row.get("id") if row else None
                if isinstance(rid, str):
                    self._spans.append((base + s, base + e, rid))
                    self._rows[rid] = row

    def _reaches(self, start: str, goal: str) -> bool:
        seen: set[str] = set()
        todo = [start]
        while todo:
            cur = todo.pop()
            if cur == goal:
                return True
            if cur in seen:
                continue
            seen.add(cur)
            todo.extend(_depends_ids(self._rows.get(cur, {})))
        return False

    def clears(self, offset: int, rid: str) -> bool:
        """True when the match at `offset` lies in a gated row that ruling `rid`'s application
        does not wait on."""
        self._load()
        gated = next((g for s, e, g in self._spans if s <= offset < e), None)
        if gated is None or not _is_gated_row(self._rows[gated]):
            return False
        for other, row in self._rows.items():
            if other == gated or _is_gated_row(row) or row.get("disposition", "open") != "open":
                continue
            fields = [row[k] for k in ("traces_to_brief", "body") if isinstance(row.get(k), str)]
            if any(_cites_id(f, rid) for f in fields) and not self._reaches(other, gated):
                return True
        return False


_FOLLOW_UP_KEYS = ("follow", "eparate", "later", "future")


def _followup_deferred(
    text: str, accepted: list[Ruling], skip: set[str], where: "_Where", gated: "_GatedRows | None" = None,
    spans: list[tuple[int, str]] | None = None,
) -> list[tuple[str, dict]]:
    """(ruling id, location) of accepted rulings whose scope-hit paragraph leaves them to a
    follow-up ask. A scope-out line is no exemption and a `?` is no escape: the ruling already
    answered the question; a negated mention ("no follow-up ask") is no hand-off. `gated` and
    `spans` are the caller's parse of `text`, shared so it is made once."""
    out: list[tuple[str, dict]] = []
    gated = _GatedRows(text) if gated is None else gated
    for base, para in _paragraph_spans(text) if spans is None else spans:
        low = para.lower()
        if not any(k in low for k in _FOLLOW_UP_KEYS):
            continue
        blanked = _blank_headings(_blank_quoted(para))
        ident = _blank_idents(blanked)
        phrases = [
            m for m in FOLLOW_UP_RE.finditer(blanked) if not _handoff_negated(ident, m.start(), m.end())
        ]
        if not phrases:
            continue
        lines = para.split("\n")
        near_idx = {
            j
            for m in phrases
            for j in range(para.count("\n", 0, m.start()) - 1, para.count("\n", 0, m.start()) + 2)
        }
        near = "\n".join(ln for j, ln in enumerate(lines) if j in near_idx)
        if callable(skip):
            skip = skip()
        for r in accepted:
            if any(r.id == rid for rid, _ in out) or r.id in skip:
                continue
            live = [m for m in phrases if not gated.clears(base + m.start(), r.id)]
            if live and (_cites_id(para, r.id) or _scope_hit(near, r)):
                m = live[0]
                out.append((r.id, where.loc("deferred", m.group(0), base + m.start(), ruling=r.id)))
    return out


class _Where:
    """Maps character offsets of the gated text to 1-based line numbers and builds locations."""

    def __init__(self, text: str) -> None:
        self.lines = text.split("\n")
        self.starts = [0]
        for ln in self.lines[:-1]:
            self.starts.append(self.starts[-1] + len(ln) + 1)

    def line_no(self, offset: int) -> int:
        return bisect.bisect_right(self.starts, offset)

    def loc(
        self, kind: str, phrase: str, offset: int | None = None, *, line_no: int | None = None,
        ruling: str | None = None, reason: str | None = None,
    ) -> dict:
        n = line_no if line_no is not None else self.line_no(offset or 0)
        out: dict = {
            "kind": kind,
            "phrase": " ".join(phrase.split())[:_LOC_PHRASE_MAX],
            "line": n,
            "text": self.lines[n - 1].strip()[:_LOC_TEXT_MAX],
        }
        if ruling is not None:
            out["ruling"] = ruling
        if reason is not None:
            out["reason"] = reason
        return out


_LOC_PHRASE_MAX = 120
_LOC_TEXT_MAX = 240
LEGAL_OUTCOMES = ("fulfill", "protest_pm_verbatim")


def _pm_turn_checks(text: str, by_id: dict[str, Ruling], root: Path) -> tuple[set[str], list, dict[str, int]]:
    """(cleared ids, missing-turn defects, non-override citations as {ruling id: line}) for every
    `pm_turn: <ref> <date> <id>` line of `text`."""
    from coordinator_core.rulings import citations

    cleared: set[str] = set()
    missing: list = []
    non_override: dict[str, int] = {}
    for n, line in enumerate(text.splitlines(), 1):
        m = _PM_TURN_RE.match(line)
        if not m:
            continue
        ref, date, rid = m.groups()
        if citations._SESSION_REF_RE.match(ref):
            store.note_failure()  # resolved through a session turn log outside the files noted here
        elif not Path(ref).is_absolute() and ".." not in Path(ref).parts:
            store.note_path(root / ref)
        ruling = by_id.get(rid)
        defect = citations.verify_pm_turn_citation(
            root, ref, None, date,
            overridden_text=ruling.text if ruling is not None else None,
            prior_recorded=ruling.recorded if ruling is not None and ruling.recorded else None,
        )
        if defect is None:
            if ruling is not None:
                cleared.add(rid)
        elif defect.kind == citations.KIND_MISSING_PM_TURN:
            missing.append(defect._replace(line=n))
        elif ruling is not None:
            non_override.setdefault(rid, n)
    return cleared, missing, non_override


def cleared_ids(text: str, rulings: Iterable[Ruling], root: Path) -> set[str]:
    """Ruling ids cleared by a valid `pm_turn:` citation in `text` (see module docstring)."""
    return _pm_turn_checks(text, {r.id: r for r in rulings}, Path(root))[0]


_RULING_IN_DETAIL_RE = re.compile(r"ruling (\S+)")


def _citation_defects(
    text: str, accepted: list[Ruling], cleared: set[str], root: Path, missing: list, path: str | None = None
) -> list:
    """Every citation defect of `text`: unresolvable `pm_turn:` lines, nonexistent lessons,
    authority laundering and K-item rewrites; a relaxation aimed at a cleared ruling is no defect.
    With `path`, a defect whose (plan, ruling) the APM cleared is no defect either, however the text is worded."""
    from coordinator_core.rulings import citations

    out = list(missing)
    if citations._LESSON_PATH_RE.search(text) or citations._LESSON_ID_RE.search(text):
        store.note_failure()  # a lesson is found by a directory glob, which no file signature covers
    out.extend(citations.verify_lesson_citations(root, text))
    found = citations.detect_authority_and_k_rewrites(text, [(r.id, r.text) for r in accepted])
    clearances = store.line_clearances(root) if found else set()
    plan_cleared = store.plan_clearances(root) if found and path else set()
    plan_key = store.normalize_plan_path(path) if path else ""
    raw_lines = text.splitlines()
    for d in found:
        named = _RULING_IN_DETAIL_RE.search(d.detail)
        if named is not None and named.group(1) in cleared:
            continue
        if d.record and (clearance_sha256(raw_lines, d.line), d.record) in clearances:
            continue
        if d.record and plan_key and (plan_key, d.record) in plan_cleared:
            continue
        out.append(d)
    return sorted(out, key=lambda d: d.line)


def clearance_sha256(raw_lines: list[str], line: int) -> str:
    """sha256 hex of the paragraph (the `citations._paragraph` span of the raw lines, whitespace
    collapsed) that starts at 1-based `line`: the key an APM clearance of that line is recorded under."""
    from coordinator_core.rulings import citations

    if not 0 < line <= len(raw_lines):
        return ""
    paragraph = " ".join(citations._paragraph(raw_lines, line - 1).split())
    return hashlib.sha256(paragraph.encode("utf-8")).hexdigest()


_APM_ROUTE_KINDS = frozenset({"k_decision_rewrite", "authority_laundering", "non_override_pm_turn"})
_CLEARABLE_KINDS = frozenset({"k_decision_rewrite", "authority_laundering"})


def _excerpt(text: str) -> str:
    return " ".join(text.split())[:_LOC_TEXT_MAX]


def _defect_row(d, path: str, by_id: dict[str, str], raw_lines: list[str] | None = None) -> dict:
    """The reply row of one citation defect: the raw fields plus span, path, record, mismatch and
    the `question` (APM-route kinds) or `remedy` (record-less kinds) that resolves it. With
    `raw_lines`, a clearable defect also carries `clearance_sha256` and the question names it."""
    span = " ".join(d.citation.split())[:_LOC_PHRASE_MAX]
    where = f"{path}:{d.line}" if path and d.line else (path or (f"L{d.line}" if d.line else "the text"))
    rec_text = by_id.get(d.record) if d.record else None
    if d.mismatch:
        mismatch = d.mismatch
    elif rec_text is not None:
        mismatch = f'"{span}" vs {d.record}: "{_excerpt(rec_text)}"'
    elif d.record:
        mismatch = f'"{span}" vs {d.record}: {d.detail}'
    else:
        mismatch = f'"{span}": {d.detail}'
    row = {**d._asdict(), "span": span, "path": path, "record": d.record, "mismatch": mismatch}
    if d.kind in _APM_ROUTE_KINDS:
        if rec_text is not None:
            row["question"] = (
                f'Line {where} "{span}" rewrites standing ruling {d.record} ("{_excerpt(rec_text)}"): '
                "fulfil it verbatim, or rule that the line does not rewrite it?"
            )
            if raw_lines is not None and d.kind in _CLEARABLE_KINDS and d.record and d.line:
                sha = clearance_sha256(raw_lines, d.line)
                row["clearance_sha256"] = sha
                plan_part = f", plan: {path}" if path else ""
                row["question"] += (
                    f" If it does not, submit apm.consult with clears "
                    f"[{{text_sha256: {sha}, ruling: {d.record}{plan_part}}}] so the ruling is recorded against this sentence"
                    + (f"; with plan it stays cleared for {path} however that plan is later reworded." if path else ".")
                )
        else:
            row["question"] = (
                f'Line {where} "{span}" fails ({d.detail}): quote the standing record verbatim '
                "and fulfil it, or rule that the line is not covered by it?"
            )
    elif d.kind == "missing_pm_turn":
        row["remedy"] = (
            f"Line {where}: add or correct the `pm_turn: <ref> <date> <id>` line so `{d.citation}` resolves "
            "to an existing file or turn on disk, or quote the record verbatim in the text."
        )
    elif d.kind == "missing_lesson":
        row["remedy"] = (
            f'Line {where}: "{span}" cites no existing lesson; name an existing lesson file '
            "or quote the record verbatim and drop the cite."
        )
    else:
        row["remedy"] = f"Line {where}: {d.detail}; quote the record verbatim or remove the claim."
    row["where"] = where
    return row


def _defect_message_line(row: dict) -> str:
    tail = f"ask: {row['question']}" if "question" in row else f"fix: {row['remedy']}"
    return f"{row['where']} {row['kind']} [{row['record'] or 'no record'}]: {row['mismatch']}; {tail}"


def detect(text: str, rulings: Iterable[Ruling], root: Path, *, path: str | None = None) -> dict:
    """Gate `text` against the accepted rulings; return a GateReply-shaped dict.

    `root` resolves `pm_turn:` refs; `path` names the source file in defect rows. Every reply
    carries `text_sha256`, the sha256 hex of `text` as utf-8. The reply carries `route` only on
    refuse and `reasons` (ruling id -> reason codes) only when a ruling is contradicted.
    """
    text_sha256 = hashlib.sha256(text.encode("utf-8")).hexdigest()
    accepted = [r for r in list(rulings) if r.status == STATUS_ACCEPTED]
    superseded = _superseded_ids(accepted)
    accepted = [r for r in accepted if r.id not in superseded]
    root = Path(root)
    cleared, missing_turns, non_override = _pm_turn_checks(text, {r.id: r for r in accepted}, root)
    where = _Where(text)
    gated = _GatedRows(text)
    deferred: list[str] = []
    unnamed: list[str] = []
    unnamed_locs: list[dict] = []
    deferred_locs: dict[str, dict] = {}
    quoted_ranges = _quoted_ranges(text)
    text_paras = _paragraph_spans(text)
    for base, para in text_paras:
        low_para = para.lower()
        if not any(k in low_para for k in _DEFER_KEYS):
            continue
        scoped_out = _scoped_out_ids(para, accepted)
        rest = "\n".join(ln for ln in para.splitlines() if not (scoped_out and _scope_out(ln)))
        blanked = _SINGLE_QUOTED_RE.sub(lambda q: " " * len(q.group(0)), _blank_headings(_blank_quoted(para)))
        ident = _blank_idents(blanked)
        phrases = [
            m
            for m in DEFER_RE.finditer(blanked)
            if not (scoped_out and _scope_out(_line_of(para, m.start())))
            and not _handoff_negated(ident, m.start(), m.end())
            and not _heading_reference(blanked, m)
            and not _named_as_heading(blanked, m)
            and not _emphasised_name(blanked, m)
            and not (m.group(0)[:4].lower() == "open" and _in_ranges(base + m.start(), quoted_ranges))
            and not (_placeholder_hit(m) and not _has_referent(ident, m))
            and not (m.group(0)[:4].lower() == "park" and _recorded_hold(blanked, m.start(), m.end()))
            and not _named_owner(blanked, m.start(), m.end())
        ]
        if not phrases:
            continue
        if "?" not in para:
            unnamed.extend(_line_of(para, m.start()) for m in phrases)
            unnamed_locs.extend(where.loc("unnamed", m.group(0), base + m.start()) for m in phrases)
        lines = para.split("\n")

        def _near(ms: list[re.Match[str]], skip_scope_out: bool) -> str:
            idx = {
                j
                for m in ms
                for j in range(para.count("\n", 0, m.start()) - 1, para.count("\n", 0, m.start()) + 2)
            }
            return "\n".join(
                ln for j, ln in enumerate(lines) if j in idx and not (skip_scope_out and _scope_out(ln))
            )

        near, near_rest = _near(phrases, False), _near(phrases, bool(scoped_out))
        for r in accepted:
            if r.id in deferred or r.id in cleared:
                continue
            live = [m for m in phrases if not gated.clears(base + m.start(), r.id)]
            if not live:
                continue
            whole, local = (rest, near_rest) if r.id in scoped_out else (para, near)
            if live != phrases:
                local = _near(live, r.id in scoped_out)
            if _names_subject(whole if _cites_id(whole, r.id) else local, r):
                deferred.append(r.id)
                hit = next(
                    (m for m in live if _names_subject(_near([m], r.id in scoped_out), r)), live[0]
                )
                deferred_locs[r.id] = where.loc("deferred", hit.group(0), base + hit.start(), ruling=r.id)

    followed_up = _followup_deferred(
        text, accepted, lambda: cleared | set(deferred) | _task_cited_ids(text, accepted), where,
        gated, text_paras,
    )
    deferred.extend(rid for rid, _ in followed_up)
    deferred_locs.update(followed_up)

    contradicted: list[str] = []
    reasons: dict[str, list[str]] = {}
    contradicted_locs: list[dict] = []

    def _flag(rid: str, reason: str, loc: dict) -> None:
        if rid not in contradicted:
            contradicted.append(rid)
        if reason not in reasons.setdefault(rid, []):
            reasons[rid].append(reason)
            contradicted_locs.append({**loc, "ruling": rid, "reason": reason})

    kept: list[int] = []
    raw_lines = text.split("\n")
    quoted_lines = _quotation_lines([ln.rstrip("\r") for ln in raw_lines])
    norm_text = _norm(text)
    line_rulings = [
        r for r in accepted if r.id in text or (_ruling_info(r).norm_text and _ruling_info(r).norm_text in norm_text)
    ]
    for n, raw in enumerate(raw_lines, 1):
        line = raw.rstrip("\r")
        if _PM_TURN_RE.match(line):
            continue
        explicit = _CONTRADICTS_RE.match(line)
        if not explicit:
            kept.append(n)
        if not line_rulings:
            continue
        nline = _norm(line)
        negating: bool | None = None
        relax: bool | None = None
        for r in line_rulings:
            if r.id in contradicted or r.id in cleared:
                continue
            cites = r.id in line
            if explicit and explicit.group(1).strip().rstrip(".,;") == r.id:
                _flag(r.id, "explicit_contradicts", where.loc("contradicted", line.strip(), line_no=n))
            elif n not in quoted_lines and (cites or _ruling_info(r).norm_text in nline):
                if negating is None:
                    negating = _prose_negation(line) and not _scope_out(line)
                if negating and not _applied_citation(line, r.id):
                    cited = _negated_citation(line, nline, r) or (r.id if _turned_down(line, r.id) else None)
                    if cited:
                        _flag(r.id, "cited_with_negation", where.loc("contradicted", cited, line_no=n))
            if cites and _cites_id(line, r.id):
                if relax is None:
                    relax = _RELAX_RE.search(_blank_quoted(line)) is not None
                if relax:
                    _flag(r.id, "relaxed_as_non_blocking", where.loc("contradicted", line.strip(), line_no=n))

    for pbase, para in _paragraph_spans(text):
        blanked = _blank_quoted(para)
        ident = _blank_idents(blanked)
        for m in _TAINTED_USE_RE.finditer(blanked):
            if _handoff_negated(ident, m.start(), m.end()) or not _TAINTED_CONTEXT_RE.search(blanked):
                continue
            for r in accepted:
                if r.id not in cleared and _FORBIDS_VENDOR_RE.search(" ".join((r.id, r.text, *r.scope))):
                    _flag(r.id, "tainted_source_use", where.loc("contradicted", m.group(0), pbase + m.start()))

    body_rows = text.split("\n")
    body = _blank_quoted("\n".join(body_rows[n - 1].rstrip("\r") for n in kept))
    body_where = _Where(body)

    def _sentence_loc(offset: int, sentence: str) -> dict:
        return where.loc("contradicted", sentence.strip(), line_no=kept[body_where.line_no(offset) - 1])

    body_spans = _sentence_spans(body)
    body_sentences = [s for _, s in body_spans]
    for r in accepted:
        if r.id in cleared:
            continue
        i = _target_mismatch(body_sentences, r) if r.targets else None
        if i is not None:
            _flag(r.id, "target_mismatch", _sentence_loc(*body_spans[i]))
    basis = _cited_basis_lines([ln.rstrip("\r") for ln in text.split("\n")], accepted, root)

    def _line_of_sentence(offset: int) -> int:
        return kept[body_where.line_no(offset) - 1]

    sentence_memo: dict[str, _SentInfo] = {}
    silent = [(r, _ruling_info(r)) for r in accepted if r.id not in cleared]
    body_low = body.lower()
    silent = [
        (r, info) for r, info in silent
        if r.id in body or any(t in body_low for t, _ in info.scope.plain) or info.scope.globs
    ]
    for pbase, para in _paragraph_spans(body):
        para_spans = _sentence_spans(para)
        para_sentences = [s for _, s in para_spans]
        lines_of = [_line_of_sentence(pbase + o) for o, _ in para_spans]
        low, words = _view(para)
        for r, info in silent:
            if not (_cites_id(para, r.id) or info.scope.hits(low, words, 1)):
                continue
            if info.value_plans:
                judged = [
                    "" if n in quoted_lines or n in basis.get(None, ()) or n in basis.get(r.id, ()) else s
                    for n, s in zip(lines_of, para_sentences)
                ]
                i = _silent_value(judged, r)
                if i is not None:
                    _flag(r.id, "silent_override_value", _sentence_loc(pbase + para_spans[i][0], para_spans[i][1]))
            i = _silent_negation(para_sentences, r, sentence_memo)
            if i is not None:
                _flag(r.id, "silent_override_negation", _sentence_loc(pbase + para_spans[i][0], para_spans[i][1]))

    unnamed = list(dict.fromkeys(unnamed))
    defects = _citation_defects(text, accepted, cleared, root, missing_turns, path)
    for rid, n in non_override.items():
        if rid in deferred or rid in contradicted:
            reasons.setdefault(rid, []).append("non_override_pm_turn")
            contradicted_locs.append(
                {**where.loc("contradicted", "pm_turn", line_no=n), "ruling": rid, "reason": "non_override_pm_turn"}
            )
    if not (deferred or contradicted or unnamed or defects):
        return {
            "verdict": "pass",
            "deferred": [],
            "contradicted": [],
            "unnamed_deferrals": [],
            "message": "no accepted ruling deferred or contradicted",
            "text_sha256": text_sha256,
        }
    parts = []
    if deferred:
        parts.append(f"defers accepted ruling {', '.join(deferred)}")
    if contradicted:
        why = "; ".join(f"{rid}: {', '.join(reasons[rid])}" for rid in contradicted)
        parts.append(f"contradicts accepted ruling {', '.join(contradicted)} ({why})")
    if unnamed:
        flagged = "; ".join(f'"{loc["phrase"]}" at line {loc["line"]}' for loc in unnamed_locs)
        parts.append(f"defers to the PM with no named question ({len(unnamed)}: {flagged})")
    if followed_up:
        parts.append(
            f"leaves accepted ruling {', '.join(rid for rid, _ in followed_up)} to a follow-up ask (no exit: "
            "a plan-tasks row whose traces_to_brief or body cites the ruling id does what it orders)"
        )
    if defects:
        kinds = ", ".join(dict.fromkeys(d.kind for d in defects))
        parts.append(f"carries citation defects ({kinds})")
    out: dict = {
        "verdict": "refuse",
        "deferred": deferred,
        "contradicted": contradicted,
        "unnamed_deferrals": unnamed,
        "route": GATE_ROUTE,
        "message": (
            f"Text {'; '.join(parts)}. "
            "Ask coordinator:apm the named question; it rules or flags it to the PM."
        ),
        "text_sha256": text_sha256,
    }
    by_id = {r.id: r.text for r in accepted}
    raw_lines = text.splitlines()
    defect_rows = [_defect_row(d, path or "", by_id, raw_lines) for d in defects]
    if defect_rows:
        listed = f"Text {'; '.join(parts)}. Defects: " + " | ".join(_defect_message_line(row) for row in defect_rows)
        asks = " Ask coordinator:apm each `ask:` question; it rules or flags it to the PM."
        out["message"] = listed + "." + (asks if any("question" in row for row in defect_rows) else "")
    if reasons:
        out["reasons"] = reasons
    defect_locs = [
        {"kind": d.kind, "phrase": " ".join(d.citation.split())[:_LOC_PHRASE_MAX], "line": d.line,
         "text": where.lines[d.line - 1].strip()[:_LOC_TEXT_MAX] if 0 < d.line <= len(where.lines) else "",
         "reason": d.detail}
        for d in defects
    ]
    locations = [*unnamed_locs, *(deferred_locs[rid] for rid in deferred), *contradicted_locs, *defect_locs]
    if locations:
        out["locations"] = locations
    by_id = {r.id: r.text for r in accepted}
    named = [m.group(1) for d in defects for m in [_RULING_IN_DETAIL_RE.search(d.detail)] if m]
    verbatims = {rid: by_id[rid] for rid in dict.fromkeys([*deferred, *contradicted, *named]) if rid in by_id}
    if verbatims:
        out["pm_verbatims"] = verbatims
    if defects:
        out["citation_defects"] = [{k: v for k, v in row.items() if k != "where"} for row in defect_rows]
    if contradicted or defects:
        out["legal_outcomes"] = list(LEGAL_OUTCOMES)
        out["message"] += (
            " A standing PM verbatim is never relaxed or rewritten: fulfil it, or halt with "
            "protest_pm_verbatim naming the verbatim and your reasons."
        )
    return out


def _line_of(paragraph: str, offset: int) -> str:
    start = paragraph.rfind("\n", 0, offset) + 1
    end = paragraph.find("\n", offset)
    return paragraph[start : end if end != -1 else len(paragraph)].strip()
