"""The tracked paths a run's test leg needs, for a scoped clean-overlay export.

`test_closure` turns a run's pytest argv and declared writes into seeds, then into the tracked import
closure, conftest chain and root test config. It reads the index in process and spawns nothing. When
no test seed can be named it returns `paths=None`: the caller does the full fill."""

from __future__ import annotations

import ast
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Collection, FrozenSet, List, Optional, Sequence, Set

from coordinator_core.ops.dispatch_emit import test_reach

ROOT_TEST_CONFIG = ("pyproject.toml", "setup.cfg", "pytest.ini", "tox.ini", "conftest.py")


@dataclass(frozen=True)
class Closure:
    """`paths` is the closure (`None` means "no scoping, do the full fill"); `seeds` the test files it
    grew from; `note` says why `paths` is `None`, empty otherwise."""

    paths: Optional[FrozenSet[str]]
    seeds: tuple
    note: str


def _norm(raw: str, root: Path) -> str:
    rel = raw.replace("\\", "/")
    if os.path.isabs(raw):
        try:
            rel = Path(raw).resolve().relative_to(root.resolve()).as_posix()
        except (ValueError, OSError):
            return rel
    while rel.startswith("./"):
        rel = rel[2:]
    return rel


def _argv_seeds(root: Path, argv: Sequence[str], tracked: Collection[str]) -> tuple:
    """`(seeds, directory_tokens)`: tracked `.py` files argv names (node ids cut at `::`), and
    argv tokens naming a tracked directory (a run the closure cannot enumerate)."""
    seeds: List[str] = []
    dirs: List[str] = []
    for token in argv:
        if not token or token.startswith("-"):
            continue
        rel = _norm(token.split("::", 1)[0], root)
        if not rel:
            continue
        if rel in tracked:
            if rel.endswith(".py"):
                seeds.append(rel)
            continue
        prefix = rel.rstrip("/") + "/"
        if test_reach.has_tracked_prefix(tracked, prefix):
            dirs.append(rel)
    return seeds, dirs


def _conftest_chain(seed: str, tracked: Collection[str]) -> Set[str]:
    out: Set[str] = set()
    for parent in PurePosixPath(seed).parents:
        name = parent.as_posix()
        conftest = "conftest.py" if name == "." else f"{name}/conftest.py"
        if conftest in tracked:
            out.add(conftest)
    return out


def _pytest_plugins(text: str) -> List[str]:
    """Dotted names a conftest's `pytest_plugins` lists. They are strings, not imports, so the import
    walk never sees them; pytest imports each at collection, and a missing one collects 0 tests."""
    if "pytest_plugins" not in text:
        return []
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []
    out: List[str] = []
    for node in tree.body:
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if not any(isinstance(t, ast.Name) and t.id == "pytest_plugins" for t in targets):
                continue
            value = node.value
            items = value.elts if isinstance(value, (ast.List, ast.Tuple)) else [value]
            out += [i.value for i in items if isinstance(i, ast.Constant) and isinstance(i.value, str)]
    return out


_QUOTED_DOTTED_RE = re.compile(r"""["']([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+)["']""")


def _bare_dotted(module: str, names: Sequence[str], by_last: dict) -> Set[str]:
    """Tracked files a bare `import a.b` / `from a.b import c` reaches: every dotted prefix of the
    module and each imported name as a submodule, matched by path suffix (`a/b.py`, `a/b/__init__.py`).

    Trap: a sys.path-inserted root (example-game-repo tools/likeness-prototype, hyphenated) never appears in
    the repo-rooted module names, so only a suffix match finds `likeness.pipeline.native_postcreate_stage`;
    matching the top name alone left the package and the submodule out (036bcf collected 0 tests)."""
    parts = module.split(".")
    dotted = [".".join(parts[: i + 1]) for i in range(len(parts))] + [f"{module}.{n}" for n in names if n != "*"]
    out: Set[str] = set()
    for name in dotted:
        tail = name.replace(".", "/")
        wants = (f"{tail}.py", f"{tail}/__init__.py")
        for path in by_last.get(name.rpartition(".")[2], ()):
            if any(path == w or path.endswith("/" + w) for w in wants):
                out.add(path)
    return out


def _conftest_reach(root: Path, conftests: Set[str], tracked: Collection[str]) -> Set[str]:
    """What the conftest chain imports at collection: its repo-rooted import closure, plus bare-name
    imports resolved against any tracked module of that name.

    Trap: a conftest that puts a lib dir on `sys.path` (root conftest -> coordinator/bin/lib, then
    `import op_trampoline`) imports by bare name, which the repo-rooted module map cannot resolve;
    without this the scoped export omits the target and the test leg collects 0 tests. A bare name
    matches every module whose last dotted part is that name; over-including only widens the export. A
    conftest's sibling module whose name the conftest quotes rides too: a conftest loads it by file path
    (`spec_from_file_location`, example-retrieval-repo tests/drive_root_write_guard.py) or bare after inserting its dir."""
    modules = test_reach._module_map(tracked)
    by_last: dict = {}
    helpers: Set[str] = set()
    by_dir: dict = {}
    # Trap: a repo-root module has no "/" and its dir is "" -- the root conftest's path-loaded sibling
    # (drive_root_write_guard.py) must still be found, or every scoped mirror fails pytest_configure.
    for p in modules.values():
        by_dir.setdefault(p.rpartition("/")[0], []).append(p)
    for conftest in conftests:
        try:
            text = (root / conftest).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        helpers |= {modules[name] for name in _pytest_plugins(text) if name in modules}
        helpers |= {modules[name] for name in _QUOTED_DOTTED_RE.findall(text) if name in modules}
        here = conftest.rpartition("/")[0]
        for p in by_dir.get(here, ()):
            stem = p.rpartition("/")[2][:-3]
            if not stem.startswith(("test_", "conftest")) and (f'"{stem}' in text or f"'{stem}" in text):
                helpers.add(p)
    reach: Set[str] = set(conftests) | helpers
    frontier = sorted(reach)
    # Trap: no depth cap. pytest runs every conftest import at collection, so a truncated walk leaves a
    # module out of the mirror and the leg collects 0 tests (6b3402: sizing_assemble's own imports).
    while frontier:
        nxt: Set[str] = set()
        for rel in frontier:
            records = test_reach._records_for(root, rel)
            nxt |= test_reach._imported_modules(root, rel, modules, records=records)
            for rec in records:
                top = rec.module.split(".", 1)[0]
                if rec.level or not top or top in modules or top in sys.stdlib_module_names:
                    continue
                if not by_last:
                    for name, path in modules.items():
                        by_last.setdefault(name.rpartition(".")[2], set()).add(path)
                nxt |= _bare_dotted(rec.module, rec.names, by_last)
        nxt -= reach
        reach |= nxt
        frontier = sorted(nxt)
    for rel in list(reach):
        reach |= test_reach._package_inits(rel, tracked)
    return reach


_STRING_LITERAL_RE = re.compile(r"""["']([^"'\\\n]{3,200})["']""")
_ENUMERATES_RE = re.compile(r"\.(?:rglob|glob|iterdir|scandir)\(|os\.(?:listdir|walk)\(")
_SOURCE_RELATIVE_RE = re.compile(r"__file__|\.parents\[|\.parent\.parent")


_ENUM_METHODS = frozenset({"rglob", "glob", "iterdir", "scandir"})
_ENUM_OS = frozenset({"listdir", "walk", "scandir"})


def _call_name(func: ast.expr) -> str:
    if isinstance(func, ast.Name):
        return func.id
    return func.attr if isinstance(func, ast.Attribute) else ""


def _enumerates_source_relative(text: str) -> bool:
    """True when an enumeration call (`.glob/.rglob/.iterdir/.scandir`, `os.listdir/walk/scandir`) is
    rooted at `__file__`: its receiver or argument references `__file__` or a name tainted from it.

    Taint is name-based and module-wide (scopes merge, which only widens it) and runs to a fixpoint
    through assignments, attribute stores (`self.x = rooted` taints `x`), call arguments (a module
    function's parameter is rooted when any call passes it a rooted expression) and returns. A
    `SyntaxError` falls back to the file-wide regex co-occurrence (fail closed)."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return bool(_ENUMERATES_RE.search(text) and _SOURCE_RELATIVE_RE.search(text))
    funcs: dict = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            funcs.setdefault(node.name, []).append(node)
    names: Set[str] = set()
    attrs: Set[str] = set()
    ret_funcs: Set[str] = set()

    def rooted(expr: Optional[ast.AST]) -> bool:
        for n in ast.walk(expr) if expr is not None else ():
            if isinstance(n, ast.Name) and (n.id == "__file__" or n.id in names):
                return True
            if isinstance(n, ast.Attribute) and n.attr in attrs:
                return True
            if isinstance(n, ast.Call) and _call_name(n.func) in ret_funcs:
                return True
        return False

    def taint(target: ast.AST) -> bool:
        grew = False
        for n in ast.walk(target):
            if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store) and n.id not in names:
                names.add(n.id)
                grew = True
            elif isinstance(n, ast.Attribute) and isinstance(n.ctx, ast.Store) and n.attr not in attrs:
                attrs.add(n.attr)
                grew = True
        return grew

    changed = True
    while changed:
        changed = False
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and rooted(node.value):
                for t in node.targets:
                    changed |= taint(t)
            elif isinstance(node, (ast.AnnAssign, ast.AugAssign)) and rooted(node.value):
                changed |= taint(node.target)
            elif isinstance(node, ast.NamedExpr) and rooted(node.value):
                changed |= taint(node.target)
            elif isinstance(node, (ast.For, ast.AsyncFor)) and rooted(node.iter):
                changed |= taint(node.target)
            elif isinstance(node, ast.comprehension) and rooted(node.iter):
                changed |= taint(node.target)
            elif isinstance(node, (ast.With, ast.AsyncWith)):
                for item in node.items:
                    if item.optional_vars is not None and rooted(item.context_expr):
                        changed |= taint(item.optional_vars)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if node.name not in ret_funcs and any(
                    isinstance(n, ast.Return) and rooted(n.value) for n in ast.walk(node)
                ):
                    ret_funcs.add(node.name)
                    changed = True
            elif isinstance(node, ast.Call):
                for fn in funcs.get(_call_name(node.func), ()):
                    params = [*fn.args.posonlyargs, *fn.args.args]
                    if params and params[0].arg in ("self", "cls") and isinstance(node.func, ast.Attribute):
                        params = params[1:]
                    every = [*params, *fn.args.kwonlyargs, *([fn.args.vararg] if fn.args.vararg else []),
                             *([fn.args.kwarg] if fn.args.kwarg else [])]
                    hit: List[str] = []
                    for i, arg in enumerate(node.args):
                        if rooted(arg):
                            starred = isinstance(arg, ast.Starred)
                            hit += [p.arg for p in every] if starred or i >= len(params) else [params[i].arg]
                    for kw in node.keywords:
                        if rooted(kw.value):
                            hit += [p.arg for p in every] if kw.arg is None else [kw.arg]
                    for name in hit:
                        if name not in names:
                            names.add(name)
                            changed = True
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr in _ENUM_METHODS | _ENUM_OS:
            os_call = func.attr in _ENUM_OS and isinstance(func.value, ast.Name) and func.value.id == "os"
            method_call = func.attr in _ENUM_METHODS and rooted(func.value)
            if method_call or ((os_call or func.attr in _ENUM_METHODS) and any(rooted(a) for a in [*node.args, *(k.value for k in node.keywords)])):
                return True
        elif isinstance(func, ast.Name) and func.id in _ENUM_OS and any(rooted(a) for a in node.args):
            return True
    return False


_DIRNAME_WALK_RE = re.compile(r"((?:[\w.]*dirname\(\s*|[\w.]*(?:abspath|realpath)\(\s*)+)__file__")
_FILE_WALK_RE = re.compile(r"__file__(?:\)|\.resolve\(\)\)?)*(\.parents\[(\d+)\]|(?:\.parent\b)+)")


def _conftest_tree(text: str, conftest: str) -> str:
    """The directory a conftest that enumerates source-relative reads, from the `.parent` / `.parents[n]`
    walk or nested `os.path.dirname` chain off `__file__` (the widest walk wins; none named means the conftest's own directory). `""` is
    the repo root, which is no narrower than a full fill."""
    here = conftest.rpartition("/")[0]
    up = 0
    for m in _FILE_WALK_RE.finditer(text):
        up = max(up, m.group(1).count(".parent") - 1 if m.group(2) is None else int(m.group(2)))
    for m in _DIRNAME_WALK_RE.finditer(text):
        up = max(up, m.group(1).count("dirname(") - 1)
    parts = here.split("/") if here else []
    if up >= len(parts):
        return ""
    return "/".join(parts[: len(parts) - up])


def _data_reach(root: Path, py_paths: Collection[str], tracked: Collection[str]) -> tuple:
    """`(data, unproven)`: tracked non-Python files a closure module names by a string literal (a full
    tracked path, a path suffix, or a bare file name), and the first closure module that enumerates a
    directory relative to its own source tree, whose reads no literal bounds. A conftest that does is
    resolved: every tracked file under the directory its `__file__` walk names joins `data`, unless
    that directory is the repo root.

    Trap: the literal may be only the file name (`Path(__file__).parent.parent / "prompts" / "x.txt"`),
    so a name with an extension matches by basename; over-including only widens the mirror."""
    by_base: dict = {}
    for p in tracked:
        if not p.endswith(".py"):
            by_base.setdefault(p.rpartition("/")[2], []).append(p)
    data: Set[str] = set()
    unproven = ""
    for rel in sorted(py_paths):
        if not rel.endswith(".py"):
            continue
        try:
            text = (root / rel).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for lit in _STRING_LITERAL_RE.findall(text):
            lit = lit.replace("\\", "/")
            while lit.startswith("./"):
                lit = lit[2:]
            base = lit.rpartition("/")[2]
            if "." not in base:
                continue
            for p in by_base.get(base, ()):
                if "/" not in lit or p == lit or p.endswith("/" + lit):
                    data.add(p)
        if _enumerates_source_relative(text):
            tree = _conftest_tree(text, rel) if rel.rpartition("/")[2] == "conftest.py" else ""
            if tree:
                prefix = tree + "/"
                data |= {p for p in tracked if p.startswith(prefix)}
            elif not unproven:
                unproven = rel
    return data, unproven


def _package_data(py_paths: Collection[str], tracked: Collection[str]) -> Set[str]:
    """Tracked non-Python files under each directory holding a closure module (a package or a namespace
    directory without `__init__.py`), nested non-package directories included.

    Trap: a nested package is its own boundary; its data rides only when the closure reaches one of its
    modules, so a sibling package's data never widens the mirror. The repo root is never a wanted dir."""
    inits = {p[: -len("__init__.py")].rstrip("/") for p in tracked if p.endswith("__init__.py")}
    wanted = {d for d in (p.rpartition("/")[0] for p in py_paths if p.endswith(".py")) if d}
    if not wanted:
        return set()
    boundary = inits | wanted
    out: Set[str] = set()
    for p in tracked:
        if p.endswith(".py"):
            continue
        d = p.rpartition("/")[0]
        while d and d not in boundary:
            d = d.rpartition("/")[0]
        if d in wanted:
            out.add(p)
    return out


def _dir_tests(tracked: Collection[str], directories: Sequence[str]) -> List[str]:
    """Tracked `test_*.py` / `*_test.py` files under each directory."""
    prefixes = tuple(d.rstrip("/") + "/" for d in directories)
    out: List[str] = []
    for p in tracked:
        name = p.rpartition("/")[2]
        if p.startswith(prefixes) and (name.startswith("test_") and name.endswith(".py") or name.endswith("_test.py")):
            out.append(p)
    return out


def test_closure(
    root: Path | str, declared: Sequence[str], argv: Sequence[str], *, targeted_only: bool = False
) -> Closure:
    """The closure of the test files `argv` and `declared` name, or `paths=None` with a note when no
    test seed exists or `argv` names a directory (whose tests the closure cannot enumerate).

    Only modules a seed can reach are scanned for source-relative enumeration; a declared write no test
    imports rides the mirror unscanned. `targeted_only` never answers `paths=None` for an unproven
    module or a directory argv (it seeds the tracked test files under the directory); only a closure
    with no seed at all stays `None`. A noted unproven module then lands in `note` beside the paths."""
    root = Path(root)
    tracked = test_reach._tracked(root)
    declared_rel = [_norm(d, root) for d in declared]
    argv_seeds, argv_dirs = _argv_seeds(root, argv, tracked)
    if argv_dirs:
        if not targeted_only:
            return Closure(None, (), f"argv names a directory ({argv_dirs[0]}); full fill")
        argv_seeds = [*argv_seeds, *_dir_tests(tracked, argv_dirs)]
    seeds = sorted(
        {*argv_seeds, *(d for d in declared_rel if d.endswith(".py") and PurePosixPath(d).name.startswith("test_")),
         *test_reach.seeds_for_landing(root, declared_rel)}
    )
    if not seeds:
        return Closure(None, (), "no test file in argv or declared writes; full fill")
    reachable: Set[str] = set(test_reach.reach_paths(root, seeds))
    for seed in seeds:
        reachable |= _conftest_chain(seed, tracked)
    reachable |= {name for name in ROOT_TEST_CONFIG if name in tracked}
    reachable |= _conftest_reach(root, {p for p in reachable if p.rpartition("/")[2] == "conftest.py"}, tracked)
    for rel in list(reachable):
        reachable |= test_reach._package_inits(rel, tracked)
    # Trap: declared writes join without their package chain; a package dir missing its __init__.py
    # imports as a namespace package and `from pkg import sub` fails at collection (036bcf).
    paths: Set[str] = reachable | set(declared_rel)
    for rel in list(paths):
        paths |= test_reach._package_inits(rel, tracked)
    data, unproven = _data_reach(root, reachable, tracked)
    test_reach.flush_record_cache(root)
    note = ""
    if unproven:
        note = f"{unproven} enumerates files relative to its source tree; closure unproven, full fill"
        if not targeted_only:
            return Closure(None, tuple(seeds), note)
        note = f"{unproven} enumerates files relative to its source tree; closure unproven, targeted only"
    return Closure(frozenset(paths | data | _package_data(paths, tracked)), tuple(seeds), note)
