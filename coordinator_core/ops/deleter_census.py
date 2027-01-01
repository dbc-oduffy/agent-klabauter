"""deleter_census: every production function that deletes or moves files, and its class in
`deleter_registry.json`.

A function counts when it calls a delete or move primitive, runs `git rm|mv|clean|worktree remove`,
or calls a helper that deletes a path the caller passes in (followed through imports, into
`benchmarks/` too). Each is registered `run-deleter` (must read the keep list, `kept_runs`) or
`exempt` with a reason. Run: `python -m coordinator_core.ops.deleter_census`; exit 1 on a function
missing from the registry, a registry entry no function answers to, or a bad entry.
"""
from __future__ import annotations

import argparse
import ast
import json
import os
import re
import sys
from pathlib import Path
from typing import Iterator, Optional

ROOTS = ("coordinator_core", "coordinator/bin", "coordinator/lib", "bin")
REGISTRY_REL = "coordinator_core/ops/deleter_registry.json"
CLASSES = ("run-deleter", "exempt")

_SKIP_DIRS = {"tests", "testing", "__pycache__"}
_HELPER_ONLY_DIR = "benchmarks"
_PREFILTER = re.compile(
    rb"rmtree|unlink|rmdir|removedirs|rename|shutil\.move|os\.remove\b|os\.replace|\.replace\([^,\n]*\)|['\"](?:rm|mv|clean|worktree)['\"]"
)
_OS_CALLS = {"remove", "unlink", "rmdir", "removedirs", "rename", "renames", "replace"}
_SHUTIL_CALLS = {"rmtree", "move"}
_PATH_METHODS = {"unlink", "rmdir", "rename"}
_GIT_VERBS = {"rm", "mv", "clean"}
# invariant: `replace` is absent, so an atomic writer is not followed into its every caller.
_FOLLOWED = {"rmtree", "move", "remove", "unlink", "rmdir", "removedirs", "rename", "renames", "git"}

# trap: without the name filter, every function handing a repo root onward becomes a deleter.
_REMOVAL_NAME = re.compile(r"(?:remove|rmtree|delete|unlink)[a-z_]*$")
_Key = tuple[str, str]


class _Function:
    def __init__(self, params: set[str]) -> None:
        self.params = params
        self.kinds: set[str] = set()
        self.calls: list[tuple[_Key, set[str]]] = []
        self.follows = False


def _sources(root: Path) -> Iterator[tuple[str, bytes, bool]]:
    """`(relpath, bytes, is_caller)` for every non-test .py under the scan roots."""
    for top in ROOTS:
        for directory, dirs, files in os.walk(root / top):
            dirs[:] = sorted(d for d in dirs if d not in _SKIP_DIRS)
            rel_dir = Path(directory).relative_to(root).as_posix()
            caller = _HELPER_ONLY_DIR not in rel_dir.split("/")
            for name in sorted(files):
                if not name.endswith(".py") or name.startswith("test_") or name == "conftest.py":
                    continue
                with open(os.path.join(directory, name), "rb") as fh:
                    yield f"{rel_dir}/{name}", fh.read(), caller


def _module_path(dotted: str, importer: str, known: set[str]) -> Optional[str]:
    stem = dotted.replace(".", "/")
    for base in ("", importer.rsplit("/", 1)[0] + "/", "coordinator/lib/", "coordinator/bin/"):
        for candidate in (f"{base}{stem}.py", f"{base}{stem}/__init__.py"):
            if candidate in known:
                return candidate
    return None


def _imports(tree: ast.Module, rel: str, known: set[str]) -> tuple[dict[str, str], dict[str, _Key]]:
    """`(alias -> module path, imported name -> (module path, name))`."""
    modules: dict[str, str] = {}
    names: dict[str, _Key] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found = _module_path(alias.name, rel, known)
                if found:
                    modules[alias.asname or alias.name] = found
        elif isinstance(node, ast.ImportFrom):
            package = node.module or ""
            if node.level:
                parts = rel.split("/")[: -node.level]
                package = ".".join([*parts, package] if package else parts)
            for alias in node.names:
                local = alias.asname or alias.name
                submodule = _module_path(f"{package}.{alias.name}", rel, known)
                source = _module_path(package, rel, known)
                if submodule:
                    modules[local] = submodule
                elif source:
                    names[local] = (source, alias.name)
    return modules, names


def _dotted(node: ast.expr) -> str:
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return ""
    return ".".join([node.id, *reversed(parts)])


def _used(*nodes: ast.AST) -> set[str]:
    return {n.id for node in nodes for n in ast.walk(node) if isinstance(n, ast.Name)}


def _git_verb(node: ast.AST) -> bool:
    if isinstance(node, ast.Call):
        if "git" not in _dotted(node.func).lower():
            return False
        items = node.args
    elif isinstance(node, (ast.List, ast.Tuple)):
        items = node.elts
    else:
        return False
    words = [a.value for a in items if isinstance(a, ast.Constant) and isinstance(a.value, str)]
    if not isinstance(node, ast.Call) and "git" not in words:
        if not (words and words[0] in _GIT_VERBS | {"worktree"}):
            return False
        # trap: `("clean", "halted")` is a tuple of outcomes, not an argv; an argv has a flag or a path.
        flagged = any(word.startswith("-") for word in words)
        if not (flagged or words[0] == "worktree" or (words[0] != "clean" and len(words) < len(items))):
            return False
    return bool(_GIT_VERBS & set(words)) or ("worktree" in words and "remove" in words)


def _passed_primitives(node: ast.AST) -> set[str]:
    """Kinds of `os` / `shutil` delete primitives `node` hands on as a value, to be called elsewhere."""
    values: list[ast.expr] = []
    if isinstance(node, ast.Call):
        values = [*node.args, *(k.value for k in node.keywords)]
    elif isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
        values = [node.value]
    found: set[str] = set()
    for value in values:
        if isinstance(value, ast.Attribute):
            owner = _dotted(value.value)
            if (owner == "os" and value.attr in _OS_CALLS) or (owner == "shutil" and value.attr in _SHUTIL_CALLS):
                found.add(f"passes {value.attr}")
    return found


def _primitive(call: ast.Call, modules: dict[str, str], names: dict[str, _Key]) -> Optional[tuple[str, set[str]]]:
    """`(kind, names used in the target)` when `call` is a delete or move primitive."""
    func = call.func
    if isinstance(func, ast.Name):
        source = names.get(func.id)
        if source is None and func.id in ("rmtree",):
            return func.id, _used(*call.args[:1])
        return None
    if not isinstance(func, ast.Attribute):
        return None
    owner = _dotted(func.value)
    attr = func.attr
    if owner in ("os", "_os"):
        return (attr, _used(*call.args[:1])) if attr in _OS_CALLS else None
    if owner in ("shutil", "_shutil"):
        return (attr, _used(*call.args[:1])) if attr in _SHUTIL_CALLS else None
    if owner in modules:
        return None
    if attr in _PATH_METHODS:
        return attr, _used(func.value)
    # invariant: only Path.replace takes one positional argument; str takes two, datetime takes keywords.
    if attr == "replace" and len(call.args) == 1 and not call.keywords and owner != "dataclasses":
        return "replace", _used(func.value)
    return None


def _scan_module(rel: str, tree: ast.Module, known: set[str]) -> dict[str, _Function]:
    modules, names = _imports(tree, rel, known)
    local_defs = {n.name for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    found: dict[str, _Function] = {}

    def visit(node: ast.AST, qual: str, klass: str, params: set[str]) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            args = node.args
            every = [*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg]
            qual = f"{qual}.{node.name}" if qual else node.name
            params = {a.arg for a in every if a is not None} - {"self", "cls"}
        elif isinstance(node, ast.ClassDef):
            klass = f"{qual}.{node.name}" if qual else node.name
            qual = klass
        key = qual or "<module>"
        function = found.get(key) or found.setdefault(key, _Function(params))
        if _git_verb(node):
            function.kinds.add("git")
            words = _used(node)
            if words & function.params:
                function.follows = True
        function.kinds.update(_passed_primitives(node))
        if isinstance(node, ast.Call):
            primitive = _primitive(node, modules, names)
            if primitive:
                kind, used = primitive
                function.kinds.add(kind)
                if kind in _FOLLOWED and used & function.params:
                    function.follows = True
            else:
                callee: Optional[_Key] = None
                func = node.func
                if isinstance(func, ast.Name):
                    if func.id in names:
                        callee = names[func.id]
                    elif func.id in local_defs:
                        callee = (rel, func.id)
                elif isinstance(func, ast.Attribute):
                    owner = _dotted(func.value)
                    if owner in modules:
                        callee = (modules[owner], func.attr)
                    elif owner == "self" and klass:
                        callee = (rel, f"{klass}.{func.attr}")
                if callee:
                    function.calls.append((callee, _used(*node.args, *(k.value for k in node.keywords))))
        for child in ast.iter_child_nodes(node):
            visit(child, qual, klass, function.params if not isinstance(node, ast.ClassDef) else set())

    visit(tree, "", "", set())
    return found


def census(root: Path) -> dict[str, list[str]]:
    """`{"<relpath>::<function>": [kinds]}` for every production function that deletes or moves."""
    sources = {rel: (data, caller) for rel, data, caller in _sources(Path(root))}
    known = set(sources)
    scanned: dict[str, dict[str, _Function]] = {}

    def parse(rel: str) -> None:
        if rel not in scanned:
            scanned[rel] = _scan_module(rel, ast.parse(sources[rel][0], filename=rel), known)

    for rel, (data, _caller) in sources.items():
        if _PREFILTER.search(data):
            parse(rel)

    # invariant: a function handing its own parameter to a removal-named helper is a helper too, to any depth.
    helpers: set[_Key] = set()
    while True:
        new = {
            (rel, qual)
            for rel, functions in scanned.items()
            for qual, fn in functions.items()
            if (rel, qual) not in helpers
            and (fn.follows or any(
                callee in helpers and used & fn.params and _REMOVAL_NAME.search(callee[1])
                for callee, used in fn.calls
            ))
        }
        if not new:
            break
        helpers |= new
        wanted = re.compile(
            rb"\b(?:" + b"|".join(sorted({re.escape(q.rsplit(".", 1)[-1].encode()) for _, q in new})) + rb")\b"
        )
        for rel, (data, _caller) in sources.items():
            if rel not in scanned and wanted.search(data):
                parse(rel)

    result: dict[str, list[str]] = {}
    for rel, functions in scanned.items():
        if not sources[rel][1]:
            continue
        for qual, fn in functions.items():
            kinds = set(fn.kinds)
            kinds.update(f"via {c[0]}::{c[1]}" for c, _used_names in fn.calls if c in helpers)
            if kinds:
                result[f"{rel}::{qual}"] = sorted(kinds)
    return dict(sorted(result.items()))


def check(found: dict[str, list[str]], registry: dict) -> list[str]:
    """One line per fault between the census and the registry."""
    faults = [f"unregistered: {name}" for name in found if name not in registry]
    faults += [f"no such deleting function: {name}" for name in registry if name not in found]
    for name, entry in registry.items():
        if not isinstance(entry, dict) or entry.get("class") not in CLASSES:
            faults.append(f"bad class: {name}")
        elif entry["class"] == "exempt" and not str(entry.get("reason", "")).strip():
            faults.append(f"exempt without a reason: {name}")
        if "*" in name or "::" not in name:
            faults.append(f"not one function: {name}")
    return faults


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="deleter_census", description="List every deleting or moving function.")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--registry", type=Path, default=None)
    args = parser.parse_args(argv)
    path = args.registry or args.root / REGISTRY_REL
    try:
        registry = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"deleter_census: unreadable registry {path}: {exc}", file=sys.stderr)
        registry = {}
    found = census(args.root)
    for name, kinds in found.items():
        entry = registry.get(name)
        label = entry.get("class", "?") if isinstance(entry, dict) else "UNREGISTERED"
        print(f"{label}\t{name}\t{', '.join(kinds)}")
    faults = check(found, registry)
    for fault in faults:
        print(f"deleter_census: {fault}", file=sys.stderr)
    return 1 if faults else 0


if __name__ == "__main__":
    sys.exit(main())
