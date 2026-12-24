"""Census of the param keys mutating op handlers read and repo callers send.

``python -m coordinator_core.contract.param_census [--family F] [--root DIR]...`` prints JSON per
mutating op. Static parse only: modules are imported to find handlers, no handler is run.
A key it cannot see is listed under ``unresolved`` only when the params object itself leaves
its sight; params built in variables by a caller are not visible.
"""

from __future__ import annotations

import argparse
import ast
import builtins
import inspect
import json
import os
import re
import sys
import textwrap
import warnings
from pathlib import Path
from typing import Callable, Iterable, Iterator, Optional

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SUFFIXES = (".py", ".md", ".js", ".ts", ".ps1")
_SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", ".pytest_cache"}
# Historical records and build output hold old request text no caller runs.
_SKIP_TOP = {"archive", "state", "scratch", "cross-repo", ".coordinator-local", "tasks", "build", "dist"}
_SKIP_REL = {"docs/plans", "docs/delivery", "docs/research"}
_HOOK_DOORS = {"dispatch_from_hook", "dispatch_ops_from_hook"}
_BENIGN = {
    "isinstance", "len", "set", "frozenset", "sorted", "list", "tuple", "bool", "type",
    "str", "repr", "print", "iter", "any", "all",
}
_DEFERRED = {"to_thread": 0, "partial": 0, "run_in_executor": 1}
_OP_TOKEN = re.compile(r"[a-z_0-9]+(?:\.[a-z_0-9]+)+")
_CLI = re.compile(
    r"coordinator-invoke[^\n]{0,200}?(?<![\w.])([a-z_0-9]+(?:\.[a-z_0-9]+)+)[\"']?[ \t]+"
    r"(?:--params-file[ \t]+-[ \t]+<<[ \t]*[\"']?\w+[\"']?[ \t]*\r?\n)?\\?[\"']?(?=\{)"
)
_METHOD = re.compile(r"[\"']?\bmethod[\"']?\s*:\s*[\"']([a-z_0-9.]+)[\"']\s*,\s*[\"']?params[\"']?\s*:\s*(?=\{)")

_trees: dict[str, ast.Module] = {}


def _tree(path: str) -> ast.Module:
    if path not in _trees:
        _trees[path] = ast.parse(Path(path).read_text(encoding="utf-8-sig"), filename=path)
    return _trees[path]


def _under(path: str, roots: list[Path]) -> bool:
    if not os.path.isfile(path):  # "<frozen ...>" would otherwise resolve under the cwd
        return False
    resolved = Path(path).resolve()
    return any(root in resolved.parents for root in roots)


def _function_node(func: Callable) -> Optional[ast.AST]:
    code = func.__code__
    for node in ast.walk(_tree(code.co_filename)):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == code.co_name:
            lines = {node.lineno, *(d.lineno for d in node.decorator_list)}
            if code.co_firstlineno in lines:
                return node
    return None


def _positional(node: ast.AST) -> list[str]:
    return [a.arg for a in (*node.args.posonlyargs, *node.args.args)]


class _Census:
    def __init__(self, roots: list[Path]) -> None:
        self.roots = roots
        self.reads: set[str] = set()
        self.unresolved: list[str] = []
        self._seen: set[tuple] = set()

    def note(self, func: Callable, node: ast.AST, what: str) -> None:
        entry = f"{func.__code__.co_filename}:{node.lineno}: {what}"
        if entry not in self.unresolved:
            self.unresolved.append(entry)

    def follow(self, func: Callable, node: ast.AST, name: str) -> None:
        """Collect what *node*, a def in *func*'s module, reads from parameter *name*."""
        key = (func.__code__.co_filename, node.lineno, name)
        if key in self._seen:
            return
        self._seen.add(key)
        aliases = self._aliases(node, {name})
        loops = self._loop_keys(func, node)
        imports, local_defs = {}, {}
        for child in ast.walk(node):
            if isinstance(child, (ast.Import, ast.ImportFrom)):
                for alias in child.names:
                    imports[alias.asname or alias.name.split(".")[0]] = (child, alias)
            elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) and child is not node:
                local_defs[child.name] = child

        # A name rebound to payload_of(...) holds the inner event from there on, not params.
        unwrapped: dict[str, int] = {}
        for child in ast.walk(node):
            if isinstance(child, ast.Assign) and isinstance(child.value, ast.Call):
                callee = child.value.func
                if getattr(callee, "attr", getattr(callee, "id", "")).endswith("payload_of"):
                    for target in child.targets:
                        if isinstance(target, ast.Name):
                            unwrapped[target.id] = child.end_lineno

        def is_alias(expr) -> bool:
            if isinstance(expr, ast.Name) and expr.lineno > unwrapped.get(expr.id, expr.lineno):
                return False
            return self._is_alias(expr, aliases)

        def take(expr, site) -> None:
            if isinstance(expr, ast.Constant):
                if isinstance(expr.value, str):
                    self.reads.add(expr.value)
            elif isinstance(expr, ast.Name) and expr.id in loops:
                self.reads.update(loops[expr.id])
            elif isinstance(expr, ast.Name) and isinstance(func.__globals__.get(expr.id), str):
                self.reads.add(func.__globals__[expr.id])
            else:
                self.note(func, site, f"non-literal key {ast.unparse(expr)}")

        for child in ast.walk(node):
            if isinstance(child, ast.Subscript) and isinstance(child.ctx, ast.Load) and is_alias(child.value):
                take(child.slice, child)
            elif isinstance(child, ast.Compare) and isinstance(child.ops[0], (ast.In, ast.NotIn)):
                if is_alias(child.comparators[0]):
                    take(child.left, child)
            elif isinstance(child, ast.Call):
                self._call(func, child, is_alias, take, imports, local_defs)
            elif isinstance(child, (ast.Dict, ast.List, ast.Tuple, ast.Return)):
                if isinstance(child, ast.Dict):
                    held = [v for k, v in zip(child.keys, child.values) if k is not None]
                elif isinstance(child, ast.Return):
                    held = [child.value]
                else:
                    held = child.elts
                if any(isinstance(v, ast.Name) and is_alias(v) for v in held):
                    self.note(func, child, "params object stored or returned")

    @staticmethod
    def _is_alias(expr, aliases: set[str]) -> bool:
        rec = lambda e: _Census._is_alias(e, aliases)  # noqa: E731
        if isinstance(expr, ast.Name):
            return expr.id in aliases
        if isinstance(expr, ast.BoolOp):
            return any(rec(v) for v in expr.values)
        if isinstance(expr, ast.IfExp):
            return rec(expr.body) or rec(expr.orelse)
        if isinstance(expr, ast.NamedExpr):
            return rec(expr.value)
        if isinstance(expr, ast.Dict):
            return any(k is None and rec(v) for k, v in zip(expr.keys, expr.values))
        if isinstance(expr, ast.Call):
            target = expr.func
            if isinstance(target, ast.Name) and target.id in ("dict", "cast") and expr.args:
                return rec(expr.args[-1])
            if isinstance(target, ast.Attribute) and target.attr in ("copy", "deepcopy"):
                return rec(expr.args[0]) if expr.args else rec(target.value)
        return False

    def _aliases(self, node: ast.AST, aliases: set[str]) -> set[str]:
        while True:
            before = len(aliases)
            for child in ast.walk(node):
                if isinstance(child, ast.Assign):
                    targets, value = child.targets, child.value
                elif isinstance(child, (ast.AnnAssign, ast.NamedExpr)):
                    targets, value = [child.target], child.value
                else:
                    continue
                if value is not None and self._is_alias(value, aliases):
                    aliases.update(t.id for t in targets if isinstance(t, ast.Name))
            if len(aliases) == before:
                return aliases

    @staticmethod
    def _loop_keys(func: Callable, node: ast.AST) -> dict[str, set[str]]:
        found: dict[str, set[str]] = {}
        for child in ast.walk(node):
            if not isinstance(child, (ast.For, ast.AsyncFor, ast.comprehension)):
                continue
            if not isinstance(child.target, ast.Name):
                continue
            source = child.iter
            if isinstance(source, (ast.Tuple, ast.List, ast.Set)):
                values = [getattr(e, "value", None) for e in source.elts]
            elif isinstance(source, ast.Name):
                held = func.__globals__.get(source.id)
                values = list(held) if isinstance(held, (tuple, list, set, frozenset)) else []
            else:
                continue
            if values and all(isinstance(v, str) for v in values):
                found.setdefault(child.target.id, set()).update(values)
        return found

    def _resolve(self, func: Callable, expr, imports: dict) -> object:
        if isinstance(expr, ast.Attribute):
            owner = self._resolve(func, expr.value, imports)
            return getattr(owner, expr.attr, None) if owner is not None else None
        if not isinstance(expr, ast.Name):
            return None
        if expr.id in imports:
            statement, alias = imports[expr.id]
            try:
                if isinstance(statement, ast.Import):
                    name = alias.name if alias.asname else alias.name.split(".")[0]
                    return __import__(alias.name, fromlist=["_"]) if alias.asname else __import__(name)
                module = "." * statement.level + (statement.module or "")
                package = func.__globals__.get("__package__")
                owner = __import__("importlib").import_module(module, package)
                if hasattr(owner, alias.name):
                    return getattr(owner, alias.name)
                return __import__("importlib").import_module(f"{owner.__name__}.{alias.name}")
            except ImportError:
                return None
        free = func.__code__.co_freevars
        if expr.id in free:
            try:
                return func.__closure__[free.index(expr.id)].cell_contents
            except ValueError:
                return None
        return func.__globals__.get(expr.id, getattr(builtins, expr.id, None))

    def _call(self, func, call, is_alias, take, imports, local_defs) -> None:
        target = call.func
        if isinstance(target, ast.Attribute) and is_alias(target.value):
            if target.attr in ("get", "pop", "setdefault", "__getitem__") and call.args:
                take(call.args[0], call)
            elif target.attr in ("items", "values"):
                self.note(func, call, f"params.{target.attr}()")
            return
        args = list(call.args)
        name = getattr(target, "attr", getattr(target, "id", ""))
        if name in _DEFERRED and len(args) > _DEFERRED[name]:
            target, args = args[_DEFERRED[name]], args[_DEFERRED[name] + 1:]
            name = getattr(target, "attr", getattr(target, "id", ""))
        passed = [
            (i, None, a) for i, a in enumerate(args)
            if is_alias(a.value if isinstance(a, ast.Starred) else a)
        ]
        passed += [(None, k.arg, k.value) for k in call.keywords if is_alias(k.value)]
        if not passed:
            return
        if name == "payload_of":
            self.reads.add("payload")
            return
        if name in _BENIGN or name in ("dict", "cast", "copy", "deepcopy"):
            return

        shown = ast.unparse(target)
        callee_func, callee_node, offset = func, None, 0
        if isinstance(target, ast.Name) and target.id in local_defs:
            callee_node = local_defs[target.id]
        else:
            found = self._resolve(func, target, imports)
            if found is not None:
                found = inspect.unwrap(found)
                if inspect.ismethod(found):
                    found, offset = found.__func__, 1
                if inspect.isfunction(found) and _under(found.__code__.co_filename, self.roots):
                    callee_func, callee_node = found, _function_node(found)
        if callee_node is None:
            self.note(func, call, f"params forwarded to {shown}")
            return

        names = _positional(callee_node)
        keyword_only = [a.arg for a in callee_node.args.kwonlyargs]
        for index, keyword, value in passed:
            param = None
            if isinstance(value, ast.Starred):
                pass
            elif index is not None and index + offset < len(names):
                param = names[index + offset]
            elif keyword is not None and keyword in (*names, *keyword_only):
                param = keyword
            if param is None:
                self.note(func, call, f"params forwarded to {shown} by unpacking or *args")
            else:
                self.follow(callee_func, callee_node, param)


def handler_reads(handler: Callable, roots: Optional[Iterable[Path]] = None) -> tuple[set, list]:
    """Return (literal keys *handler* reads from params, forwards that could not be followed).

    Calls receiving the params object are followed into functions defined under *roots*.
    """
    census_ = _Census([Path(r).resolve() for r in (roots or [_REPO_ROOT])])
    func = inspect.unwrap(handler)
    node = _function_node(func) if inspect.isfunction(func) else None
    names = _positional(node) if node is not None else []
    if names[:1] == ["self"]:
        names = names[1:]
    if not names:
        return set(), [f"{getattr(func, '__qualname__', func)}: no readable params argument"]
    census_.follow(func, node, names[0])
    return census_.reads, census_.unresolved


def _object_keys(text: str, start: int) -> list[str]:
    """Top-level keys of the JSON-like object opening at ``text[start]``."""
    keys, depth, i = [], 0, start
    while i < len(text):
        char = text[i]
        if char == '"':
            end = i + 1
            while end < len(text) and text[end] != '"':
                end += 2 if text[end] == "\\" else 1
            if depth == 1 and text[end + 1:end + 40].lstrip().startswith(":"):
                keys.append(text[i + 1:end])
            i = end
        elif char in "{[":
            depth += 1
        elif char in "}]":
            depth -= 1
            if depth == 0:
                break
        i += 1
    return keys


def _scan_text(text: str, base_line: int, emit: Callable, methods: bool) -> None:
    patterns = (_CLI, _METHOD) if methods else (_CLI,)
    for pattern in patterns:
        for match in pattern.finditer(text):
            body = text[match.end(): match.end() + 4000].replace('\\"', '"')
            emit(match.group(1), base_line + text.count("\n", 0, match.start()), _object_keys(body, 0))


def _dict_keys(node: ast.Dict) -> list[str]:
    return [k.value for k in node.keys if isinstance(k, ast.Constant) and isinstance(k.value, str)]


def _const(node) -> Optional[str]:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _scan_python(tree: ast.Module, offset: int, emit: Callable, depth: int = 0) -> None:
    def door(op: str, line: int, params) -> None:
        keys = _dict_keys(params) if isinstance(params, ast.Dict) else None
        if op.startswith("hooks."):
            emit(op, line, keys if keys and "payload" in keys else ["payload"])
        elif keys is not None:
            emit(op, line, keys)

    joined_parts = {
        id(part) for node in ast.walk(tree) if isinstance(node, ast.JoinedStr) for part in node.values
    }
    for node in ast.walk(tree):
        line = offset + getattr(node, "lineno", 1)
        if isinstance(node, ast.Dict):
            fields = {_const(k): v for k, v in zip(node.keys, node.values) if k is not None}
            op, params = _const(fields.get("method")), fields.get("params")
            if op and isinstance(params, ast.Dict):
                emit(op, line, _dict_keys(params))
        elif isinstance(node, ast.Call):
            name = getattr(node.func, "attr", getattr(node.func, "id", ""))
            if name == "dispatch_ops_from_hook":
                for pair in ast.walk(node):
                    if isinstance(pair, ast.Tuple) and len(pair.elts) == 2 and _const(pair.elts[0]):
                        door(_const(pair.elts[0]), offset + pair.lineno, pair.elts[1])
                continue
            for index, arg in enumerate(node.args):
                op = _const(arg)
                if not op:
                    continue
                params = node.args[index + 1] if index + 1 < len(node.args) else None
                params = next((k.value for k in node.keywords if k.arg == "params"), params)
                if name in _HOOK_DOORS:
                    door(op, line, params)
                elif isinstance(params, ast.Dict):
                    emit(op, line, _dict_keys(params))
                break
        text = None
        if isinstance(node, ast.JoinedStr):
            text = "".join(_const(p) if _const(p) is not None else "None" for p in node.values)
        elif id(node) not in joined_parts:
            text = _const(node)
        if not text or len(text) < 12:
            continue
        _scan_text(text, line, emit, methods=False)
        if depth < 2 and ("method" in text or "_from_hook" in text or "(" in text and "{" in text):
            try:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", SyntaxWarning)
                    inner = ast.parse(textwrap.dedent(text))
            except (SyntaxError, ValueError):
                continue
            _scan_python(inner, line - 1, emit, depth + 1)


def _files(root: Path) -> Iterator[Path]:
    for directory, subdirs, names in os.walk(root):
        rel = Path(directory).relative_to(root).as_posix()
        subdirs[:] = sorted(
            d for d in subdirs
            if d not in _SKIP_DIRS
            and not (rel == "." and d in _SKIP_TOP)
            and (d if rel == "." else f"{rel}/{d}") not in _SKIP_REL
        )
        for name in sorted(names):
            if name.endswith(_SUFFIXES):
                yield Path(directory) / name


def scan_callers(roots: Iterable[Path], ops: set) -> dict[str, list[dict]]:
    """Return op -> [{file, line, keys}] for literal request sites under *roots*.

    Keys starting with an underscore are transport and are left out.
    """
    found: dict[str, dict[tuple, set]] = {}
    for root in roots:
        root = Path(root).resolve()
        for path in _files(root):
            try:
                text = path.read_text(encoding="utf-8-sig")
            except (OSError, UnicodeDecodeError):
                continue
            if ops.isdisjoint(_OP_TOKEN.findall(text)):
                continue

            def emit(op: str, line: int, keys: list, _file: str = path.as_posix()) -> None:
                sent = {k for k in keys if not k.startswith("_")}
                if op in ops and sent:
                    found.setdefault(op, {}).setdefault((_file, line), set()).update(sent)

            if path.suffix != ".py":
                _scan_text(text, 1, emit, methods=True)
                continue
            try:
                tree = ast.parse(text)
            except (SyntaxError, ValueError):
                continue
            _scan_python(tree, 0, emit)
    return {
        op: [{"file": f, "line": n, "keys": sorted(keys)} for (f, n), keys in sorted(sites.items())]
        for op, sites in found.items()
    }


def mutating_handlers() -> dict[str, Callable]:
    """Return op -> registered handler for every op classify() calls MUTATING."""
    from coordinator_core import ipc
    from coordinator_core.authz.classification import OpClass, classify
    from coordinator_core.ops import _eager_import_all

    _eager_import_all()
    handlers = {}
    for name, handler in list(ipc._REGISTRY.items()):
        try:
            if classify(name) is OpClass.MUTATING:
                handlers[name] = handler
        except KeyError:
            continue
    return handlers


def census(
    roots: Optional[Iterable[Path]] = None,
    *,
    family: Optional[str] = None,
    handlers: Optional[dict] = None,
) -> dict[str, dict]:
    """Return op -> {reads, unresolved, callers} for *handlers* (default: every mutating op)."""
    roots = [Path(r).resolve() for r in (roots or [_REPO_ROOT])]
    if handlers is None:
        handlers = mutating_handlers()
    if family:
        handlers = {op: h for op, h in handlers.items() if op.split(".", 1)[0] == family}
    callers = scan_callers(roots, set(handlers))
    report = {}
    for op in sorted(handlers):
        reads, unresolved = handler_reads(handlers[op], [_REPO_ROOT, *roots])
        report[op] = {
            "reads": sorted(reads),
            "unresolved": unresolved,
            "callers": callers.get(op, []),
        }
    return report


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(prog="param_census", description=__doc__.splitlines()[0])
    parser.add_argument("--family", help="only ops whose first segment is this")
    parser.add_argument("--root", action="append", default=[], help="also scan this checkout for callers")
    args = parser.parse_args(argv)
    report = census([_REPO_ROOT, *map(Path, args.root)], family=args.family)
    json.dump(report, sys.stdout, indent=1)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
