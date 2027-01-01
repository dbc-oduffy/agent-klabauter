"""Stat-keyed index of the sizing and plan facts `requirement_register.stall_report` uses.

`refresh` stats every sizing and plan, reads only those whose `(mtime_ns, size)` changed, and
writes `.coordinator-local/register-stall-index.json` when a row changed. An absent, corrupt or
other-version file means a full rebuild. No git, no spawn.

Changed records are read by a line scanner. It returns None for any shape it does not recognise,
and the record then goes to `read_register` / `plan_claims`. Extend it only the same way.
"""
from __future__ import annotations

import json
import os
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator, Optional

from coordinator_core.ops import requirement_register as rr
from coordinator_core.session import record_homes
from coordinator_core.session.output_tree_layout import iter_entries

INDEX_REL = Path(".coordinator-local") / "register-stall-index.json"
# invariant: bump the leading number with any change to the scanner, the row layouts below or
# `rr._plan_key`; an index already on disk otherwise keeps rows the old code wrote.
_VERSION = "2:" + ",".join(sorted(rr._STALLED_STATUSES) + ["/"] + sorted(rr._CLOSED_SIZING_STATUSES))
_PLANS_REL = "docs/plans"

# Stored row layouts; the first two slots of each are the stat key.
# sizing: [mtime_ns, size, bearing, closed, [[id, status, surface, claimants, last_progress_at]]]
# plan:   [mtime_ns, size, has_frontmatter, status, created, sizing_object, claim_sizing, claim_ids]
_SIZING_LEN = 5
_PLAN_LEN = 8


@dataclass
class Index:
    """`sizings` and `plans` are keyed by repo-relative POSIX path. `plans` is not refreshed when no
    sizing bears a register. `fallbacks` counts the records this call sent to a YAML parser."""

    sizings: dict[str, list] = field(default_factory=dict)
    plans: dict[str, list] = field(default_factory=dict)
    fallbacks: int = 0


# ---------------------------------------------------------------------------
# Line scanner
# ---------------------------------------------------------------------------

_UNSCANNABLE_RE = re.compile(
    "[^\t\n\x20-\x7e\xa0-\u2027\u202a-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]"
)
_KEY_RE = re.compile(r"""([A-Za-z_][A-Za-z0-9_.-]*|'[A-Za-z_]+'|"[A-Za-z_]+"):(?:[ ]+(.*?))?[ ]*$""")
_DOUBLE_CLOSE_RE = re.compile(r'(?:[^"\\]|\\.)*"')
_SINGLE_CLOSE_RE = re.compile(r"(?:[^']|'')*'(?!')")
# An escape a double-quoted scalar rejects, or an 8-digit one, which may.
_BAD_ESCAPE_RE = re.compile(
    r"""(?<!\\)(?:\\\\)*\\(?!$|[0abt\tnvfre "/\\N_LP]|x[0-9A-Fa-f]{2}|u[0-9A-Fa-f]{4})"""
)
# A one-line flow collection of plain or quoted scalars, at most one level deep.
_FLOW_SCALAR = r"""(?:"(?:[^"\\]|\\.)*"|'(?:[^']|'')*'|[A-Za-z0-9_./][^\[\]{},:#?"'&*!|>%@`\\]*(?::[^\s\[\]{},:#?"'][^\[\]{},:#?"'\\]*)*)"""
_FLOW_LIST = rf"\[ *(?:{_FLOW_SCALAR} *(?:, *{_FLOW_SCALAR} *)*)?\]"
_FLOW_PAIR = rf"{_FLOW_SCALAR}: +(?:{_FLOW_SCALAR}|{_FLOW_LIST})"
_FLOW_RE = re.compile(rf"(?:{_FLOW_LIST}|\{{ *(?:{_FLOW_PAIR} *(?:, *{_FLOW_PAIR} *)*)?\}})")
_PLAIN_STR_RE = re.compile(r"[A-Za-z_/][A-Za-z0-9_./@-]*")
_PLAIN_INT_RE = re.compile(r"0|[1-9][0-9]*")
_PLAIN_STAMP_RE = re.compile(r"\d{4}-\d{2}-\d{2}(?:T[0-9:.+Z-]*)?")
_BLOCK_HEADS = frozenset({"|", ">", "|-", ">-", "|+", ">+"})
_NULLS = frozenset({"", "~", "null", "Null", "NULL"})
_BOOLISH = frozenset({"true", "false", "yes", "no", "on", "off"})


class _Unrecognised(Exception):
    pass


def _scalar(text: str) -> Optional[str]:
    """The string a one-line scalar loads as (None for null); raises on anything in doubt."""
    if text[:1] == '"':
        if len(text) < 2 or text[-1] != '"' or "\\" in text or '"' in text[1:-1]:
            raise _Unrecognised
        return text[1:-1]
    if text[:1] == "'":
        inner = text[1:-1]
        if len(text) < 2 or text[-1] != "'" or "'" in inner.replace("''", ""):
            raise _Unrecognised
        return inner.replace("''", "'")
    if text in _NULLS:
        return None
    if _PLAIN_STR_RE.fullmatch(text) and text.lower() not in _BOOLISH:
        return text
    if _PLAIN_INT_RE.fullmatch(text) or _PLAIN_STAMP_RE.fullmatch(text):
        return text
    raise _Unrecognised


def _quote_end(text: str, quote: str) -> Optional[int]:
    """Index after the closing quote in `text` (which starts inside the scalar), or None."""
    match = (_DOUBLE_CLOSE_RE if quote == '"' else _SINGLE_CLOSE_RE).match(text)
    return match.end() if match else None


def _after_quote(text: str) -> None:
    tail = text.strip()
    if tail and not (text[:1] == " " and tail.startswith("#")):
        raise _Unrecognised


def scan_sizing(text: str) -> Optional[list[list]]:
    """The open and partial rows of `text`'s register block as `[id, status, surface, claimants,
    last_progress_at]`, or None when any shape is not fully recognised (`text` must carry a
    top-level register key)."""
    try:
        return _scan_register(text)
    except _Unrecognised:
        return None


_READ_KEYS = frozenset(
    {rr.ROW_ID, rr.ROW_STATUS, rr.ROW_SURFACE, rr.ROW_LAST_PROGRESS_AT, rr.ROW_CLAIMED_BY}
)


def _scan_register(text: str) -> list[list]:
    lines = text.replace("\r\n", "\n").split("\n")
    span = rr._block_span(lines)
    if span is None or lines[span[0]].rstrip() != rr.REGISTER_KEY + ":":
        raise _Unrecognised
    block = lines[span[0] + 1:span[1]]
    if _UNSCANNABLE_RE.search("\n".join(block)):
        raise _Unrecognised

    rows: list[dict[str, Any]] = []
    row: Optional[dict[str, Any]] = None
    seen_rows = in_rows = False
    null_rows = False  # `rows:` with no value, which loads as null unless an item follows
    claim_open = False  # the last row key was an empty `claimed_by:`
    list_open = False  # the last row key had no value, so `- ` items may follow it

    for indent, dashes, key, value in _walk(block, flow=False, one_line=_READ_KEYS):
        if indent < 2:
            raise _Unrecognised
        if indent == 2 and not dashes:
            in_rows = key == rr.ROWS_KEY
            row, claim_open = None, False
            if in_rows:
                if seen_rows or value not in ("", "[]"):
                    raise _Unrecognised
                seen_rows, null_rows = True, not value
        elif in_rows:
            if indent == 2:
                if dashes != 1 or key is None:
                    raise _Unrecognised
                row, claim_open = {}, False
                rows.append(row)
            if row is None:
                raise _Unrecognised
            if indent == 4 and dashes:
                if not list_open or dashes != 1 or (claim_open and key is not None):
                    raise _Unrecognised
                if claim_open:
                    row[rr.ROW_CLAIMED_BY].append(_scalar(value))
            elif indent in (2, 4):
                if key is None or key in row:
                    raise _Unrecognised
                list_open = not value
                claim_open = key == rr.ROW_CLAIMED_BY and not value
                if key == rr.ROW_CLAIMED_BY:
                    if value not in ("", "[]"):
                        raise _Unrecognised
                    row[key] = []
                elif key in (rr.ROW_ID, rr.ROW_STATUS, rr.ROW_SURFACE, rr.ROW_LAST_PROGRESS_AT):
                    row[key] = _scalar(value)
                else:
                    row[key] = None
            elif claim_open:
                raise _Unrecognised

    if not seen_rows or (null_rows and not rows):
        raise _Unrecognised
    out = []
    for item in rows:
        rid = item.get(rr.ROW_ID)
        if not rid or rid == "0":
            raise _Unrecognised
        status = item.get(rr.ROW_STATUS)
        if status in rr._STALLED_STATUSES:
            out.append([
                rid,
                status,
                str(item.get(rr.ROW_SURFACE)),
                rr.claimants(item),
                item.get(rr.ROW_LAST_PROGRESS_AT) or None,
            ])
    return out


def _nest(stack: list[tuple[int, str]], indent: int, dashes: int, opened: bool) -> None:
    """Pop `stack` to the block collection a node line at `indent` belongs to, pushing a new one
    when the line before `opened` it; raises where YAML would find no such collection."""
    kind, began = "seq" if dashes else "map", bool(stack)
    while stack and (stack[-1][0] > indent or (stack[-1] == (indent, "seq") and not dashes)):
        stack.pop()
        opened = False
    if stack and stack[-1] == (indent, kind):
        return
    if began and not (
        stack and opened and (stack[-1][0] < indent or stack[-1] == (indent, "map"))
    ):
        raise _Unrecognised
    stack.append((indent, kind))


def _walk(
    lines: list[str], *, flow: bool, one_line: frozenset[str] = frozenset()
) -> Iterator[tuple[int, int, Optional[str], str]]:
    """`(indent, dashes, key, value)` for each block-YAML node line, skipping the continuation
    lines of quoted, plain and block scalars; raises on any other shape. `flow` admits a flow
    collection that closes on its own line. A plain value of a `one_line` key, or of an item under
    one, may not continue: the yielded `value` is its first line only."""
    quote = ""  # the open quote of a multi-line quoted scalar
    deeper = -1  # lines indented past this continue the previous plain or block scalar
    literal = False  # that scalar is a block scalar, whose content is free text
    inset = 0  # its content column once a content line is read; before that, minus the widest blank
    closed_at = -1  # column of a scalar that may have no deeper line
    stack: list[tuple[int, str]] = []  # open block collections, outermost first
    opened = False  # the last node line was a key with no value
    last_key = None

    for line in lines:
        if quote:
            if quote == '"' and "\\" in line and _BAD_ESCAPE_RE.search(line):
                raise _Unrecognised
            end = _quote_end(line, quote)
            if end is not None:
                _after_quote(line[end:])
                quote = ""
            continue
        body = line.lstrip(" ")
        if not body:
            if literal and inset <= 0:
                inset = min(inset, -len(line))
            continue
        indent = len(line) - len(body)
        if body[0] == "#" and not (literal and 0 <= deeper < indent):
            if deeper >= 0:
                closed_at, deeper, literal = deeper, -1, False
            continue
        if "\t" in line and not (literal and 0 <= deeper < indent):
            raise _Unrecognised
        if deeper >= 0:
            if indent > deeper:
                if not literal and (
                    last_key in one_line or ": " in body or " #" in body
                    or body.rstrip().endswith(":")
                ):
                    raise _Unrecognised
                if literal:
                    if indent < abs(inset):
                        raise _Unrecognised
                    inset = inset if inset > 0 else indent
                continue
            deeper, literal = -1, False
        if indent % 2:
            raise _Unrecognised
        column, dashes = indent, 0
        while body.startswith("- "):
            body = body[2:]
            if body[:1] in ("", " "):
                raise _Unrecognised
            column += 2
            dashes += 1
        if closed_at >= 0 and indent > closed_at:
            raise _Unrecognised
        closed_at = -1
        match = _KEY_RE.match(body)
        if match:
            key, value = match.group(1).strip("'\""), match.group(2) or ""
        elif dashes:
            key, value, column = None, body.rstrip(), indent
        else:
            raise _Unrecognised
        if value.startswith("#"):
            value = ""

        _nest(stack, indent, dashes, opened)
        stack.extend((indent + 2 * n, "seq") for n in range(1, dashes))
        if key is not None:
            last_key = key
            if dashes:
                stack.append((column, "map"))
        opened = key is not None and not value

        first = value[:1]
        if "\\" in value and (first == '"' or (first in "[{" and '"' in value)):
            if _BAD_ESCAPE_RE.search(value):
                raise _Unrecognised
        if not value or value in ("[]", "{}"):
            if value:
                closed_at = column
        elif first in ('"', "'"):
            end = _quote_end(value[1:], first)
            if end is None:
                quote = first
            else:
                _after_quote(value[1 + end:])
            closed_at = column
        elif first in "|>":
            if value.rstrip() not in _BLOCK_HEADS:
                raise _Unrecognised
            deeper, literal, inset = column, True, 0
        elif first in "[{":
            match = _FLOW_RE.match(value) if flow else None
            if not match:
                raise _Unrecognised
            _after_quote(value[match.end():])
            closed_at = column
        else:
            plain = value.split(" #")[0].rstrip()
            if first in "&*!%@`,]}" or plain[:2] in ("-", "?", "- ", "? ") or ": " in plain or plain.endswith(":"):
                raise _Unrecognised
            if plain == value.rstrip():
                deeper, literal = column, False
            else:
                closed_at = column
        yield indent, dashes, key, value

    if quote:
        raise _Unrecognised


def scan_claims(fm: str) -> Optional[tuple[Optional[str], frozenset[str]]]:
    """`plan_claims(fm)` read from the `register_claims` sub-block alone, or None when its shape
    is not fully recognised."""
    try:
        return _scan_claims(fm)
    except _Unrecognised:
        return None


def _flow_items(value: str) -> list[Optional[str]]:
    if value[-1:] != "]":
        raise _Unrecognised
    inner = value[1:-1].strip()
    return [_scalar(part.strip()) for part in inner.split(",")] if inner else []


def _scan_claims(fm: str) -> tuple[Optional[str], frozenset[str]]:
    lines = fm.split("\n")
    # `plan_claims` reads nothing from frontmatter that fails to parse as a whole.
    if _UNSCANNABLE_RE.search(fm):
        raise _Unrecognised
    for _ in _walk(lines, flow=True):
        pass
    heads = [i for i, ln in enumerate(lines) if ln.startswith("register_claims:")]
    if len(heads) != 1 or lines[heads[0]].rstrip() != "register_claims:":
        raise _Unrecognised
    fields: dict[str, str] = {}
    ids: list[Optional[str]] = []
    key = ""
    for line in lines[heads[0] + 1:]:
        body = line.lstrip(" ")
        if not body or body[0] == "#":
            continue
        indent = len(line) - len(body)
        if indent == 0:
            break
        if body[0] == "\t" or indent < 2:
            raise _Unrecognised
        if body.startswith("- ") and key == rr.ROWS_KEY and not fields[key] and indent in (2, 4):
            ids.append(_scalar(body[2:].strip()))
            continue
        if indent > 2:
            if key in ("sizing", rr.ROWS_KEY) or fields.get(key) or '"' in body or "'" in body:
                if key != rr.PINS_KEY or fields.get(key):
                    raise _Unrecognised
            continue
        match = _KEY_RE.match(body)
        if not match or match.group(1) in fields:
            raise _Unrecognised
        key, value = match.group(1), match.group(2) or ""
        fields[key] = value
        if key == rr.ROWS_KEY:
            if value.startswith("["):
                ids.extend(_flow_items(value))
            elif value:
                raise _Unrecognised
        elif key != "sizing" and value:
            opener = value[0]
            closer = {"[": "]", "{": "}", '"': '"', "'": "'"}.get(opener)
            if opener in "&*!|>" or (closer and (len(value) < 2 or value[-1] != closer)):
                raise _Unrecognised
    if any(i is None for i in ids):
        raise _Unrecognised
    sizing = _scalar(fields.get("sizing", ""))
    if sizing is not None and _PLAIN_INT_RE.fullmatch(sizing):
        raise _Unrecognised
    return (rr._plan_key(sizing) if sizing else None), frozenset(ids)


# ---------------------------------------------------------------------------
# Record readers
# ---------------------------------------------------------------------------


def _sizing_row(path: str, mtime_ns: int, size: int, index: Index) -> Optional[list]:
    try:
        with open(path, "rb") as fh:
            data = fh.read()
    except OSError:
        return None
    if not rr.has_register_key(data):
        return [mtime_ns, size, False, False, []]
    text = data.decode("utf-8", "replace")
    rows = scan_sizing(text)
    if rows is None:
        index.fallbacks += 1
        register = rr.read_register(text)
        if register is None:
            return [mtime_ns, size, False, False, []]
        rows = [
            [
                str(r.get(rr.ROW_ID)),
                r.get(rr.ROW_STATUS),
                str(r.get(rr.ROW_SURFACE)),
                rr.claimants(r),
                str(r[rr.ROW_LAST_PROGRESS_AT]) if r.get(rr.ROW_LAST_PROGRESS_AT) else None,
            ]
            for r in register.rows
            if r.get(rr.ROW_STATUS) in rr._STALLED_STATUSES
        ]
    closed = rr._fm_scalar(text, "status") in rr._CLOSED_SIZING_STATUSES
    return [mtime_ns, size, True, closed, rows]


def _plan_row(path: str, mtime_ns: int, size: int, index: Index) -> Optional[list]:
    try:
        with open(path, "rb") as fh:
            fm = rr._read_frontmatter(fh)
    except OSError:
        return None
    if fm is None:
        return [mtime_ns, size, False, None, None, "", None, []]
    claim_sizing: Optional[str] = None
    claim_ids: frozenset[str] = frozenset()
    if "register_claims" in fm:
        claims = scan_claims(fm)
        if claims is None:
            index.fallbacks += 1
            claims = rr.plan_claims(fm)
        claim_sizing, claim_ids = claims
    return [
        mtime_ns,
        size,
        True,
        rr._fm_scalar(fm, "status"),
        rr._fm_scalar(fm, "created"),
        (rr._fm_scalar(fm, "sizing_object") or "").replace("\\", "/"),
        claim_sizing,
        sorted(claim_ids),
    ]


# ---------------------------------------------------------------------------
# Index file
# ---------------------------------------------------------------------------


def _read_stored(root: Path) -> Optional[tuple[dict, dict]]:
    try:
        data = json.loads((root / INDEX_REL).read_bytes())
        if data["v"] != _VERSION:
            return None
        sizings, plans = data["sizings"], data["plans"]
        if any(len(v) != _SIZING_LEN for v in sizings.values()) or any(
            len(v) != _PLAN_LEN for v in plans.values()
        ):
            return None
        return sizings, plans
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None


def _write(root: Path, index: Index) -> None:
    payload = {"v": _VERSION, "sizings": index.sizings, "plans": index.plans}
    target = root / INDEX_REL
    tmp = target.with_name(f"{target.name}.{os.getpid()}-{threading.get_ident()}.tmp")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
        os.replace(tmp, target)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass


def _update(root: str, rels: list[str], old: dict, read, index: Index, out: dict) -> bool:
    """Fill `out` from `old` and the changed files; True when it differs from `old`."""
    changed = False
    for rel in rels:
        path = os.path.join(root, rel)
        try:
            st = os.stat(path)
        except OSError:
            continue
        prior = old.get(rel)
        if prior is not None and prior[0] == st.st_mtime_ns and prior[1] == st.st_size:
            out[rel] = prior
            continue
        # The stat precedes the read, so a write landing between them is read again next call.
        row = read(path, st.st_mtime_ns, st.st_size, index)
        if row is not None:
            out[rel] = row
            changed = True
    return changed or len(out) != len(old)


def refresh(root: Path) -> Index:
    """The index as the trees stand now, written back when a row changed. A tree with no sizings
    gives an empty index and writes nothing; a failed write still returns the full index."""
    root = Path(root)
    base = str(root)
    index = Index()
    names = sorted(iter_entries(base, record_homes.home_rel("sizings"), ".yaml"))
    if not names:
        return index
    stored = _read_stored(root)
    old_sizings, old_plans = stored or ({}, {})
    changed = _update(base, names, old_sizings, _sizing_row, index, index.sizings)
    if any(row[2] for row in index.sizings.values()):
        plan_names = sorted(iter_entries(base, _PLANS_REL, ".md"))
        changed |= _update(base, plan_names, old_plans, _plan_row, index, index.plans)
    else:
        index.plans = old_plans  # carried unread, so the next register does not rebuild them
    if stored is None or changed:
        _write(root, index)
    return index
