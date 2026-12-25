"""Every object the engine writes goes to the repository's shared store: git reads none from a linked
worktree's own git folder."""

from __future__ import annotations

import ast
from pathlib import Path

import coordinator_core

_ROOT = Path(coordinator_core.__file__).parent
_WRITERS = {"write_object", "_rewrite_head_spine", "_worktree_blob"}


def _name(node: ast.AST) -> str:
    return node.attr if isinstance(node, ast.Attribute) else node.id if isinstance(node, ast.Name) else ""


def _private(node: ast.AST) -> bool:
    return isinstance(node, ast.Call) and _name(node.func) == "resolve_git_dir"


def misplaced_writes(source: str) -> "list[int]":
    """Lines that hand an object writer `resolve_git_dir(...)` or a name bound to it."""
    out = []
    for fn in ast.walk(ast.parse(source)):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        nodes = list(ast.walk(fn))
        private = {
            _name(t) for n in nodes if isinstance(n, ast.Assign) and _private(n.value) for t in n.targets
        }
        for n in nodes:
            if not (isinstance(n, ast.Call) and n.args and _name(n.func) in _WRITERS):
                continue
            first = n.args[0]
            if _private(first) or _name(first) in private:
                out.append(n.lineno)
    return sorted(set(out))


def test_the_detector_sees_each_shape():
    assert misplaced_writes("def f(r):\n g = resolve_git_dir(r)\n write_object(g, b'blob', b'')\n") == [3]
    assert misplaced_writes("def f(r):\n write_object(m.resolve_git_dir(r), b'blob', b'')\n") == [2]
    assert misplaced_writes("def f(r):\n write_object(resolve_git_common_dir(r), b'blob', b'')\n") == []


def test_no_engine_module_writes_an_object_outside_the_shared_store():
    found = []
    for path in sorted(_ROOT.rglob("*.py")):
        rel = path.relative_to(_ROOT).as_posix()
        if "/tests/" in f"/{rel}" or path.name.startswith("test_") or rel.startswith("testing/"):
            continue
        source = path.read_text(encoding="utf-8")
        if any(w in source for w in _WRITERS):
            found += [f"{rel}:{line}" for line in misplaced_writes(source)]
    assert found == []
