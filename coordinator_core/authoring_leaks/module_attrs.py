"""Alias-binding and attribute-read scan: which `alias.name` reads in a .py file go through a first-party module import.

Pure: every function takes text or a parsed tree; no git, no file reads, no spawn.
`module_aliases` is a regex prefilter and never calls `ast.parse`, so a commit that reads no alias
pays no parse. `attribute_refs` is the AST confirmation.

Invariants and traps:
- An alias also bound by anything other than an import (assignment, def/class, parameter,
  for/with/except/comprehension target, global/nonlocal, match capture) yields no refs at all.
  Shadowing is excluded, never resolved.
- `import a.b` binds `a`, not `a.b`: `module_aliases` maps `a` to `{a, a.b}` and a read `a.b.f`
  resolves to module `a.b`, attribute `f` (longest imported dotted prefix, one attribute hop).
- `from p import m` binds `m` to the candidate module `p.m`; whether `p.m` is a module file is the
  caller's question.
- The true branch of an `if TYPE_CHECKING:` binds nothing; its `else` does.
"""

from __future__ import annotations

import ast
import re
from typing import Iterator, NamedTuple

from coordinator_core.pyimports import (
    import_test_is_type_checking,
    module_name_for_file,
    resolve_relative_module,
)


class AttrRef(NamedTuple):
    """One `alias.name` read: `alias` is the local name, `module` the absolute dotted module it is
    bound to, `name` the attribute read, `lineno` the 1-based line of the first such read."""

    alias: str
    module: str
    name: str
    lineno: int


_IMPORT_STMT = re.compile(r"^(\s*)import\s+(.+)$")
_FROM_STMT = re.compile(r"^(\s*)from\s+(\.*)([\w.]*)\s+import\s*(.*)$")
_TC_IF = re.compile(r"^(\s*)if\s+(?:[\w.]*\.)?TYPE_CHECKING\s*:")
_AS_ITEM = re.compile(r"^([\w.]+)(?:\s+as\s+(\w+))?$")

_STMT_LISTS = frozenset(("body", "orelse", "finalbody", "handlers", "cases"))


def walk_nodes(tree: ast.AST) -> "list[ast.AST]":
    """`list(ast.walk(tree))` (same order), without its per-node generators."""
    nodes: "list[ast.AST]" = [tree]
    for node in nodes:  # grows while iterated: breadth first
        for field in node._fields:
            value = getattr(node, field, None)
            if value.__class__ is list:
                nodes.extend([v for v in value if isinstance(v, ast.AST)])
            elif isinstance(value, ast.AST):
                nodes.append(value)
    return nodes


def _preorder(tree: ast.AST) -> "list[ast.AST]":
    """Every node of `tree` in source pre-order (`ast.NodeVisitor` visit order)."""
    out: "list[ast.AST]" = []
    stack: "list[ast.AST]" = [tree]
    while stack:
        node = stack.pop()
        out.append(node)
        kids: "list[ast.AST]" = []
        for field in node._fields:
            value = getattr(node, field, None)
            if value.__class__ is list:
                kids.extend([v for v in value if isinstance(v, ast.AST)])
            elif isinstance(value, ast.AST):
                kids.append(value)
        kids.reverse()
        stack.extend(kids)
    return out


def statements(tree: ast.AST, skip_type_checking: bool = False) -> "Iterator[ast.AST]":
    """Every statement-level node of `tree` (handlers and match cases included), never entering an expression.
    `skip_type_checking` leaves out the true branch of an `if TYPE_CHECKING:`."""
    stack: "list[ast.AST]" = [tree]
    while stack:
        node = stack.pop()
        yield node
        if skip_type_checking and isinstance(node, ast.If) and import_test_is_type_checking(node.test):
            stack.extend(reversed(node.orelse))
            continue
        kids: "list[ast.AST]" = []
        for field in node._fields:
            if field in _STMT_LISTS:
                value = getattr(node, field, None)
                if value.__class__ is list:
                    kids.extend(value)
        stack.extend(reversed(kids))


def _strip_comment(line: str) -> str:
    return line.split("#", 1)[0].rstrip()


def _indent_of(line: str) -> int:
    return len(line) - len(line.lstrip())


def _from_target(rel: str, level: int, module: str) -> "str | None":
    if level == 0:
        return module or None
    current = module_name_for_file(rel)
    is_package = rel.replace("\\", "/").endswith("__init__.py")
    return resolve_relative_module(module, level, current, is_package)


def module_aliases(text: str, rel: str) -> "dict[str, frozenset[str]]":
    """Regex scan, no ast.parse: {local name: absolute dotted modules an import in `text` may bind it to}."""
    found: "dict[str, set[str]]" = {}
    lines = text.splitlines()
    tc_indent: "int | None" = None
    i = 0
    while i < len(lines):
        raw = lines[i]
        i += 1
        code = _strip_comment(raw)
        if not code.strip():
            continue
        indent = _indent_of(code)
        if tc_indent is not None:
            if indent > tc_indent:
                continue
            tc_indent = None
        tc = _TC_IF.match(code)
        if tc:
            tc_indent = len(tc.group(1))
            continue
        m = _IMPORT_STMT.match(code)
        if m:
            body = m.group(2)
            while body.endswith("\\") and i < len(lines):
                body = body[:-1] + " " + _strip_comment(lines[i])
                i += 1
            for item in body.split(","):
                am = _AS_ITEM.match(item.strip())
                if not am:
                    continue
                dotted, alias = am.group(1), am.group(2)
                if alias:
                    found.setdefault(alias, set()).add(dotted)
                else:
                    root = dotted.split(".", 1)[0]
                    bucket = found.setdefault(root, set())
                    bucket.add(root)
                    bucket.add(dotted)
            continue
        f = _FROM_STMT.match(code)
        if f:
            dots, module, rest = f.group(2), f.group(3), f.group(4)
            while (rest.lstrip().startswith("(") and ")" not in rest) or rest.endswith("\\"):
                if i >= len(lines):
                    break
                rest = (rest[:-1] if rest.endswith("\\") else rest) + " " + _strip_comment(lines[i])
                i += 1
            rest = rest.replace("(", " ").replace(")", " ")
            base = _from_target(rel, len(dots), module)
            if base is None:
                continue
            for item in rest.split(","):
                am = _AS_ITEM.match(item.strip())
                if not am or am.group(1) == "*" or "." in am.group(1):
                    continue
                local = am.group(2) or am.group(1)
                found.setdefault(local, set()).add(f"{base}.{am.group(1)}")
    return {alias: frozenset(mods) for alias, mods in found.items()}


def _import_bindings(tree: ast.AST, rel: str) -> "tuple[dict[str, set[str]], dict[str, set[str]]]":
    """`(direct, plain)`: alias -> candidate modules, over the imports outside a TYPE_CHECKING true branch."""
    direct: "dict[str, set[str]]" = {}
    plain: "dict[str, set[str]]" = {}
    for node in statements(tree, skip_type_checking=True):
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.asname:
                    direct.setdefault(a.asname, set()).add(a.name)
                else:
                    root = a.name.split(".", 1)[0]
                    plain.setdefault(root, {root}).add(a.name)
        elif isinstance(node, ast.ImportFrom):
            base = _from_target(rel, node.level or 0, node.module or "")
            for a in node.names:
                if a.name == "*" or base is None:
                    continue
                direct.setdefault(a.asname or a.name, set()).add(f"{base}.{a.name}")
    return direct, plain


def _other_bindings(nodes: "list[ast.AST]") -> "set[str]":
    """Every name bound by anything other than an import."""
    other: "set[str]" = set()
    for node in nodes:
        kind = node.__class__
        if kind is ast.Name:
            if node.ctx.__class__ is not ast.Load:
                other.add(node.id)
        elif kind is ast.arg:
            other.add(node.arg)
        elif kind in (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef):
            other.add(node.name)
        elif kind in (ast.ExceptHandler, ast.MatchAs, ast.MatchStar):
            if node.name:
                other.add(node.name)
        elif kind in (ast.Global, ast.Nonlocal):
            other.update(node.names)
        elif kind is ast.MatchMapping:
            if node.rest:
                other.add(node.rest)
    return other


def _chain(node: ast.expr) -> "list[str] | None":
    parts: "list[str]" = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    parts.append(node.id)
    parts.reverse()
    return parts


def attribute_refs(tree: ast.AST, rel: str) -> "list[AttrRef]":
    """Load-context `alias.name` reads whose alias an import in `tree` binds to a dotted module."""
    direct, plain = _import_bindings(tree, rel)
    if not (direct or plain):
        return []
    nodes = _preorder(tree)
    other = _other_bindings(nodes)
    refs: "dict[tuple[str, str, str], int]" = {}
    inner: "set[int]" = set()  # attributes below a chain already read as a whole
    for node in nodes:
        if node.__class__ is not ast.Attribute or node.ctx.__class__ is not ast.Load or id(node) in inner:
            continue
        parts = _chain(node)
        if parts is None:
            continue
        below = node.value
        while isinstance(below, ast.Attribute):
            inner.add(id(below))
            below = below.value
        root = parts[0]
        if root in other:
            continue
        for module in direct.get(root, ()):
            refs.setdefault((root, module, parts[1]), node.lineno)
        imported = plain.get(root)
        if imported:
            k = 0
            for j in range(len(parts) - 1):
                if ".".join(parts[: j + 1]) in imported:
                    k = j
            refs.setdefault((root, ".".join(parts[: k + 1]), parts[k + 1]), node.lineno)
    out = [AttrRef(a, m, n, ln) for (a, m, n), ln in refs.items()]
    out.sort(key=lambda r: r.lineno)
    return out
