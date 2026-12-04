"""Shorten script-private underscore identifiers in a composed Workflow script.

`shorten_identifiers` renames a `_name` declared by the script (const, let, var, function, class) to a short
name that occurs nowhere in the script. A name is renamed only when every occurrence is a plain reference:
one seen as `.name`, an object key, a shorthand or destructured property, a method name, or inside a string,
template static text, regex or comment keeps its spelling. Identifiers inside `${ }` are code and are renamed.

Trap: string, comment, regex and template zones come from `prompt_fragments._scan`, so the regex-vs-division
rule is that scanner's; any ambiguity leaves a name alone.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from itertools import product

from coordinator_core.ops.dispatch_emit.prompt_fragments import _scan, string_end

# invariant: checking the boundary after the underscore lets the regex search start on a literal prefix.
_PRIVATE_TOKEN = r"_(?<![\w$]_)[\w$]*"
_UNDERSCORE = re.compile(_PRIVATE_TOKEN)
_STRUCT = re.compile(_PRIVATE_TOKEN + r"|[(){}\[\]]")
_SKIP = re.compile(r"[^'\"`/{}]+")
_DECL_WORDS = ("const", "let", "var", "function", "class")
_KEY_PREV_WORDS = ("case", "default", "else", "do")
_ALPHABET = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789$"
_FILL = "\x01"
_WORD_BEFORE = re.compile(r"[\w$]+$")


def _noncode_zones(src: str) -> list[tuple[int, int, bool]]:
    """Sorted, disjoint (start, end, is_comment) zones of ``src`` that are not code: strings, comments, regexes, template static text."""
    strings, dead = _scan(src)
    dead_end = {s: e for s, e in dead}
    zones: list[tuple[int, int, bool]] = [(s, e, False) for s, e in strings]
    for s, e in dead:
        if src[s] != "`":
            zones.append((s, e, src.startswith(("//", "/*"), s)))
            continue
        pos = s
        i = s + 1
        while i < e - 1:
            if src[i] == "\\":
                i += 2
            elif src[i] == "$" and src[i + 1 : i + 2] == "{":
                zones.append((pos, i, False))
                j, depth = i + 2, 0
                while j < e:
                    c = src[j]
                    if c == "'" or c == '"':
                        k = string_end(src, j + 1, c) + 1
                        zones.append((j, k, False))
                        j = k
                    elif c == "`" or (c == "/" and j in dead_end):
                        j = dead_end.get(j, j + 1)
                    elif c == "{":
                        depth += 1
                        j += 1
                    elif c == "}":
                        if depth == 0:
                            break
                        depth -= 1
                        j += 1
                    else:
                        skip = _SKIP.match(src, j)
                        j = skip.end() if skip else j + 1
                pos = j
                i = j + 1
            else:
                i += 1
        zones.append((pos, e, False))
    zones.sort()
    merged: list[tuple[int, int, bool]] = []
    for s, e, c in zones:
        if merged and s < merged[-1][1]:
            ps, pe, pc = merged[-1]
            merged[-1] = (ps, max(pe, e), pc and c)
        else:
            merged.append((s, e, c))
    return merged


def _split(src: str) -> tuple[str, str]:
    """(code view, non-code view): each keeps the other's zones as same-length filler so offsets align."""
    code: list[str] = []
    other: list[str] = []
    last = 0
    for s, e, comment in _noncode_zones(src):
        if s > last:
            code.append(src[last:s])
            other.append(" " * (s - last))
        code.append((" " if comment else _FILL) * (e - s))
        other.append(src[s:e])
        last = e
    code.append(src[last:])
    other.append(" " * (len(src) - last))
    return "".join(code), "".join(other)


def _prev_sig(text: str, p: int) -> int:
    """Index of the last non-whitespace character before ``p``, or -1."""
    p -= 1
    while p >= 0 and text[p].isspace():
        p -= 1
    return p


def _next_sig(text: str, p: int) -> int:
    """Index of the first non-whitespace character at or after ``p``, or len(text)."""
    n = len(text)
    while p < n and text[p].isspace():
        p += 1
    return p


def _pool(taken: set[str]) -> Iterator[str]:
    """Yield `_x` names, shortest first, that are not in ``taken``."""
    for width in range(1, 5):
        for combo in product(_ALPHABET, repeat=width):
            name = "_" + "".join(combo)
            if name not in taken:
                yield name


def shorten_identifiers(script: str, reserved: frozenset[str]) -> str:
    """Return ``script`` with eligible `_` identifiers renamed to shorter names; byte-identical outside code, deterministic."""
    if "_" not in script:
        return script
    code, other = _split(script)
    blocked = set(_UNDERSCORE.findall(other)) | set(reserved)
    taken = set(_UNDERSCORE.findall(script)) | set(reserved)

    occ: list[tuple[int, int, str]] = []
    declared: set[str] = set()
    match: dict[int, int] = {}
    opens: list[tuple[str, int]] = []
    inner: dict[int, str] = {}
    for m in _STRUCT.finditer(code):
        t = m.group()
        if t in "([{":
            opens.append((t, m.start()))
        elif t in ")]}":
            if opens:
                match[opens.pop()[1]] = m.start()
        else:
            inner[m.start()] = opens[-1][0] if opens else ""
            occ.append((m.start(), m.end(), t))

    for s, e, name in occ:
        if name in blocked:
            continue
        pv = _prev_sig(code, s)
        pc = code[pv] if pv >= 0 else ""
        nx = _next_sig(code, e)
        nc = code[nx] if nx < len(code) else ""
        head = code[max(0, pv - 24) : pv + 1]
        word = _WORD_BEFORE.search(head)
        pword = word.group() if word else ""
        if pc == "*" and head[:-1].rstrip().endswith("function"):
            pword = "function"
        bad = False
        if pc == "#":
            bad = True
        elif pc == "." and not head.endswith("..."):
            bad = True
        elif inner[s] == "{" and pc in ("{", ",") and (
            nc in (",", "}") or (nc == "=" and code[nx + 1 : nx + 2] not in ("=", ">"))
        ):
            bad = True
        elif nc == ":" and (pc in ("", "{", ",", ";", "}") or pword in _KEY_PREV_WORDS):
            bad = True
        elif nc == "(" and pword != "function":
            close = match.get(nx)
            if close is None:
                bad = True
            else:
                after = _next_sig(code, close + 1)
                bad = code[after : after + 1] == "{"
        if bad:
            blocked.add(name)
        elif pword in _DECL_WORDS and pc != ".":
            declared.add(name)

    counts: dict[str, int] = {}
    first: dict[str, int] = {}
    for s, _e, name in occ:
        if name in declared and name not in blocked:
            counts[name] = counts.get(name, 0) + 1
            first.setdefault(name, s)
    order = sorted(counts, key=lambda n: (-counts[n] * len(n), first[n]))
    pool = _pool(taken)
    mapping: dict[str, str] = {}
    pending = next(pool)
    for name in order:
        if len(pending) < len(name):
            mapping[name] = pending
            pending = next(pool)
    if not mapping:
        return script

    out: list[str] = []
    last = 0
    for s, e, name in occ:
        new = mapping.get(name)
        if new is not None:
            out.append(script[last:s])
            out.append(new)
            last = e
    out.append(script[last:])
    return "".join(out)
