"""Keep only the top-level JS helper declarations a script body references, directly or through other helpers.

Pure Python, no JS parser: identifiers are scanned in code text with string literals, comments and
regex literals blanked (template `${...}` expressions stay scanned), and the kept set grows to a
fixpoint over references between helpers.
"""
from __future__ import annotations

import re
from typing import Iterable

_IDENT = re.compile(r"[A-Za-z_$][\w$]*")
_DECL_KEYWORDS = ("const", "let", "var")
#: trap: a `/` after one of these (or at the start) opens a regex literal, not a division.
_REGEX_PREV = set("(,=:[!&|?{};+-*%<>~^") | {""}
_REGEX_PREV_WORDS = {"return", "typeof", "case", "in", "of", "delete", "void", "throw", "await", "yield", "new"}


def _skip_string(src: str, i: int, quote: str) -> int:
    i += 1
    while i < len(src):
        c = src[i]
        if c == "\\":
            i += 2
            continue
        if c == quote or (c == "\n" and quote != "`"):
            return i + 1
        i += 1
    return i


def _code_text(src: str) -> str:
    """``src`` with string, comment and regex literal contents replaced by a ` 0 ` operand (so a following `/` reads as division); `${...}` bodies of templates kept."""
    out: list[str] = []
    n = len(src)
    i = 0
    while i < n:
        c = src[i]
        if c in "'\"":
            j = _skip_string(src, i, c)
            out.append(" 0 ")
            i = j
        elif c == "`":
            i = _template(src, i, out)
            out.append(" 0 ")
        elif src.startswith("//", i):
            j = src.find("\n", i)
            i = n if j < 0 else j
        elif src.startswith("/*", i):
            j = src.find("*/", i + 2)
            i = n if j < 0 else j + 2
        elif c == "/" and _regex_allowed("".join(out)):
            i = _skip_regex(src, i)
            out.append(" 0 ")
        else:
            out.append(c)
            i += 1
    return "".join(out)


def _template(src: str, i: int, out: list[str]) -> int:
    """Consume the template literal at ``src[i]``; append its `${}` expressions as code; return the index past it."""
    n = len(src)
    out.append(" ")
    i += 1
    while i < n:
        c = src[i]
        if c == "\\":
            i += 2
        elif c == "`":
            return i + 1
        elif src.startswith("${", i):
            depth = 1
            j = i + 2
            start = j
            while j < n and depth:
                d = src[j]
                if d in "'\"":
                    j = _skip_string(src, j, d)
                    continue
                if d == "`":
                    inner: list[str] = []
                    j = _template(src, j, inner)
                    continue
                if d == "{":
                    depth += 1
                elif d == "}":
                    depth -= 1
                j += 1
            out.append(" ")
            out.append(_code_text(src[start : j - 1]))
            out.append(" ")
            i = j
        else:
            i += 1
    return i


def _regex_allowed(prev_code: str) -> bool:
    stripped = prev_code.rstrip()
    if not stripped:
        return True
    last = stripped[-1]
    if last in _REGEX_PREV:
        return True
    m = re.search(r"[A-Za-z_$][\w$]*$", stripped)
    return bool(m and m.group(0) in _REGEX_PREV_WORDS)


def _skip_regex(src: str, i: int) -> int:
    n = len(src)
    j = i + 1
    in_class = False
    while j < n:
        c = src[j]
        if c == "\\":
            j += 2
            continue
        if c == "\n":
            return i + 1
        if c == "[":
            in_class = True
        elif c == "]":
            in_class = False
        elif c == "/" and not in_class:
            j += 1
            while j < n and (src[j].isalnum() or src[j] == "_"):
                j += 1
            return j
        j += 1
    return i + 1


def _references(code: str) -> set[str]:
    """Identifiers read in ``code``; a member name after `.` is not a reference (the spread `...` is not a member dot)."""
    found: set[str] = set()
    for m in _IDENT.finditer(code):
        k = m.start() - 1
        while k >= 0 and code[k] in " \t\r\n":
            k -= 1
        if k >= 0 and code[k] == "." and not code.startswith("...", k - 2):
            continue
        found.add(m.group(0))
    return found


def declared_names(helper: str) -> set[str]:
    """Top-level names ``helper`` declares: `function`/`async function` names and each `const`/`let`/`var` declarator."""
    code = _code_text(helper)
    names: set[str] = set()
    depth = 0
    i = 0
    n = len(code)
    while i < n:
        c = code[i]
        if c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
        elif depth == 0 and (c.isalpha() or c in "_$") and (i == 0 or not (code[i - 1].isalnum() or code[i - 1] in "_$.")):
            m = _IDENT.match(code, i)
            word = m.group(0)
            end = m.end()
            if word == "function":
                nm = re.compile(r"\s*\*?\s*([A-Za-z_$][\w$]*)").match(code, end)
                if nm:
                    names.add(nm.group(1))
            elif word in _DECL_KEYWORDS:
                names.update(_declarators(code, end))
            i = end
            continue
        i += 1
    return names


def _declarators(code: str, start: int) -> set[str]:
    """Names bound by the declaration whose keyword ends at ``start``: the first, and each after a depth-0 comma that is followed by `name =`."""
    names: set[str] = set()
    first = re.compile(r"\s*([A-Za-z_$][\w$]*)").match(code, start)
    if first:
        names.add(first.group(1))
    depth = 0
    i = start
    n = len(code)
    after = re.compile(r"\s*([A-Za-z_$][\w$]*)\s*=(?!=)")
    while i < n:
        c = code[i]
        if c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
            if depth < 0:
                break
        elif depth == 0 and c == ";":
            break
        elif depth == 0 and c == ",":
            m = after.match(code, i + 1)
            if m:
                names.add(m.group(1))
        i += 1
    return names


def prune(helpers: Iterable[str], body: str) -> list[str]:
    """The ``helpers`` (top-level declaration texts, in order) that ``body`` references, plus every helper those reference, to a fixpoint.

    A name inside a string literal, comment or regex literal is not a reference. A helper declaring no
    recognised name is kept, since its use cannot be ruled out.
    """
    items = list(helpers)
    declared = [declared_names(h) for h in items]
    refs = [_references(_code_text(h)) for h in items]
    wanted = _references(_code_text(body))
    keep = [not d for d in declared]
    for idx, k in enumerate(keep):
        if k:
            wanted |= refs[idx]
    changed = True
    while changed:
        changed = False
        for idx, names in enumerate(declared):
            if keep[idx] or not (names & wanted):
                continue
            keep[idx] = True
            wanted |= refs[idx]
            changed = True
    return [h for h, k in zip(items, keep) if k]
