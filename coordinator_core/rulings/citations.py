"""
coordinator_core.rulings.citations -- on-disk verification of PM-turn and lesson citations, and
the refusal predicates for authority laundering and EM-drafted decision items.

Purpose: every stage gate that reads a plan, sizing, research doc or brief asks the same
four questions of its text: does each cited PM turn exist on disk, does an overriding turn
really override, does each cited lesson exist, and does the text launder authority or
rewrite a standing PM verbatim into a ``K<n>`` item. This leaf answers them.

Leaf invariant: stdlib plus a lazy YAML import. Zero subprocess spawns. Session-turn refs
lazily import ``baton_pm_turns`` for its log paths. A containment failure, an unreadable
file or a malformed record is a defect, never an exception.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import NamedTuple, Optional, Sequence, Union
from coordinator_core.session import record_homes

KIND_MISSING_PM_TURN = "missing_pm_turn"
KIND_NON_OVERRIDE_PM_TURN = "non_override_pm_turn"
KIND_MISSING_LESSON = "missing_lesson"
KIND_AUTHORITY_LAUNDERING = "authority_laundering"
KIND_K_DECISION_REWRITE = "k_decision_rewrite"

#: Halt kind of the one non-fulfil exit open to an agent facing a PM verbatim it judges unworkable.
PM_VERBATIM_PROTEST_HALT = "pm_verbatim_protest"


class CitationDefect(NamedTuple):
    """One refusal: ``kind`` is a ``KIND_*`` value, ``citation`` the text cited, ``line`` the
    1-based line in the scanned text (0 when the citation carries none), ``detail`` the reason,
    ``record`` the ruling id or cited ref the defect is judged against (None when none exists),
    ``mismatch`` an optional precomputed statement of what differs from the record."""

    kind: str
    citation: str
    line: int
    detail: str
    record: Optional[str] = None
    mismatch: str = ""


_SESSION_REF_RE = re.compile(r"^session:([A-Za-z0-9._-]+)#turn:(\d+)$")
_TURN_SPEC_RE = re.compile(r"^\s*(?:turn\s*)?([TR]?)(\d+)\s*$", re.IGNORECASE)
_OVERRIDE_RE = re.compile(
    r"\b(?:overrides?|supersedes?|replaces?|rescinds?|withdraws?)\b"
    r"|ignore my earlier|change my verbatim|new ruling",
    re.IGNORECASE,
)
_NEGATION_RE = re.compile(r"\b(?:not|never|no|can'?t|cannot|won'?t|don'?t)\b[^.\n]{0,25}$", re.IGNORECASE)
_TOKEN_RE = re.compile(r"[a-z][a-z0-9_-]{3,}")
_STOPWORDS = frozenset(
    "this that with from have been were will would should could shall must also into than then "
    "them they their there these those what when where which while your about after before "
    "only just more most some such very because being does done each other over under same "
    "make made need needs agent agents plan plans".split()
)
_BLOCK_MAX_CHARS = 2000
_FENCE_RE = re.compile(r"^\s*(?:```|~~~)")
_INLINE_CODE_RE = re.compile(r"`[^`\n]*`")
_QUOTED_RE = re.compile(r'"[^"\n]*"|“[^”\n]*”')
_ESCAPED_QUOTED_RE = re.compile(r'\\"[^\n]*?\\"')
_DEFECT_NAMING_RE = re.compile(
    r"\b(?:refus\w*|halts?|reject\w*|never|forbid\w*|must\s+not|do\s+not|blocks?)\b", re.IGNORECASE
)
_AUTH_FIELD_RE = re.compile(
    r"""^\s*(?:-\s*)?(?:execution_authorized_by|source)\s*:\s*["']?engine-size-rule["']?\s*(?:#.*)?$"""
)
_ENGINE_SIZE_RULE_RE = re.compile(r"engine-size-rule", re.IGNORECASE)
_NOT_BLOCKER_RE = re.compile(r"\bnot\s+a\s+blocker\b|\bnon-?blocking\b", re.IGNORECASE)
_TECHNICAL_NONBLOCKING_RE = re.compile(
    r"\bnon-?blocking(?:ly)?\s+(?:(?:exclusive|shared|advisory|flock|fcntl|file)\s+)*"
    r"(?:lock\w*|attempts?|acquir\w*|reads?|writes?|sockets?|calls?|i/o|io|mode|polls?|sends?|recv|connects?|opens?|flock)\b"
    r"|\b(?:acquir\w*|lock\w*|attempt\w*|reads?|writes?|opens?|calls?|polls?)\s+(?:it\s+|them\s+|the\s+\w+\s+)?non-?blocking(?:ly)?\b",
    re.IGNORECASE,
)
_FLAG_NOT_ABORT_RE = re.compile(
    r"\bnon-?blocking\s+(?:flag|flags|flagging)\b"
    r"|\bflag(?:s|ged|ging)?\b[^.;\n]{0,40}?\b(?:never|not|rather\s+than|instead\s+of|without|and\s+(?:does\s+not|doesn't|do\s+not|don't))\s+"
    r"(?:to\s+)?abort(?:s|ed|ing)?\b",
    re.IGNORECASE,
)
_K_ITEM_RE = re.compile(r"^\s*(?:[-*]\s*)?\*{0,2}K\d+\b")
_K_ASK_TOKENS = ("ask", "the", "PM", "to", "confirm")
_K_OTHER_RE = re.compile(
    r"^\s*decision_items\s*:|" + " ".join(_K_ASK_TOKENS) + r"|\bre-?confirm(?!s\b|ed\b|ing\b|ation)", re.IGNORECASE
)
_PARAGRAPH_MAX_LINES = 12
#: ``re-confirm <identifier> in <path>.h``: an engineering check of a symbol in a header, not an ask of the PM.
_HEADER_RECONFIRM_RE = re.compile(
    r"\bre-?confirm\s+(?:the\s+)?`?[A-Za-z_]\w*(?:::\w+)*(?:\(\))?`?\s+in\s+`?[\w./\\-]*\.(?:h|hpp|hh|inl)\b`?",
    re.IGNORECASE,
)
#: A double-quoted span opened on one line and closed on a later line of the same paragraph (single-line pairs are already blanked).
_SPLIT_QUOTED_RE = re.compile(r'"[^"\n]*\n[^"\n]*(?:\n[^"\n]*){0,2}"|“[^”\n]*\n[^”\n]*(?:\n[^”\n]*){0,2}”')
#: Words too common in plan prose to show that a paragraph is about a particular ruling.
_GENERIC_TOKENS = frozenset(
    "records record recorded tests writes written update updated updates asserted asserts assert "
    "existing exists returns return nothing check checks checked files paths changes change changed "
    "leaves using uses added adds adding stays still keeps output outputs input inputs value values "
    "reads runs running called calls makes making failed fails outcome outcomes result results passed".split()
)

_LESSON_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9._/-])"
    r"((?:(?:state|archive)/)?lessons(?:-archived|-outbox)?(?:/[A-Za-z0-9._-]+)*/[A-Za-z0-9._-]+\.(?:ya?ml|md))"
)
_LESSON_ID_RE = re.compile(
    r"""^\s*(?:[-*]\s*)?(?:lesson_id|lesson)\s*:\s*["']?"""
    r"""(\d{4}-\d{2}-\d{2}-[A-Za-z0-9._-]+|LSN-[A-Za-z0-9._-]+)""",
    re.IGNORECASE | re.MULTILINE,
)
_LESSON_ROOTS = (record_homes.home_rel("lessons"), "state/lessons-outbox", "archive/lessons", "archive/lessons-archived")


def _contained(root: Path, rel: str) -> Optional[Path]:
    """``root / rel`` when ``rel`` is repo-relative, free of ``..`` and resolves inside ``root``."""
    p = Path(rel)
    if not rel or p.is_absolute() or ".." in p.parts:
        return None
    try:
        full = (root / p).resolve()
        full.relative_to(root.resolve())
    except (OSError, ValueError):
        return None
    return full


def _read(path: Path) -> Optional[str]:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


#: Head of the unquoted line a shortened requirements view leaves: `Full text: <repo-relative file> <id>[, <id>]`.
FULL_TEXT_PREFIX = "Full text: "
_FULL_TEXT_RE = re.compile(r"^Full text: (\S+) ([A-Z]\d+(?:, [A-Z]\d+)*)[ \t]*$")
_ROW_SPEC_RE = re.compile(r"^[RNQW]\d+$")
_SHELL_SIZING_RE = re.compile(r"^- sizing: (\S+)[ \t]*$", re.MULTILINE)


def full_text_pointers(text: str) -> list[tuple[str, list[str]]]:
    """``(file, ids)`` of each ``Full text:`` line in a requirements view, in order; quoted lines never match."""
    found = (_FULL_TEXT_RE.match(line) for line in text.splitlines())
    return [(m.group(1), m.group(2).split(", ")) for m in found if m]


def read_full_text(root: Path, rel: str, item_id: str) -> Optional[str]:
    """The whole text of ``item_id`` in the file a ``Full text:`` line names (a run's ``notes.jsonl`` or
    ``revisions.jsonl``, or a sizing, live or archived); None when unreadable or absent."""
    root = Path(root)
    path = _contained(root, rel)
    if path is None:
        return None
    if path.name == "notes.jsonl":
        from coordinator_core.ops.dispatch_emit import run_notes

        return next((e["note"] for e in run_notes.entries(path, "") if e["id"] == item_id), None)
    if path.name == "revisions.jsonl":
        texts = []
        for line in (_read(path) or "").splitlines():
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if isinstance(entry, dict) and isinstance(entry.get("text"), str) and entry["text"].strip():
                texts.append(entry["text"].strip())
        n = int(item_id[1:]) if item_id[:1] == "Q" else 0
        return texts[n - 1] if 0 < n <= len(texts) else None
    if not path.is_file():
        from coordinator_core.ops._sizing_citation import resolve_sizing_citation

        path = resolve_sizing_citation(root, rel)
        if path is None:
            return None
    text = _read(path)
    return None if text is None else _structured_turn(path, text, item_id)


def expand_full_text(root: Path, text: str) -> str:
    """``text`` with each shortened item's cut quote replaced by its whole quoted text. A cut line is
    dropped even when the whole text is unreadable, so nothing is ever matched against part of it."""
    out: list[str] = []
    for line in text.splitlines():
        m = _FULL_TEXT_RE.match(line)
        if not m:
            out.append(line)
            continue
        while out and out[-1].startswith(">"):
            out.pop()
        blocks = []
        for item_id in m.group(2).split(", "):
            whole = read_full_text(root, m.group(1), item_id)
            if whole is not None:
                blocks.append("\n".join(f"> {part}" if part else ">" for part in whole.splitlines()))
        out.append("\n\n".join(blocks) if blocks else line)
    return "\n".join(out)


def _turn_from_jsonl(path: Path, n: int) -> Optional[str]:
    text = _read(path)
    if text is None:
        return None
    for line in text.splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict) and rec.get("turn") == n and isinstance(rec.get("prompt"), str):
            return rec["prompt"]
    return None


def _block_after(text: str, marker: re.Pattern) -> Optional[str]:
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if marker.search(line):
            block = [line]
            for nxt in lines[i + 1:]:
                if not nxt.strip():
                    break
                block.append(nxt)
            return "\n".join(block)[:_BLOCK_MAX_CHARS]
    return None


def _structured_turn(path: Path, text: str, spec: str) -> Optional[str]:
    if path.suffix not in (".yaml", ".yml"):
        return None
    try:
        import yaml

        data = yaml.safe_load(text)
    except Exception:  # noqa: BLE001 - any parse failure falls through to the textual search
        return None
    if not isinstance(data, dict):
        return None
    register = data.get("requirement_register")
    rows = register.get("rows") if isinstance(register, dict) else None
    for row in rows if isinstance(rows, list) else ():
        if isinstance(row, dict) and str(row.get("id", "")).upper() == spec.upper():
            body = row.get("source_text")
            if isinstance(body, str):
                return body
    verbatims = data.get("pm_verbatims")
    for entry in verbatims if isinstance(verbatims, list) else ():
        if isinstance(entry, dict) and str(entry.get("id", "")).upper() == spec.upper():
            body = entry.get("text") or entry.get("source_text")
            if isinstance(body, str):
                return body
    return None


def _resolve_turn_text(root: Path, ref: str, turn_spec: Union[str, int, None], session_id: Optional[str]) -> Optional[str]:
    m = _SESSION_REF_RE.match(ref or "")
    if m:
        from coordinator_core.ops import baton_pm_turns

        sid, n = m.group(1), int(m.group(2))
        for finder in (baton_pm_turns.log_path, baton_pm_turns.archived_log_path):
            try:
                path = finder(sid, str(root))
            except Exception:  # noqa: BLE001 - an unresolvable hub is a missing turn
                path = None
            if path is not None:
                found = _turn_from_jsonl(path, n)
                if found is not None:
                    return found
        return None
    path = _contained(root, ref)
    if path is None or not path.is_file():
        return None
    spec = None if turn_spec is None else str(turn_spec).strip()
    if path.name == "pm_turns.jsonl":
        sm = _TURN_SPEC_RE.match(spec or "")
        return _turn_from_jsonl(path, int(sm.group(2))) if sm else None
    text = _read(path)
    if text is None:
        return None
    if path.name == "requirements.md":
        from coordinator_core.distill.run_shell import is_shell

        if is_shell(text):
            if not spec:
                return text
            named = _SHELL_SIZING_RE.search(text)
            if named is None or not named.group(1).endswith((".yaml", ".yml")):
                return None
            row = _TURN_SPEC_RE.match(spec)
            row_id = f"{row.group(1) or 'R'}{row.group(2)}".upper() if row else spec.upper()
            return read_full_text(root, named.group(1), row_id)
        if not spec:
            return expand_full_text(root, text)
        if _ROW_SPEC_RE.match(spec.upper()):
            for rel, ids in full_text_pointers(text):
                if spec.upper() in ids:
                    return read_full_text(root, rel, spec.upper())
    if not spec:
        return text
    sm = _TURN_SPEC_RE.match(spec)
    if not sm:
        marker = re.compile(r"\b" + re.escape(spec) + r"\b", re.IGNORECASE)
        return _block_after(text, marker)
    prefix, num = sm.group(1).upper(), sm.group(2)
    if prefix:
        structured = _structured_turn(path, text, f"{prefix}{num}")
        if structured is not None:
            return structured
        marker = re.compile(rf"\b{prefix}{num}\b", re.IGNORECASE)
    else:
        marker = re.compile(rf"\b(?:turn\s*{num}|T{num})\b", re.IGNORECASE)
    return _block_after(text, marker)


def _subject_tokens(text: str) -> set:
    return {t for t in _TOKEN_RE.findall(text.lower()) if t not in _STOPWORDS}


def _has_override_wording(text: str) -> bool:
    for m in _OVERRIDE_RE.finditer(text):
        before = text[max(0, m.start() - 40):m.start()]
        if not _NEGATION_RE.search(before):
            return True
    return False


def verify_pm_turn_citation(
    root: Path,
    ref: str,
    turn_spec: Union[str, int, None],
    date: str,
    overridden_text: Optional[str] = None,
    *,
    session_id: Optional[str] = None,
    prior_recorded: Optional[str] = None,
) -> Optional[CitationDefect]:
    """None when the cited PM turn resolves on disk, else the defect.

    ``ref`` is a repo-relative file (a ``pm_turns.jsonl``, sizing, handoff, ruling, decision or
    warp ``pm-intent.md``/``requirements.md``) or ``session:<sid>#turn:<n>``; ``turn_spec`` is
    ``N`` / ``turn N`` / ``T<n>`` / ``R<n>`` / None (whole file). A missing file or turn is
    ``missing_pm_turn``. With ``overridden_text`` the turn must also state an override
    (``overrides``, ``supersedes``, ``replaces``, ``rescinds``, ``withdraws``, ...) that shares
    subject tokens with the overridden text, and ``date`` must follow ``prior_recorded`` when
    given; otherwise ``non_override_pm_turn``.
    """
    root = Path(root)
    citation = f"{ref} {turn_spec}".strip() if turn_spec is not None else str(ref)
    turn_text = _resolve_turn_text(root, str(ref), turn_spec, session_id)
    if turn_text is None:
        return CitationDefect(
            KIND_MISSING_PM_TURN, citation, 0, "the cited file or turn does not exist on disk", record=str(ref))
    if overridden_text is None:
        return None
    if prior_recorded and date and date <= prior_recorded:
        return CitationDefect(
            KIND_NON_OVERRIDE_PM_TURN, citation, 0,
            f"the cited turn ({date}) does not post-date the record it would override ({prior_recorded})",
        )
    if not _has_override_wording(turn_text):
        return CitationDefect(KIND_NON_OVERRIDE_PM_TURN, citation, 0, "the cited turn states no override of the prior record")
    subject = _subject_tokens(overridden_text)
    need = min(2, len(subject))
    if len(subject & _subject_tokens(turn_text)) < need:
        return CitationDefect(
            KIND_NON_OVERRIDE_PM_TURN, citation, 0, "the cited turn's override does not address the prior record's subject",
        )
    return None


def _lesson_exists(root: Path, name: str, *, prefix: bool = False) -> bool:
    pattern = f"{name}*" if prefix else name
    for lesson_root in _LESSON_ROOTS:
        base = root / lesson_root
        try:
            if any(base.glob(pattern)) or any(base.glob(f"*/{pattern}")):
                return True
        except OSError:
            continue
    return False


def _fenced_blanked(lines: list) -> list:
    out, fenced = [], False
    for line in lines:
        if _FENCE_RE.match(line):
            fenced = not fenced
            out.append("")
        else:
            out.append("" if fenced else line)
    return out


def verify_lesson_citations(root: Path, text: str) -> list:
    """``missing_lesson`` defects for each lesson path or ``lesson_id:`` / ``lesson:`` id in
    ``text`` (outside fenced code) that resolves to no file under ``state/lessons``,
    ``state/lessons-outbox``, ``archive/lessons`` or ``archive/lessons-archived``. A path that
    moved to the archive still resolves by basename."""
    root = Path(root)
    defects: list = []
    seen: set = set()
    for n, line in enumerate(_fenced_blanked(text.splitlines()), 1):
        for m in _LESSON_PATH_RE.finditer(line):
            rel = m.group(1)
            if rel in seen:
                continue
            full = _contained(root, rel)
            if full is not None and full.is_file():
                continue
            if _lesson_exists(root, rel.rsplit("/", 1)[-1]):
                continue
            seen.add(rel)
            defects.append(CitationDefect(KIND_MISSING_LESSON, rel, n, "no such lesson on disk"))
    body = "\n".join(_fenced_blanked(text.splitlines()))
    for m in _LESSON_ID_RE.finditer(body):
        lid = m.group(1)
        if lid in seen:
            continue
        if not _lesson_exists(root, lid, prefix=True) and not _lesson_exists(root, f"*{lid}", prefix=True):
            seen.add(lid)
            defects.append(CitationDefect(KIND_MISSING_LESSON, lid, body.count("\n", 0, m.start()) + 1, "no such lesson on disk"))
    return defects


def _assertive_lines(text: str) -> list:
    """Lines of ``text`` with fenced code, blockquotes, inline code and quoted strings blanked,
    one entry per original line so numbers survive."""
    out = []
    for line in _fenced_blanked(text.splitlines()):
        if line.lstrip().startswith(">"):
            out.append("")
            continue
        line = _HEADER_RECONFIRM_RE.sub(" ", line)
        out.append(_QUOTED_RE.sub(" ", _INLINE_CODE_RE.sub(" ", _ESCAPED_QUOTED_RE.sub(" ", line))))
    return _split_quotes_blanked(out)


def _split_quotes_blanked(lines: list) -> list:
    """``lines`` with each quote that spans lines of one paragraph blanked to spaces, line count kept."""
    out = list(lines)
    i = 0
    while i < len(out):
        if not out[i].strip():
            i += 1
            continue
        j = i
        while j < len(out) and out[j].strip():
            j += 1
        block = "\n".join(out[i:j])
        blanked = _SPLIT_QUOTED_RE.sub(lambda m: re.sub(r"[^\n]", " ", m.group()), block)
        if blanked != block:
            out[i:j] = blanked.split("\n")
        i = j
    return out


def _paragraph(lines: list, i: int) -> str:
    block = [lines[i]]
    for nxt in lines[i + 1:i + _PARAGRAPH_MAX_LINES]:
        if not nxt.strip():
            break
        block.append(nxt)
    return " ".join(block)


_COMMON_DF = 0.2
_COMMON_DF_MIN_CORPUS = 8
_TOPIC_COVERAGE = 0.4


def _distinctive_tokens(text: str) -> set:
    return {t for t in _subject_tokens(text) if len(t) >= 5 and t not in _GENERIC_TOKENS}


def _best_verbatim(paragraph: str, verbatims: Sequence) -> Optional[str]:
    """Id of the first standing verbatim ``paragraph`` shares a topic with, else ``None``.

    A shared topic is >= 3 distinctive tokens in common, none of them vocabulary common across
    the standing corpus (in more than ``_COMMON_DF`` of >= ``_COMMON_DF_MIN_CORPUS`` entries),
    and those tokens making up at least ``_TOPIC_COVERAGE`` of the paragraph's own distinctive
    tokens, so incidental words in a long cross-topic paragraph do not bind it to a ruling. Accepted
    false negatives: a ruling restated inside a much longer paragraph, or in vocabulary the corpus
    shares widely, can fall under the thresholds."""
    tokens = _distinctive_tokens(paragraph)
    if len(tokens) < 3:
        return None
    sets = [(vid, _distinctive_tokens(vtext)) for vid, vtext in verbatims]
    common: set = set()
    if len(sets) >= _COMMON_DF_MIN_CORPUS:
        counts: dict = {}
        for _, vt in sets:
            for t in vt:
                counts[t] = counts.get(t, 0) + 1
        common = {t for t, n in counts.items() if n > _COMMON_DF * len(sets)}
    kept = tokens - common
    for vid, vt in sets:
        shared = kept & vt
        if len(shared) >= 3 and len(shared) >= _TOPIC_COVERAGE * len(tokens):
            return str(vid)
    return None


def detect_authority_and_k_rewrites(text: str, verbatims: Sequence) -> list:
    """Authority-laundering and K-rewrite defects in the assertive part of ``text``.

    ``verbatims`` is ``(id, text)`` pairs of standing PM verbatims/rulings. Fenced code, inline
    code, blockquotes and quoted strings are skipped, so text that quotes the defect is not
    refused. ``authority_laundering``: an ``execution_authorized_by`` / ``source`` field of
    ``engine-size-rule``, prose invoking ``engine-size-rule``, or ``not a blocker`` /
    ``non-blocking`` in a paragraph sharing scope tokens with a standing verbatim.
    ``k_decision_rewrite``: a ``K<n>`` item, ``decision_items:`` key, ``ask the PM to confirm``
    or ``re-confirm`` in a paragraph sharing scope tokens with a standing verbatim.
    """
    defects: list = []
    raw_lines = _fenced_blanked(text.splitlines())
    lines = _assertive_lines(text)
    for i, (raw, line) in enumerate(zip(raw_lines, lines)):
        n = i + 1
        if _AUTH_FIELD_RE.match(raw) and not raw.lstrip().startswith(">"):
            defects.append(CitationDefect(
                KIND_AUTHORITY_LAUNDERING, raw.strip(), n, "engine-size-rule is not authority over a recorded PM verbatim or ruling"))
            continue
        if _ENGINE_SIZE_RULE_RE.search(line):
            defects.append(CitationDefect(
                KIND_AUTHORITY_LAUNDERING, "engine-size-rule", n, "engine-size-rule is not authority over a recorded PM verbatim or ruling"))
            continue
        if _NOT_BLOCKER_RE.search(_FLAG_NOT_ABORT_RE.sub(" ", _TECHNICAL_NONBLOCKING_RE.sub(" ", line))):
            vid = _best_verbatim(_paragraph(lines, i), verbatims)
            if vid is not None:
                defects.append(CitationDefect(
                    KIND_AUTHORITY_LAUNDERING, line.strip()[:120], n,
                    f"relaxes standing PM verbatim/ruling {vid} as non-blocking", record=vid))
                continue
        if (_K_ITEM_RE.match(line) or _K_OTHER_RE.search(line)) and not _DEFECT_NAMING_RE.search(line):
            vid = _best_verbatim(_paragraph(lines, i), verbatims)
            if vid is not None:
                defects.append(CitationDefect(
                    KIND_K_DECISION_REWRITE, line.strip()[:120], n,
                    f"standing PM verbatim/ruling {vid} is rewritten into an EM-drafted decision item or re-confirmation ask",
                    record=vid))
    return defects


def build_pm_verbatim_protest(
    *, verbatim_id: str, verbatim_text: str, reasons: Sequence[str], stage: str,
) -> dict:
    """The halt envelope an agent returns when it judges a PM verbatim unworkable: the verbatim
    verbatim, never rewritten, and the explicit reasons the PM needs to change it. Raises
    ``ValueError`` on an empty id, text or reasons: a protest without reasons is not one."""
    kept = [str(r).strip() for r in reasons if str(r).strip()]
    if not verbatim_id or not verbatim_text or not kept:
        raise ValueError("a PM-verbatim protest names the verbatim and at least one explicit reason")
    return {
        "halted": PM_VERBATIM_PROTEST_HALT,
        "needs_pm": True,
        "verbatim_id": verbatim_id,
        "verbatim_text": verbatim_text,
        "reasons": kept,
        "stage": stage,
    }
