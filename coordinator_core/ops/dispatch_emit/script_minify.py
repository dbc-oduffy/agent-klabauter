"""Remove the spaces in a composed Workflow script's code that no token needs.

`minify_code` drops a run of spaces or tabs in code mode when it adjoins a non-identifier character,
keeping the run wherever joining would change a token (`+ +`, `/ /`, a regex literal then a word, a
number then `.`). Strings, template static text, regex literals, comments and newlines are byte-preserved;
code inside a template's `${ }` is minified. The literal scan is prompt_fragments' `_scan`, so the
regex-vs-division rule has one owner.

Trap: lines `protected` accepts are returned verbatim, and the input must already be a script whose
literals `_scan` classifies correctly.
"""

from __future__ import annotations

import re
from bisect import bisect_right
from typing import Callable

from coordinator_core.ops.dispatch_emit.prompt_fragments import _TEMPLATE_PLAIN, _scan

_IDENT = "A-Za-z0-9_$\\\\\u0080-\U0010ffff"
_WORD = "A-Za-z_$\\\\\u0080-\U0010ffff"
#: trap: the run is possessive (`++`); a backtracked lookahead would drop part of a kept run.
_REMOVABLE = re.compile(
    rf"(?<=[^{_IDENT} \t+\-/*<?])[ \t]++"
    r"|(?<=\+)[ \t]++(?!\+)"
    r"|(?<=-)[ \t]++(?![->])"
    r"|(?<=/)[ \t]++(?![/*])"
    r"|(?<=\*)[ \t]++(?!/)"
    r"|(?<=<)[ \t]++(?!!)"
    r"|(?<=\?)[ \t]++(?!\.)"
    rf"|(?<=[{_WORD}])[ \t]++(?=[^{_IDENT} \t])"
    rf"|(?<=[0-9])[ \t]++(?=[^.{_IDENT} \t])"
)
_BRACE = re.compile(r"[{}]")
_LEAD_RUN = re.compile(r"[ \t]+")
_IDENT_CHAR = re.compile(rf"[{_IDENT}]")


def _merged(spans: list[tuple[int, int]], dead: list[tuple[int, int]], n: int) -> list[list[int]]:
    """Disjoint, sorted blocked intervals (literals, templates, comments, regexes), clamped to ``n``."""
    out: list[list[int]] = []
    for a, b in sorted(spans + dead):
        b = min(b, n)
        if out and a < out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


def _expr_end(src: str, k: int, limit: int) -> int:
    """Offset from ``k`` of the ``}`` closing the template expression that starts at ``k``; ``limit - k`` when unclosed."""
    size = 256
    while True:
        end = min(limit, k + size)
        sub = src[k:end]
        spans, dead = _scan(sub)
        blocked = _merged(spans, dead, len(sub))
        j, depth = 0, 0
        for m in _BRACE.finditer(sub):
            x = m.start()
            while j < len(blocked) and blocked[j][1] <= x:
                j += 1
            if j < len(blocked) and blocked[j][0] <= x:
                continue
            if m.group() == "{":
                depth += 1
            elif depth == 0:
                return x
            else:
                depth -= 1
        if end >= limit:
            return limit - k
        size *= 2


def _template_exprs(src: str, a: int, b: int, out: list[tuple[int, int, bool]]) -> None:
    """Append the code gaps of each ``${ }`` expression in the template ``src[a:b]``."""
    i = a + 1
    while i < b:
        i = _TEMPLATE_PLAIN.match(src, i).end()
        if i >= b:
            return
        c = src[i]
        if c == "\\":
            i += 2
        elif c == "`":
            return
        elif c == "$" and src[i + 1 : i + 2] == "{":
            k = i + 2
            p = _expr_end(src, k, b)
            _gaps(src, k, k + p, out)
            i = k + p + 1
        else:
            i += 1


def _gaps(src: str, lo: int, hi: int, out: list[tuple[int, int, bool]]) -> None:
    """Append, in source order, the code gaps of ``src[lo:hi]`` as (start, end, follows_regex), descending into templates."""
    s = src[lo:hi]
    spans, dead = _scan(s)
    regex_ends = {b for a, b in dead if s[a] == "/" and s[a + 1 : a + 2] not in ("/", "*")}
    pos = 0
    for a, b in _merged(spans, dead, len(s)):
        if a > pos:
            out.append((lo + pos, lo + a, pos in regex_ends))
        if s[a] == "`":
            _template_exprs(src, lo + a, lo + b, out)
        pos = b
    if pos < len(s):
        out.append((lo + pos, hi, pos in regex_ends))


def _drop_protected(
    gaps: list[tuple[int, int, bool]], lines: list[tuple[int, int]]
) -> list[tuple[int, int, bool]]:
    """``gaps`` with every part inside a protected line range cut away."""
    if not lines:
        return gaps
    starts = [a for a, _ in lines]
    out: list[tuple[int, int, bool]] = []
    for a, b, after_regex in gaps:
        i = max(bisect_right(starts, a) - 1, 0)
        cur = a
        while i < len(lines) and lines[i][0] < b:
            ls, le = lines[i]
            if le > cur:
                if ls > cur:
                    out.append((cur, ls, after_regex and cur == a))
                cur = max(cur, le)
            i += 1
        if cur < b:
            out.append((cur, b, after_regex and cur == a))
    return out


def _strip_code_spaces(code: str) -> str:
    """Apply the token-joining rule only at the start of each whitespace run."""
    parts: list[str] = []
    start = 0
    for spaces in _LEAD_RUN.finditer(code):
        if _REMOVABLE.match(code, spaces.start()):
            parts.append(code[start:spaces.start()])
            start = spaces.end()
    if not parts:
        return code
    parts.append(code[start:])
    return "".join(parts)


_KEY_NAME = re.compile(r"[A-Za-z_$][\w$]*")


def unquote_keys(script: str, protected: Callable[[str], bool]) -> str:
    """``script`` with each quoted object-literal key that is a plain identifier written bare.

    A key is a literal right after `{` or `,` and right before `:`; `case 'a':`, a ternary branch and a call
    argument never match. Trap: `__proto__` keeps its quotes (bare, it sets the prototype), and a literal on a
    line ``protected`` accepts, or inside a template's `${ }`, is left alone.
    """
    spans, _dead = _scan(script)
    pieces: list[str] = []
    pos = 0
    for a, b in spans:
        if script[b : b + 1] != ":" or b - a < 3:
            continue
        name = script[a + 1 : b - 1]
        if name == "__proto__" or not _KEY_NAME.fullmatch(name):
            continue
        p = a - 1
        while p >= 0 and script[p] in " \t\n":
            p -= 1
        if p < 0 or script[p] not in "{,":
            continue
        eol = script.find("\n", b)
        if protected(script[script.rfind("\n", 0, a) + 1 : len(script) if eol < 0 else eol]):
            continue
        pieces.append(script[pos:a])
        pieces.append(name)
        pos = b
    if not pieces:
        return script
    pieces.append(script[pos:])
    return "".join(pieces)


def minify_code(script: str, protected: Callable[[str], bool]) -> str:
    """``script`` with each removable code-mode space run dropped; a line ``protected`` accepts is returned verbatim."""
    n = len(script)
    lines: list[tuple[int, int]] = []
    off = 0
    for line in script.split("\n"):
        end = off + len(line)
        if (" " in line or "\t" in line) and protected(line):
            lines.append((off, end))
        off = end + 1
    gaps: list[tuple[int, int, bool]] = []
    _gaps(script, 0, n, gaps)
    pieces: list[str] = []
    pos = 0
    for a, b, after_regex in _drop_protected(gaps, lines):
        g = script[a:b]
        if " " not in g and "\t" not in g:
            continue
        keep = ""
        if after_regex:
            m = _LEAD_RUN.match(g)
            if m and _IDENT_CHAR.match(g, m.end()):
                keep = m.group()
        left = script[a + len(keep) - 1] if a + len(keep) else "\n"
        right = script[b] if b < n else "\n"
        left, right = ("\n" if c in " \t" else c for c in (left, right))
        body = g[len(keep) :]
        cut = _strip_code_spaces(left + body + right)
        if cut[0] != left or cut[-1] != right:
            continue
        pieces.append(script[pos:a])
        pieces.append(keep + cut[1:-1])
        pos = b
    pieces.append(script[pos:])
    return "".join(pieces)
