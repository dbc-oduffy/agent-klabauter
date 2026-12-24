"""Byte spans of wire-value literals in a `.py` file that the publish name-scrub must keep."""

from __future__ import annotations

import ast
import re
import sys
import tokenize
from collections.abc import Iterator
from functools import lru_cache

from coordinator_core.hooks import oss_operative_strings as _oss

_LINE_BREAK = re.compile(r'\r\n|\r|\n')
_FSTRING_MIDDLE = getattr(tokenize, 'FSTRING_MIDDLE', None)

_advisories_emitted: set[str] = set()

# invariant: the private content repo's name is never a wire literal (PM 2026-11-30); published code
# resolves it at run time through `_fleet_names.doctrine_repo_name`.
_PRIVATE_CONTENT_REPO = re.compile('doe' + '[-_ ]?' + 'claude', re.IGNORECASE)


def kept_sibling_names() -> tuple[str, ...]:
    """`SIBLING_REPO_NAMES` a publish keeps as whole-value constants: all but the private content repo."""
    return tuple(n for n in _oss.SIBLING_REPO_NAMES if n and not _PRIVATE_CONTENT_REPO.fullmatch(n))


def _advise(key: str, message: str) -> None:
    if key not in _advisories_emitted:
        _advisories_emitted.add(key)
        print(f'wire_literals: WARNING: {message}', file=sys.stderr)


@lru_cache(maxsize=1)
def _server_needles() -> tuple[tuple[str, ...], tuple[str, ...]]:
    """`(prefixes, bare_names)`: `mcp__<server>__` prefixes from the topology and each bare server name."""
    prefixes = _oss.mcp_tool_prefixes()
    if not prefixes:
        _advise('no-prefixes', 'mcp_tool_prefixes() is empty; MCP tool names are not kept by this publish')
    names = {p.removeprefix('mcp__').removesuffix('__') for p in prefixes}
    return (
        tuple(sorted((p for p in prefixes if p), key=lambda s: (-len(s), s))),
        tuple(sorted((n for n in names if n), key=lambda s: (-len(s), s))),
    )


def _same_module(site: str, rel_path: str) -> bool:
    # trap: a publish row's sweep can hand a row-relative path (dest_prefix "") or a
    # staging-prefixed one, so the site matches on a whole-segment suffix either way.
    # trap: a mirror row hands `publish-staging-<rand>/<row-relative tail>`, which is
    # neither a suffix of the site nor ends with it, so the staging head is dropped first.
    parts = rel_path.split('/')
    # trap: publish.py names a staging dir `.<dest name>.publish-staging-p<pid>-<rand>`, so the
    # marker can sit mid-segment, not only at its start.
    staged = [i for i, part in enumerate(parts) if 'publish-staging-' in part]
    if staged and staged[-1] + 1 < len(parts):
        rel_path = '/'.join(parts[staged[-1] + 1:])
    return site == rel_path or site.endswith('/' + rel_path) or rel_path.endswith('/' + site)


def sites_for_path(rel_path: str) -> list[tuple[str, str]]:
    """`(constant_name, literal)` rows of `WIRE_CONSTANT_SITES` for `rel_path`."""
    rel_path = rel_path.replace('\\', '/')
    if '/' not in rel_path:
        return [(c, lit) for p, c, lit in _oss.WIRE_CONSTANT_SITES if p == rel_path]
    return [(c, lit) for p, c, lit in _oss.WIRE_CONSTANT_SITES if _same_module(p, rel_path)]


def _line_starts(text: str) -> list[int]:
    return [0] + [m.end() for m in _LINE_BREAK.finditer(text)]


def _node_range(node: ast.AST, starts: list[int], lines: list[str]) -> tuple[int, int]:
    def offset(lineno: int, col: int) -> int:
        line = lines[lineno - 1]
        return starts[lineno - 1] + len(line.encode('utf-8')[:col].decode('utf-8', 'ignore'))

    return offset(node.lineno, node.col_offset), offset(node.end_lineno, node.end_col_offset)


def _docstring_ranges(tree: ast.AST, starts: list[int], lines: list[str]) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            first = node.body[0] if node.body else None
            if (
                isinstance(first, ast.Expr)
                and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)
            ):
                out.append(_node_range(first, starts, lines))
    return out


def _site_value_ranges(
    tree: ast.Module, constants: set[str], starts: list[int], lines: list[str],
) -> dict[str, list[tuple[int, int]]]:
    out: dict[str, list[tuple[int, int]]] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign):
            names = [t.id for t in node.targets if isinstance(t, ast.Name)]
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names = [node.target.id]
        else:
            continue
        if node.value is None:
            continue
        for name in names:
            if name in constants:
                out.setdefault(name, []).append(_node_range(node.value, starts, lines))
    return out


def _occurrences(text: str, needle: str, lo: int, hi: int) -> Iterator[tuple[int, int]]:
    pos = text.find(needle, lo, hi)
    while pos != -1:
        yield pos, pos + len(needle)
        pos = text.find(needle, pos + len(needle), hi)


_CONCERNS_LIST = re.compile(r'\bconcerns\s*=\s*\[([^\]\n]*)\]')
_LIST_MEMBER = re.compile(r'"[^"\n]*"|\'[^\'\n]*\'')


def embedded_list_member_spans(rel_path: str, text: str) -> list[tuple[int, int]]:
    """`(start, end)` offsets in `text` of each quoted member of a `concerns = [...]` list that
    sits inside a larger string literal of a `.py` file (a TOML fixture body). A string constant that is itself the whole quoted value never yields a span; an
    untokenizable file yields none."""
    if not rel_path.endswith('.py') or '[' not in text:
        return []
    starts = _line_starts(text)
    pieces = [text[a:b] for a, b in zip(starts, starts[1:] + [len(text)])]
    try:
        tokens = list(tokenize.generate_tokens(iter(pieces).__next__))
    except (tokenize.TokenError, SyntaxError, ValueError, StopIteration):
        return []
    spans: list[tuple[int, int]] = []
    for tok in tokens:
        if tok.type != tokenize.STRING:
            continue
        lo = starts[tok.start[0] - 1] + tok.start[1]
        hi = starts[tok.end[0] - 1] + tok.end[1]
        body = text[lo:hi]
        for lst in _CONCERNS_LIST.finditer(body):
            base = lo + lst.start(1)
            spans.extend((base + m.start(), base + m.end()) for m in _LIST_MEMBER.finditer(lst.group(1)))
    return spans


def spans_for(rel_path: str, text: str) -> list[tuple[int, int]]:
    """Sorted, non-overlapping `(start, end)` offsets into `text` of wire literals.

    Only `.py` files yield spans. A span covers one literal's own occurrence inside a
    string constant: an `mcp__<server>__` prefix anywhere in a string or f-string literal
    part, a string constant whose whole value is a bare server name or a `kept_sibling_names`
    name, or a `WIRE_CONSTANT_SITES` literal inside its named module-level constant. A
    bare name inside prose never yields a span. Comments and docstrings never yield
    spans. A file that does not tokenize or parse yields no spans plus one stderr advisory.
    """
    if not rel_path.endswith('.py'):
        return []
    sites = sites_for_path(rel_path)
    prefixes, names = _server_needles()
    siblings = kept_sibling_names()
    whole_values = {*names, *siblings}
    needles = [*prefixes, *names, *siblings, *(lit for _, lit in sites)]
    if not any(n in text for n in needles):
        return []

    lines = _LINE_BREAK.split(text)
    starts = _line_starts(text)
    pieces = [text[a:b] for a, b in zip(starts, starts[1:] + [len(text)])]
    try:
        tree = ast.parse(text)
        tokens = list(tokenize.generate_tokens(iter(pieces).__next__))
    except (SyntaxError, tokenize.TokenError, ValueError, StopIteration) as exc:
        _advise(f'unparsable:{rel_path}', f'{rel_path} did not tokenize ({exc}); no wire spans')
        return []

    docstrings = _docstring_ranges(tree, starts, lines)
    constants = {c for c, _ in sites}
    site_ranges = _site_value_ranges(tree, constants, starts, lines) if constants else {}
    literals_by_constant: dict[str, list[str]] = {}
    for constant, literal in sites:
        literals_by_constant.setdefault(constant, []).append(literal)

    spans: list[tuple[int, int]] = []
    for tok in tokens:
        if tok.type != tokenize.STRING and tok.type != _FSTRING_MIDDLE:
            continue
        lo = starts[tok.start[0] - 1] + tok.start[1]
        hi = starts[tok.end[0] - 1] + tok.end[1]
        if any(d0 <= lo and hi <= d1 for d0, d1 in docstrings):
            continue
        for needle in prefixes:
            spans.extend(_occurrences(text, needle, lo, hi))
        if tok.type == tokenize.STRING:
            try:
                value = ast.literal_eval(text[lo:hi])
            except (ValueError, SyntaxError):
                value = None
            if isinstance(value, str) and value in whole_values:
                spans.extend(_occurrences(text, value, lo, hi))
        for constant, ranges in site_ranges.items():
            if any(r0 <= lo and hi <= r1 for r0, r1 in ranges):
                for literal in literals_by_constant[constant]:
                    spans.extend(_occurrences(text, literal, lo, hi))

    merged: list[tuple[int, int]] = []
    for start, end in sorted(set(spans)):
        if merged and start < merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged
