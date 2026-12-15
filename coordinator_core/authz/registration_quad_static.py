"""Static registration-quad oracle: judges a commit's post-commit bytes without importing
the live registration tables.

`registration_violations(read_source, commit_paths)` reads the candidate `.py` files and the
five surface files through the injected `read_source` (repo-relative path -> bytes or None),
AST-extracts the literal tables, and feeds them to `registration_quad.check_registration_quad`
and `filter_known_violations`. Every rule stays in `registration_quad.py`; this module only
extracts. It never imports `OP_CLASSIFICATION`, `_OP_KEY_SCOPE`, `OP_MODULE_MAP`,
`_EAGER_OP_MODULES` or either debt ledger, so the verdict is a function of the bytes handed in.
Op keys come from `@register_op(...)` decorator ast, so a constant or `module.ATTR` name
resolves through `read_source` too.

Zero subprocess spawns; the caller owns how `read_source` obtains bytes.
"""

from __future__ import annotations

import ast
import dataclasses
import json
from typing import Callable, Iterable, Optional

from coordinator_core.authz.registration_quad import (
    _SURFACE_FILES,
    QuadViolation,
    check_registration_quad,
    filter_known_violations,
)
_LEDGER_FILE = "coordinator_core/authz/registration_quad.py"
_HOOKS_PACKAGE = "coordinator_core.hooks"
_HOOKS_INIT_FILE = "coordinator_core/hooks/__init__.py"
_SURFACE_PATHS = frozenset(_SURFACE_FILES.values())
SURFACE_PATHS = _SURFACE_PATHS
_ALL_SURFACE_FILES = (*_SURFACE_FILES.values(), _LEDGER_FILE)
_CONTRACT_OP_CATALOG = "coordinator_core/contract/op-catalog.json"
_CONTRACT_MCP_TOOLS = "coordinator_core/contract/mcp-tools.json"
CONTRACT_JSON_PATHS = frozenset({_CONTRACT_OP_CATALOG, _CONTRACT_MCP_TOOLS})


@dataclasses.dataclass(frozen=True)
class StaticQuadVerdict:
    """outcome is "skip" (nothing to judge), "pass", or "refuse"; `violations` is empty on
    a refuse caused by an unreadable or ambiguous surface, with `reason` naming the cause."""

    outcome: str
    violations: tuple[QuadViolation, ...] = ()
    reason: str = ""


class _ExtractError(Exception):
    pass


def _norm(path: str) -> str:
    return path.replace("\\", "/")


def _module_tree(
    read_source: Callable[[str], Optional[bytes]], module: str, cache: dict[str, Optional[ast.Module]]
) -> Optional[ast.Module]:
    if module not in cache:
        tree = None
        for candidate in _module_candidates(module):
            data = read_source(candidate)
            if data is not None:
                try:
                    tree = ast.parse(data)
                except (SyntaxError, ValueError):
                    tree = None
                break
        cache[module] = tree
    return cache[module]


def _bound_expr(tree: ast.Module, name: str) -> Optional[ast.expr]:
    """The expression a module-level `name` is bound to exactly once, else None."""
    found: list[Optional[ast.expr]] = []
    for node in tree.body:
        if isinstance(node, ast.Assign):
            if any(isinstance(t, ast.Name) and t.id == name for t in node.targets):
                found.append(node.value)
        elif isinstance(node, ast.AnnAssign):
            if isinstance(node.target, ast.Name) and node.target.id == name:
                found.append(node.value)
    return found[0] if len(found) == 1 else None


_MAX_ALIAS_HOPS = 4


def _attr_of_module(
    module: str,
    attr: str,
    read_source: Callable[[str], Optional[bytes]],
    cache: dict[str, Optional[ast.Module]],
    hops: int,
) -> Optional[str]:
    target = _module_tree(read_source, module, cache)
    bound = None if target is None else _bound_expr(target, attr)
    if target is None or bound is None:
        return None
    return _register_op_name(bound, target, read_source, cache, hops + 1)


def _register_op_name(
    node: ast.expr,
    tree: ast.Module,
    read_source: Callable[[str], Optional[bytes]],
    cache: dict[str, Optional[ast.Module]],
    hops: int = 0,
) -> Optional[str]:
    """Resolve the first argument of a `register_op` decorator to its op key, or None.

    Follows a module-level alias chain (`OP_NAME = OP_X`, `OP_NAME = mod.ATTR`) across at
    most `_MAX_ALIAS_HOPS` bindings.
    """
    if hops > _MAX_ALIAS_HOPS:
        return None
    if isinstance(node, ast.Constant):
        return node.value if isinstance(node.value, str) else None
    if isinstance(node, ast.Name):
        local = _bound_expr(tree, node.id)
        if local is not None:
            return _register_op_name(local, tree, read_source, cache, hops + 1)
        for imp in ast.walk(tree):
            if isinstance(imp, ast.ImportFrom) and imp.module and not imp.level:
                for alias in imp.names:
                    if (alias.asname or alias.name) == node.id:
                        target = _module_tree(read_source, imp.module, cache)
                        bound = None if target is None else _bound_expr(target, alias.name)
                        if target is None or bound is None:
                            return None
                        return _register_op_name(bound, target, read_source, cache, hops + 1)
        return None
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
        owner = node.value.id
        for imp in ast.walk(tree):
            if isinstance(imp, ast.ImportFrom) and imp.module and not imp.level:
                for alias in imp.names:
                    if (alias.asname or alias.name) == owner:
                        return _attr_of_module(f"{imp.module}.{alias.name}", node.attr, read_source, cache, hops)
            elif isinstance(imp, ast.Import):
                for alias in imp.names:
                    if alias.asname == owner:
                        return _attr_of_module(alias.name, node.attr, read_source, cache, hops)
    return None


def _is_register_op(call: ast.Call) -> bool:
    func = call.func
    return (isinstance(func, ast.Name) and func.id == "register_op") or (
        isinstance(func, ast.Attribute) and func.attr == "register_op"
    )


def _op_keys(read_source: Callable[[str], Optional[bytes]], candidates: Iterable[str]) -> set[str]:
    """Op keys the candidates' `@register_op(...)` decorators bind.

    Resolves a string literal, a module-level str constant, a `from <module> import NAME`
    str constant and `<imported module>.ATTR`, each by ast over `read_source`. A name that
    does not resolve raises `_ExtractError` naming it; it is never skipped.
    """
    keys: set[str] = set()
    cache: dict[str, Optional[ast.Module]] = {}
    for path in candidates:
        data = read_source(path)
        if not data or b"register_op" not in data:
            continue
        try:
            tree = ast.parse(data)
        except (SyntaxError, ValueError) as exc:
            raise _ExtractError(f"{path} does not parse: {exc}") from exc
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            for dec in node.decorator_list:
                if not (isinstance(dec, ast.Call) and _is_register_op(dec)):
                    continue
                if not dec.args:
                    raise _ExtractError(f"register_op in {path} line {dec.lineno} has no positional op name")
                key = _register_op_name(dec.args[0], tree, read_source, cache)
                if key is None:
                    raise _ExtractError(
                        f"register_op name {ast.unparse(dec.args[0])} in {path} line {dec.lineno} does not resolve to a string constant"
                    )
                keys.add(key)
    return keys


def _binding(tree: ast.Module, name: str, path: str) -> ast.expr:
    found: list[ast.expr] = []
    for node in tree.body:
        if isinstance(node, ast.Assign):
            if any(isinstance(t, ast.Name) and t.id == name for t in node.targets):
                found.append(node.value)
        elif isinstance(node, ast.AnnAssign):
            if isinstance(node.target, ast.Name) and node.target.id == name and node.value is not None:
                found.append(node.value)
    if not found:
        raise _ExtractError(f"{name} is not bound in {path}")
    if len(found) > 1:
        raise _ExtractError(f"{name} is bound more than once in {path}")
    return found[0]


def _call_name(call: ast.Call) -> str:
    func = call.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return ""


def _str_const(node: ast.expr, what: str, path: str) -> str:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    raise _ExtractError(f"{what} in {path} is not a string literal")


def _dict_items(node: ast.expr, name: str, path: str) -> list[tuple[str, ast.expr]]:
    if isinstance(node, ast.Call) and _call_name(node) == "MappingProxyType" and len(node.args) == 1:
        node = node.args[0]
    if not isinstance(node, ast.Dict):
        raise _ExtractError(f"{name} in {path} is not a dict literal")
    items = []
    for key, value in zip(node.keys, node.values):
        if key is None:
            raise _ExtractError(f"{name} in {path} uses ** unpacking")
        items.append((_str_const(key, f"{name} key", path), value))
    return items


def _str_collection(node: ast.expr, name: str, path: str) -> list[str]:
    if isinstance(node, ast.Call) and _call_name(node) == "frozenset":
        if not node.args:
            return []
        if len(node.args) != 1:
            raise _ExtractError(f"{name} in {path} is not a frozenset literal")
        node = node.args[0]
    if not isinstance(node, (ast.Set, ast.List, ast.Tuple)):
        raise _ExtractError(f"{name} in {path} is not a collection literal")
    return [_str_const(e, f"{name} element", path) for e in node.elts]


def _extract(sources: dict[str, bytes]) -> dict:
    trees: dict[str, ast.Module] = {}
    for path, data in sources.items():
        try:
            trees[path] = ast.parse(data)
        except (SyntaxError, ValueError) as exc:
            raise _ExtractError(f"{path} does not parse: {exc}") from exc

    cls_path = _SURFACE_FILES["OP_CLASSIFICATION"]
    scope_path = _SURFACE_FILES["_OP_KEY_SCOPE"]
    map_path = _SURFACE_FILES["OP_MODULE_MAP"]
    eager_path = _SURFACE_FILES["_EAGER_OP_MODULES"]

    classification = {
        k: None for k, _ in _dict_items(_binding(trees[cls_path], "OP_CLASSIFICATION", cls_path), "OP_CLASSIFICATION", cls_path)
    }
    scope = {
        k: None for k, _ in _dict_items(_binding(trees[scope_path], "_OP_KEY_SCOPE", scope_path), "_OP_KEY_SCOPE", scope_path)
    }
    module_map = {
        k: _str_const(v, f"OP_MODULE_MAP[{k!r}]", map_path)
        for k, v in _dict_items(_binding(trees[map_path], "OP_MODULE_MAP", map_path), "OP_MODULE_MAP", map_path)
    }

    eager_node = _binding(trees[eager_path], "_EAGER_OP_MODULES", eager_path)
    if not isinstance(eager_node, (ast.List, ast.Tuple)):
        raise _ExtractError(f"_EAGER_OP_MODULES in {eager_path} is not a list literal")
    eager: set[str] = set()
    for elt in eager_node.elts:
        if not isinstance(elt, ast.Tuple) or not elt.elts:
            raise _ExtractError(f"_EAGER_OP_MODULES in {eager_path} holds a non-tuple element")
        eager.add(_str_const(elt.elts[0], "_EAGER_OP_MODULES module path", eager_path))

    hook_modules: set[str] = set()
    hooks_tree = trees.get(_HOOKS_INIT_FILE) if _HOOKS_PACKAGE in eager else None
    if hooks_tree is not None:
        hook_modules = set(
            _str_collection(
                _binding(hooks_tree, "_EAGER_HOOK_MODULES", _HOOKS_INIT_FILE), "_EAGER_HOOK_MODULES", _HOOKS_INIT_FILE
            )
        )

    debt = frozenset(
        _str_collection(
            _binding(trees[_LEDGER_FILE], "_KNOWN_UNCLASSIFIED_OPS_DEBT", _LEDGER_FILE),
            "_KNOWN_UNCLASSIFIED_OPS_DEBT",
            _LEDGER_FILE,
        )
    )
    incomplete = {
        k: tuple(_str_collection(v, f"_KNOWN_INCOMPLETE_REGISTRATIONS[{k!r}]", _LEDGER_FILE))
        for k, v in _dict_items(
            _binding(trees[_LEDGER_FILE], "_KNOWN_INCOMPLETE_REGISTRATIONS", _LEDGER_FILE),
            "_KNOWN_INCOMPLETE_REGISTRATIONS",
            _LEDGER_FILE,
        )
    }
    return {
        "classification": classification,
        "scope": scope,
        "module_map": module_map,
        "eager_modules": frozenset(eager),
        "hook_modules": frozenset(hook_modules),
        "debt": debt,
        "incomplete": incomplete,
    }


def _render(violations: list[QuadViolation]) -> str:
    return "; ".join(
        f"{v.op_key}: " + ", ".join(f"{s} in {p}" for s, p in v.missing_surface_files)
        for v in violations
    )


def registration_violations(
    read_source: Callable[[str], Optional[bytes]], commit_paths: Iterable[str]
) -> StaticQuadVerdict:
    """Judge the registration surfaces of the tree `read_source` describes.

    `commit_paths` selects whether anything needs judging; `read_source` supplies the
    post-commit bytes (None for an absent path).
    """
    paths = [_norm(p) for p in commit_paths]
    surface_in_paths = any(p in _SURFACE_PATHS for p in paths)
    # A test file never registers a live op (no test module is in OP_MODULE_MAP); its
    # `@register_op` lines are string fixtures that the line scan would misread as keys.
    candidates = [
        p
        for p in paths
        if p.startswith("coordinator_core/")
        and p.endswith(".py")
        and "/tests/" not in p
        and not p.rsplit("/", 1)[-1].startswith("test_")
    ]
    if not surface_in_paths and not candidates:
        return StaticQuadVerdict("skip", reason="no registration-relevant path in the commit")

    try:
        keys = _op_keys(read_source, candidates)
    except _ExtractError as exc:
        return StaticQuadVerdict("refuse", reason=str(exc))
    if not keys and not surface_in_paths:
        return StaticQuadVerdict("skip", reason="no @register_op key in the commit")

    sources: dict[str, bytes] = {}
    absent: list[str] = []
    for path in _ALL_SURFACE_FILES:
        data = read_source(path)
        if data is None:
            absent.append(path)
        else:
            sources[path] = data
    if len(absent) == len(_ALL_SURFACE_FILES):
        return StaticQuadVerdict("skip", reason="no registration surface file in the tree")
    if absent:
        return StaticQuadVerdict("refuse", reason="registration surface file absent: " + ", ".join(absent))

    hooks_init = read_source(_HOOKS_INIT_FILE)
    if hooks_init is not None:
        sources[_HOOKS_INIT_FILE] = hooks_init
    try:
        tables = _extract(sources)
    except _ExtractError as exc:
        return StaticQuadVerdict("refuse", reason=str(exc))

    raw = check_registration_quad(
        registry={k: None for k in keys},
        classification=tables["classification"],
        scope=tables["scope"],
        module_map=tables["module_map"],
        eager_modules=tables["eager_modules"],
        hook_modules=tables["hook_modules"],
    )
    kept = filter_known_violations(
        raw,
        classification_baseline=tables["debt"],
        incomplete_baseline=tables["incomplete"],
    )
    if kept:
        return StaticQuadVerdict("refuse", tuple(kept), _render(kept))
    return StaticQuadVerdict("pass")


def _catalog_op_names(read_source: Callable[[str], Optional[bytes]]) -> tuple[list[str], list[str]]:
    """Op names the two contract json files name, and the paths of those that do not parse."""
    names: list[str] = []
    unparsed: list[str] = []
    data = read_source(_CONTRACT_OP_CATALOG)
    if data:
        try:
            names += [o["name"] for o in json.loads(data).get("ops", ()) if isinstance(o, dict) and "name" in o]
        except (ValueError, AttributeError):
            unparsed.append(_CONTRACT_OP_CATALOG)
    data = read_source(_CONTRACT_MCP_TOOLS)
    if data:
        try:
            names += [
                t["name"].replace("__", ".")
                for t in json.loads(data).get("tools", ())
                if isinstance(t, dict) and isinstance(t.get("name"), str)
            ]
        except (ValueError, AttributeError):
            unparsed.append(_CONTRACT_MCP_TOOLS)
    return names, unparsed


def _module_candidates(module: str) -> tuple[str, str]:
    base = module.replace(".", "/")
    return f"{base}.py", f"{base}/__init__.py"


def registry_module_absences(
    read_source: Callable[[str], Optional[bytes]], parse_paths: Iterable[str] = ()
) -> list[str]:
    """Registry-named modules the tree `read_source` describes cannot supply, sorted.

    Only modules whose resolved path is in `parse_paths` are parsed (parsing the ~380 real
    modules costs ~350ms, over the gate's budget); every module is presence-checked.

    Modules are `_EAGER_OP_MODULES` first elements, `OP_MODULE_MAP` values, and the module of
    every op named in the op catalog and MCP tool list (through `OP_MODULE_MAP`; a name with
    no entry is reported as `<op>: no OP_MODULE_MAP entry`). A module with neither
    `<path>.py` nor `<path>/__init__.py` is reported bare; one that fails `ast.parse` is
    reported `<module>: does not parse`; a contract json that is not valid is reported `<path>: does not parse`. An unreadable or non-literal map/eager surface
    returns [] (`registration_violations` refuses that case). Static only: a runtime-only
    import error is out of reach. Zero subprocess spawns.
    """
    sources: dict[str, bytes] = {}
    for path in _ALL_SURFACE_FILES:
        data = read_source(path)
        if data is None:
            return []
        sources[path] = data
    try:
        tables = _extract(sources)
    except _ExtractError:
        return []
    module_map: dict[str, str] = tables["module_map"]
    modules: set[str] = set(tables["eager_modules"]) | set(module_map.values())
    catalog_ops, unparsed = _catalog_op_names(read_source)
    out: list[str] = [f"{path}: does not parse" for path in unparsed]
    for op in sorted(set(catalog_ops)):
        mod = module_map.get(op)
        if mod is None:
            out.append(f"{op}: no OP_MODULE_MAP entry")
        else:
            modules.add(mod)
    parse_set = {_norm(p) for p in parse_paths}
    for module in sorted(modules):
        data = None
        found = ""
        for candidate in _module_candidates(module):
            data = read_source(candidate)
            if data is not None:
                found = candidate
                break
        if data is None:
            out.append(module)
            continue
        if found in parse_set:
            try:
                ast.parse(data)
            except (SyntaxError, ValueError):
                out.append(f"{module}: does not parse")
    return out
