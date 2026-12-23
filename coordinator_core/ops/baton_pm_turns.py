"""
coordinator_core.ops.baton_pm_turns -- the session's append-only log of PM
prompts, and the verb that reads it back.

WHAT THIS IS FOR. The launch prompt is usually the ask itself, not a preamble
to one, and every later PM turn can carry scope the EM must not paraphrase
away. The baton held only ``first_prompt``, capped by its writer; a session
that wanted turn 7 verbatim, or the launch ask uncut for a ``## PM brief``, had
nowhere to get it. ``baton.pm_turn_append`` records each human prompt as it
arrives; ``baton.pm_turns`` returns one turn, a range, or all of them as text
ready to paste or pipe. Turn 0 is the default extract. The log verifies a
pm-marked engine ask (``verify_pm_ask``); it never makes an unmarked one PM.

WHY A SIBLING FILE, NOT A BATON FIELD. ``pm_turns.jsonl`` lives beside
``baton.json`` in ``<session hub>/<sid>/`` (``session_hub_path.hub_for_common``). The baton
record is rewritten wholesale by every ``merge_baton``, and a torn or corrupt
read degrades to the all-defaults skeleton that the next merge writes back --
both fine for advisory scalars, both able to silently erase an uncapped log.
The hook that announces the baton also reads that whole record on every
prompt; an unbounded list inside it would make that read grow with the
session. Here each entry is one ``O_APPEND`` line, written once and never
rewritten by anything.

INVARIANTS:
  - ``turn`` is the 0-based count of newline-terminated lines already in the
    file, taken under the lock, so indices are unique and monotonic. A line
    torn by a crash is newline-terminated before the next append, keeps its
    index, and is skipped on read.
  - Prompts are stored verbatim: not stripped, not capped, not deduplicated
    ("yes" twice is two turns). The one exception is a prompt opening with a
    ``_HARNESS_NOTICE_PREFIXES`` entry: refused whole, consuming no index.
  - ``referent`` is optional and written once, on the turn's own line; a
    malformed one is dropped, never costing the prompt.

NEGATIVE SPEC:
  - Does NOT create the session directory (same rule as ``store.merge_baton``:
    a missing directory reports and records nothing).
  - Does NOT touch ``baton.json``; ``first_prompt`` stays ``session_baton.mint``'s.
"""

from __future__ import annotations

import difflib
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from coordinator_core.ipc import register_op
from coordinator_core.locked_write import LockTimeout, held_lock
from coordinator_core.ops.session_context import resolve_current_session_id
from coordinator_core.session import core
from coordinator_core.session_baton import store

PM_TURNS_FILENAME = "pm_turns.jsonl"

#: Characters of the answered EM message's tail a turn's referent keeps.
REFERENT_EXCERPT_CHARS = 2000
_REFERENT_KEYS = ("excerpt", "transcript_uuid")


def _clean_referent(raw: Any) -> "tuple[Optional[dict], Optional[str]]":
    """``(referent, None)`` when valid, else ``(None, reason)``. Keys are a
    non-empty subset of excerpt/transcript_uuid, each a non-empty str; an
    over-long excerpt keeps its tail and sets ``excerpt_truncated``."""
    if not isinstance(raw, dict):
        return None, "referent must be an object"
    unknown = sorted(str(k) for k in raw if k not in _REFERENT_KEYS)
    if unknown:
        return None, f"referent has unknown keys: {', '.join(unknown)}"
    if not raw:
        return None, "referent needs excerpt or transcript_uuid"
    for key, value in raw.items():
        if not isinstance(value, str) or not value:
            return None, f"referent.{key} must be a non-empty string"
    cleaned = dict(raw)
    excerpt = cleaned.get("excerpt")
    if excerpt is not None and len(excerpt) > REFERENT_EXCERPT_CHARS:
        cleaned["excerpt"] = excerpt[-REFERENT_EXCERPT_CHARS:]
        cleaned["excerpt_truncated"] = True
    return cleaned, None


#: Closed list of harness-injected notice openers; a prompt starting with one
#: is not a human turn and is never recorded.
_HARNESS_NOTICE_PREFIXES = (
    "[Cross-session idle notice]",
    "[Cross-session delivery notice]",
    "<task-notification>",
    "[SYSTEM NOTIFICATION - NOT USER INPUT]",
    "<cross-session-message",
)

#: Same bound as the baton store's own lock: this runs on every prompt.
_LOCK_TIMEOUT_SECS = 2.0


def log_path(sid: str, cwd: Optional[str] = None) -> Optional[Path]:
    sdir = store.baton_dir(sid, cwd)
    return sdir / PM_TURNS_FILENAME if sdir is not None else None


#: Session-hub subdirectory the reaper moves a stale session dir into, as ``<sid>-<YYYY-MM-DD>``.
_ARCHIVE_DIRNAME = ".archive"


#: archive dir -> (its mtime_ns when listed, its entry names).
_ARCHIVE_NAMES: Dict[str, Tuple[int, List[str]]] = {}
#: TRAP: a dir changed within one timestamp tick keeps its mtime, so a listing this fresh is not held.
_ARCHIVE_SETTLE_NS = 2_000_000_000


def _archive_names(archive: str) -> List[str]:
    """Entry names of `archive`, reused while its mtime is unchanged. Raises OSError."""
    mtime = os.stat(archive).st_mtime_ns
    held = _ARCHIVE_NAMES.get(archive)
    if held is not None and held[0] == mtime:
        return held[1]
    names = os.listdir(archive)
    if time.time_ns() - mtime > _ARCHIVE_SETTLE_NS:
        _ARCHIVE_NAMES[archive] = (mtime, names)
    return names


def archived_log_path(sid: str, cwd: Optional[str] = None) -> Optional[Path]:
    """The newest ``<hub>/.archive/<sid>-<YYYY-MM-DD>/pm_turns.jsonl`` that exists, else None.
    Read-only fallback for a session whose live dir was reaped; the hub comes from ``log_path``."""
    live = log_path(sid, cwd)
    if live is None:
        return None
    archive = live.parent.parent / _ARCHIVE_DIRNAME
    dated = re.compile(re.escape(sid) + r"-\d{4}-\d{2}-\d{2}")
    prefix = sid + "-"
    try:
        names = sorted((n for n in _archive_names(str(archive)) if n.startswith(prefix) and dated.fullmatch(n)),
                       reverse=True)
    except OSError:
        return None
    for name in names:
        candidate = archive / name / PM_TURNS_FILENAME
        if candidate.is_file():
            return candidate
    return None


#: An injected ``/compact`` is attributed to the watcher only within this age of its log record.
INJECTED_FRESH_SECS = 120
#: Bytes read from the end of the injection log; the newest record is near the tail.
_INJECTION_LOG_TAIL_BYTES = 65536
INJECTED_BY = "idle-compact-watcher"


def _tail_lines(path: Path, nbytes: int) -> List[bytes]:
    try:
        with open(path, "rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            fh.seek(max(0, size - nbytes))
            data = fh.read()
    except OSError:
        return []
    lines = data.split(b"\n")
    return lines[1:] if size > nbytes else lines


def _fresh_unconsumed_injection(sid: str, existing: bytes) -> Optional[str]:
    """Run id of the injection log's newest ``injected`` record for ``sid`` when it is under
    ``INJECTED_FRESH_SECS`` old and no turn already in ``existing`` carries that run id."""
    from datetime import datetime, timezone

    from coordinator_core.idle_compact import contract

    try:
        log = contract.injection_log_path()
    except Exception:
        return None
    if not log.is_file():
        return None
    for raw in reversed(_tail_lines(log, _INJECTION_LOG_TAIL_BYTES)):
        try:
            rec = json.loads(raw.decode("utf-8"))
        except ValueError:
            continue
        if not isinstance(rec, dict) or rec.get("session_id") != sid \
                or rec.get("action") != "injected":
            continue
        run_id = rec.get("run_id")
        try:
            ts = datetime.fromisoformat(str(rec.get("ts")).replace("Z", "+00:00"))
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            age = (datetime.now(timezone.utc) - ts).total_seconds()
        except ValueError:
            return None
        if not isinstance(run_id, str) or not run_id or age > INJECTED_FRESH_SECS:
            return None
        for line in existing.split(b"\n"):
            try:
                entry = json.loads(line.decode("utf-8"))
            except ValueError:
                continue
            inj = entry.get("injected") if isinstance(entry, dict) else None
            if isinstance(inj, dict) and inj.get("run_id") == run_id:
                return None
        return run_id
    return None


def append_turn(prompt: str, session_id: Optional[str] = None,
                cwd: Optional[str] = None,
                referent: Optional[dict] = None) -> dict:
    empty = {"ok": False, "turn": None, "log_path": None,
             "session_id": session_id, "reason": None}

    if not isinstance(prompt, str) or not prompt.strip():
        return dict(empty, reason="prompt must be a non-empty string")

    if prompt.lstrip().startswith(_HARNESS_NOTICE_PREFIXES):
        return dict(empty, reason="harness notice; not recorded")

    cleaned, referent_reason = (None, None) if referent is None \
        else _clean_referent(referent)

    sid = session_id or resolve_current_session_id(Path(cwd) if cwd else None)
    if not sid:
        return dict(empty, reason="no resolvable session id")
    path = log_path(sid, cwd)
    if path is None:
        return dict(empty, session_id=sid, reason="session hub unresolvable")
    if not path.parent.is_dir():
        return dict(empty, session_id=sid, log_path=str(path),
                    reason="no session directory; turn not recorded")

    try:
        with held_lock(path.resolve(), timeout=_LOCK_TIMEOUT_SECS,
                       holder_label="baton.pm_turn_append"):
            existing = path.read_bytes() if path.is_file() else b""
            # Terminate a crash-torn last line so it keeps its own index.
            prefix = "\n" if existing and not existing.endswith(b"\n") else ""
            turn = existing.count(b"\n") + (1 if prefix else 0)
            record = {"turn": turn, "ts": core.now_iso(), "prompt": prompt}
            if cleaned is not None:
                record["referent"] = cleaned
            if prompt.strip() == "/compact":
                run_id = _fresh_unconsumed_injection(sid, existing)
                if run_id:
                    record["injected"] = {"by": INJECTED_BY, "run_id": run_id}
            line = json.dumps(record, ensure_ascii=False)
            with open(path, "ab") as fh:
                fh.write(f"{prefix}{line}\n".encode("utf-8"))
    except (LockTimeout, OSError, RuntimeError) as exc:
        return dict(empty, session_id=sid, log_path=str(path),
                    reason=f"append failed: {exc}")

    result = {"ok": True, "turn": turn, "log_path": str(path),
              "session_id": sid, "reason": None}
    if referent is not None:
        result["referent_recorded"] = cleaned is not None
        if referent_reason:
            result["reason"] = referent_reason
    return result


def _load(path: Path) -> List[Dict[str, Any]]:
    """Human turns only: a turn carrying ``injected`` is the watcher's, never PM evidence."""
    try:
        raw = path.read_bytes()
    except OSError:
        return []
    turns = []
    # Bytes split on "\n" only: str.splitlines also breaks on U+2028/U+0085,
    # which a verbatim prompt may contain. A torn line fails to decode or parse.
    for line in raw.split(b"\n"):
        try:
            entry = json.loads(line.decode("utf-8"))
        except ValueError:
            continue
        if isinstance(entry, dict) and isinstance(entry.get("turn"), int) \
                and isinstance(entry.get("prompt"), str) \
                and not entry.get("injected"):
            turns.append(entry)
    return turns


def _render(selected: List[Dict[str, Any]]) -> str:
    if len(selected) == 1:
        return selected[0]["prompt"]
    return "\n\n".join(f"## PM turn {t['turn']} ({t.get('ts')})\n\n{t['prompt']}"
                       for t in selected)


def read_turns(session_id: Optional[str] = None, cwd: Optional[str] = None, *,
               turn: Optional[int] = None, start: Optional[int] = None,
               end: Optional[int] = None, all_turns: bool = False) -> dict:
    """Select by ``all_turns``, else ``start``/``end`` (inclusive, either
    open), else ``turn`` (negative is positional from the latest recorded
    turn, so it skips index gaps), else turn 0. One
    turn renders as its verbatim prompt; several render as headed sections."""
    empty = {"ok": False, "text": "", "turns": [], "count": 0,
             "log_path": None, "session_id": session_id, "reason": None}

    sid = session_id or resolve_current_session_id(Path(cwd) if cwd else None)
    if not sid:
        return dict(empty, reason="no resolvable session id")
    path = log_path(sid, cwd)
    if path is None:
        return dict(empty, session_id=sid, reason="session hub unresolvable")

    if not path.is_file():
        path = archived_log_path(sid, cwd) or path
    turns = _load(path) if path.is_file() else []
    base = dict(empty, session_id=sid, log_path=str(path), count=len(turns))
    if not turns:
        return dict(base, reason="no PM turns recorded for this session")

    if all_turns:
        selected = turns
    elif start is not None or end is not None:
        lo = 0 if start is None else start
        hi = turns[-1]["turn"] if end is None else end
        selected = [t for t in turns if lo <= t["turn"] <= hi]
    else:
        want = 0 if turn is None else turn
        if want < 0:
            selected = turns[want:want + 1 or None] if -want <= len(turns) else []
        else:
            selected = [t for t in turns if t["turn"] == want]

    if not selected:
        return dict(base, reason="no recorded turn matches the selection")
    return dict(base, ok=True, text=_render(selected), turns=selected)


#: Per-turn character cap for a sizing embed; there is no whole-window budget.
SIZING_WINDOW_CHARS = 6000


def recent_window(session_id: Optional[str] = None, cwd: Optional[str] = None,
                  after_turn: Optional[int] = None) -> List[Dict[str, Any]]:
    """Every turn newer than ``after_turn``, newest first, as ``{turn, ts, text}``.
    ``after_turn`` unset reads the session's ``sized_through_turn`` mark (none:
    all turns). A single turn over ``SIZING_WINDOW_CHARS`` is head-cut and
    marked ``truncated``."""
    sid = session_id or resolve_current_session_id(Path(cwd) if cwd else None)
    path = log_path(sid, cwd) if sid else None
    if path is None or not path.is_file():
        return []
    if after_turn is None:
        mark = store.read_baton(sid, cwd).get("sized_through_turn")
        after_turn = mark if isinstance(mark, int) and not isinstance(mark, bool) else None
    window: List[Dict[str, Any]] = []
    for entry in reversed(_load(path)):
        if after_turn is not None and entry["turn"] <= after_turn:
            continue
        text = entry["prompt"]
        item = {"turn": entry["turn"], "ts": entry.get("ts"), "text": text}
        if len(text) > SIZING_WINDOW_CHARS:
            item["text"] = text[:SIZING_WINDOW_CHARS]
            item["truncated"] = True
        window.append(item)
    return window


def mark_sized_through(turn: int, session_id: Optional[str] = None,
                       cwd: Optional[str] = None) -> bool:
    """Raise the session's ``sized_through_turn`` to ``turn``; never lowers it."""
    sid = session_id or resolve_current_session_id(Path(cwd) if cwd else None)
    if not sid:
        return False
    return store.merge_baton(sid, cwd, sized_through_turn=turn) is not None


#: A turn is quoted by an intent when they share a run of this many words (or the intent holds
#: the whole turn, for a turn at least `_QUOTE_MIN_WORDS` long).
_QUOTE_RUN_WORDS = 6
_QUOTE_MIN_WORDS = 3


def _words(text: str) -> List[str]:
    return re.findall(r"[a-z0-9']+", text.lower())


_PASTED_RE = re.compile(
    r"<\\?pasted_content\b[^>]*>.*?(?:</\\?pasted_content>|\Z)", re.DOTALL | re.IGNORECASE)


def strip_pasted(text: str) -> str:
    """`text` with each ``<pasted_content ...>...</pasted_content>`` block removed (an unclosed
    block runs to the end): pasted text is not the PM's own words."""
    return _PASTED_RE.sub(" ", text)


def quotes_turn(intent: str, turn_text: str) -> bool:
    """True when `intent` quotes `turn_text`: the whole turn, or a run of `_QUOTE_RUN_WORDS`
    words of it, appears in the intent (case and punctuation ignored)."""
    have, turn = _words(intent), _words(turn_text)
    if len(turn) < _QUOTE_MIN_WORDS or not have:
        return False
    joined = " " + " ".join(have) + " "
    if " " + " ".join(turn) + " " in joined:
        return True
    n = _QUOTE_RUN_WORDS
    runs = {" ".join(have[i:i + n]) for i in range(len(have) - n + 1)}
    return any(" ".join(turn[i:i + n]) in runs for i in range(len(turn) - n + 1))


def is_turn_excerpt(ask: str, turn_text: str) -> bool:
    """True when `ask` is the PM's own words from `turn_text`: its words equal the turn's, or
    form a contiguous run of it at least `_QUOTE_RUN_WORDS` long (case and punctuation ignored).
    An ask carrying the whole turn plus other words is not an excerpt."""
    have = _words(ask)
    if not have:
        return False
    stripped = strip_pasted(turn_text)
    for turn in (_words(turn_text), _words(stripped)) if stripped != turn_text else (_words(turn_text),):
        if len(have) > len(turn):
            continue
        if have == turn:
            return True
        if len(have) >= _QUOTE_RUN_WORDS and " " + " ".join(have) + " " in " " + " ".join(turn) + " ":
            return True
    return False


#: Separator between pieces of an ask made of several recorded turns.
_PIECE_SEP = " / "
#: Longest diff fragment (characters) and most fragments a refusal diff carries.
_DIFF_FRAGMENT_CHARS = 80
_DIFF_MAX_FRAGMENTS = 3
#: Newest turns `nearest_turn` scans; bounds the refusal path's SequenceMatcher cost on long sessions.
_NEAREST_SCAN_TURNS = 40


def _turn_ref(entry: Dict[str, Any]) -> Dict[str, Any]:
    return {"turn": entry["turn"], "ts": entry.get("ts"), "text": entry["prompt"]}


def _newest_excerpt_turn(piece: str, turns: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    for entry in reversed(turns):
        if is_turn_excerpt(piece, entry["prompt"]):
            return entry
    return None


def _short(words: List[str]) -> str:
    text = " ".join(words)
    return text if len(text) <= _DIFF_FRAGMENT_CHARS else text[:_DIFF_FRAGMENT_CHARS - 3] + "..."


def nearest_turn(piece: str, turns: List[Dict[str, Any]]) -> "tuple[Optional[Dict[str, Any]], str]":
    """The recorded turn whose words are closest to `piece` (newest wins a tie), and a short
    word-level diff ``ask has 'a' where turn has 'b'``. ``(None, "")`` when no turn shares a word.
    Diagnostic only: a nearest turn is never a match."""
    have = _words(piece)
    best, best_ratio, best_matcher = None, 0.0, None
    for entry in reversed(turns[-_NEAREST_SCAN_TURNS:]):
        matcher = difflib.SequenceMatcher(None, have, _words(strip_pasted(entry["prompt"])),
                                          autojunk=False)
        ratio = matcher.ratio()
        if ratio > best_ratio:
            best, best_ratio, best_matcher = entry, ratio, matcher
    if best is None:
        return None, ""
    fragments = []
    for tag, a0, a1, b0, b1 in best_matcher.get_opcodes():
        if tag == "equal":
            continue
        ask_part, turn_part = _short(have[a0:a1]), _short(_words(strip_pasted(best["prompt"]))[b0:b1])
        if tag == "replace":
            fragments.append(f"ask has '{ask_part}' where turn has '{turn_part}'")
        elif tag == "delete":
            fragments.append(f"ask adds '{ask_part}'")
        else:
            fragments.append(f"ask omits '{turn_part}'")
    shown = fragments[:_DIFF_MAX_FRAGMENTS]
    if len(fragments) > len(shown):
        shown.append(f"+{len(fragments) - len(shown)} more")
    return _turn_ref(best), "; ".join(shown)


def verify_pm_ask(ask: str, session_id: Optional[str] = None,
                  cwd: Optional[str] = None) -> Dict[str, Any]:
    """Check a pm-marked `ask` against the session's turn log: ``{verdict, turn}``.
    ``matched``: the ask, or every ``" / "``-joined piece of it, quotes a recorded turn verbatim
    (`is_turn_excerpt`); ``turn`` is the newest turn matched, as ``{turn, ts, text}``, and
    ``turns`` lists the turn of each piece. ``unmatched``: turns exist and some piece quotes none;
    ``turn`` is None and ``piece``, ``nearest`` (``{turn, ts, text}`` or None) and ``diff`` describe
    the first unmatched piece. ``unverifiable``: no session id, no log file, or no loaded turn."""
    sid = session_id or resolve_current_session_id(Path(cwd) if cwd else None)
    path = log_path(sid, cwd) if sid else None
    turns = _load(path) if path is not None and path.is_file() else []
    if not turns:
        return {"verdict": "unverifiable", "turn": None}
    pieces: List[str] = []
    whole_checked: Optional[Dict[str, Any]] = None
    if isinstance(ask, str) and _words(ask):
        whole = _newest_excerpt_turn(ask, turns)
        whole_checked = whole
        if whole is not None:
            ref = _turn_ref(whole)
            return {"verdict": "matched", "turn": ref, "turns": [ref]}
        pieces = [p for p in (s.strip() for s in ask.split(_PIECE_SEP)) if _words(p)]
    matched: List[Dict[str, Any]] = []
    for piece in pieces:
        hit = whole_checked if piece == ask.strip() else _newest_excerpt_turn(piece, turns)
        if hit is None:
            nearest, diff = nearest_turn(piece, turns)
            return {"verdict": "unmatched", "turn": None, "piece": piece,
                    "nearest": nearest, "diff": diff}
        matched.append(_turn_ref(hit))
    if matched:
        return {"verdict": "matched", "turn": max(matched, key=lambda t: t["turn"]),
                "turns": matched}
    return {"verdict": "unmatched", "turn": None, "piece": "", "nearest": None, "diff": ""}


def bound_window(intent: Optional[str], session_id: Optional[str] = None, cwd: Optional[str] = None,
                 budget: int = SIZING_WINDOW_CHARS) -> List[Dict[str, Any]]:
    """The one turn a sizing embeds, bound to its ask by content: the newest turn `intent`
    quotes, whatever its age, else (a paraphrased or missing intent) the newest turn past the
    session's ``sized_through_turn`` mark, else ``[]``. The turn is head-cut to `budget` and
    marked `truncated` when longer. Earlier PM turns stay readable through ``baton.pm_turns``."""
    if intent and intent.strip():
        sid = session_id or resolve_current_session_id(Path(cwd) if cwd else None)
        path = log_path(sid, cwd) if sid else None
        if path is None or not path.is_file():
            return []
        for entry in reversed(_load(path)):
            if quotes_turn(intent, entry["prompt"]):
                text = entry["prompt"]
                item = {"turn": entry["turn"], "ts": entry.get("ts"), "text": text[:budget]}
                if len(text) > budget:
                    item["truncated"] = True
                return [item]
    return recent_window(session_id=session_id, cwd=cwd)[:1]


def _int_param(params: dict, key: str) -> Optional[int]:
    value = params.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{key} must be an integer")
    return value


@register_op("baton.pm_turn_append")
def _pm_turn_append(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC ``baton.pm_turn_append`` handler.

    Params: ``prompt`` (str, required, stored verbatim), ``session_id`` (str,
    optional), ``referent`` (object, optional: ``excerpt`` and/or
    ``transcript_uuid`` of the EM message answered). Returns ``ok``, ``turn``,
    ``log_path``, ``session_id``, ``reason``; plus ``referent_recorded`` when a
    referent was passed (a malformed one still appends the prompt).
    """
    return append_turn(
        params.get("prompt", ""),
        session_id=params.get("session_id"),
        cwd=str(repo_root) if repo_root else None,
        referent=params.get("referent"),
    )


@register_op("baton.pm_turns")
def _pm_turns(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC ``baton.pm_turns`` handler.

    Params: ``session_id`` (str, optional); one selector of ``all`` (bool),
    ``start``/``end`` (int, inclusive), or ``turn`` (int, negative from the
    latest); none means turn 0. Returns ``ok``, ``text``, ``turns``, ``count``
    (turns recorded), ``log_path``, ``session_id``, ``reason``.
    """
    try:
        turn, start, end = (_int_param(params, k) for k in ("turn", "start", "end"))
    except ValueError as exc:
        return {"ok": False, "text": "", "turns": [], "count": 0, "log_path": None,
                "session_id": params.get("session_id"), "reason": str(exc)}
    return read_turns(
        session_id=params.get("session_id"),
        cwd=str(repo_root) if repo_root else None,
        turn=turn, start=start, end=end, all_turns=bool(params.get("all")),
    )
