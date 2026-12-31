"""
coordinator_core.tests.test_no_gui_side_effect_spawn -- a child launch that raises a
visible window, a focus-stealing window, or the AppStarting (arrow + hourglass) cursor is a
defect for background work, and this guard stops a new one from landing.

The defect classes (one tag each, all scanned in live Python CODE under
`coordinator_core/`, `coordinator/`, `scripts/`, `bin/`):

- `create_new_console`  the `CREATE_NEW_CONSOLE` name (always a visible console).
- `pythonw`             a non-docstring string literal naming `pythonw` (GUI-subsystem
                        interpreter: raises AppStarting until it pumps messages). Spawn
                        `win_portability.console_python()` under `no_console_creationflags()`.
- `startfile`           `os.startfile` (ShellExecute under the hood, opens a window).
- `shellexecute`        any `ShellExecute*` name or literal.
- `cmd_start`           `cmd /c start ...` as a string or as an argv list.
- `start_process`       a `Start-Process` literal without `-WindowStyle Hidden`.
- `explorer`            `explorer` / `explorer.exe` launched.
- `difftool`            `difftool` / `mergetool` (git launches a GUI tool).
- `editor`              the `EDITOR` / `VISUAL` env key (an editor window).
- `raw_spawn`           `subprocess.run/Popen/call/check_call/check_output` with neither
                        explicit `creationflags=` nor a `**` splat carrying flags.
- `dup_startupinfo`     a `startupinfo=` kwarg beside a `**no_console_*()` splat: the helper
                        already carries a `startupinfo`, so the call raises a duplicate keyword.

Shapes that are not a Windows launch:

- A splat carries flags when it is a helper call, a dict with a "creationflags" key, a
  `dict()`, `|` or conditional built from one, a name bound to or given one earlier in the same
  function (else the nearest enclosing function or module that binds it), or a same-module
  function returning one.
- `raw_spawn` skips a call with `preexec_fn=`, or one a platform test keeps off Windows.
- A string only compared, matched by `re`, `startswith` or `endswith`, searched for by
  `replace`, or held in a set is not counted. A bare `explorer`, `pythonw` or `start-process` in a list counts only in
  launch position; inside a longer string `start-process` needs whitespace after it and no
  backtick before it.
- `CREATE_NEW_CONSOLE` used only as a `&` bit mask is not counted.

Pre-existing hits are a FROZEN per-file count baseline (`_BASELINE`). Ratchet: a count may
fall, never rise; no new file may appear; an entry whose file or hits are gone must be deleted.

negative-spec -- this guard scans CODE, never prose. Docstrings and comments naming `pythonw`
or `CREATE_NEW_CONSOLE` are how the surrounding negative-specs explain the rule, and flagging
them would force the explanation to be deleted in order to satisfy the guard. Widen this to
new spawn shapes; skip only a shape proven not to launch on Windows, each with a defect twin.
Never add a baseline entry for a new file -- route the launch through
`win_portability.no_console_creationflags()` instead.

Scope excludes test trees (a regression test's job is to name the defect) and
`spawn_policy/windowless.py`-style sites are baseline entries, not exemptions.
"""

from __future__ import annotations

import ast
import re
from collections import Counter
from functools import lru_cache
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent

#: negative-spec -- never narrow back to `coordinator_core/`; add trees, never remove one.
_SCANNED_TREES = ("coordinator_core", "coordinator", "scripts", "bin")
_EXCLUDED_DIR_NAMES = frozenset({"tests", "__pycache__", "_vendor", "node_modules"})

_SPAWN_FUNCS = frozenset({"run", "Popen", "call", "check_call", "check_output"})
_HELPERS = frozenset(
    {
        "no_console_creationflags",
        "no_console_passthrough_kwargs",
        "leaf_spawn_creationflags",
        "no_console_kwargs",
    }
)
#: Helpers whose mapping already carries `startupinfo`.
_STARTUPINFO_HELPERS = frozenset(
    {"no_console_creationflags", "no_console_passthrough_kwargs", "no_console_kwargs"}
)

_CATEGORIES = (
    "create_new_console",
    "pythonw",
    "startfile",
    "shellexecute",
    "cmd_start",
    "start_process",
    "explorer",
    "difftool",
    "editor",
    "raw_spawn",
    "dup_startupinfo",
)

_CMD_START_RE = re.compile(r"\bcmd(?:\.exe)?\"?\s+/c\s+(?:\"\"\s+)?start\b", re.IGNORECASE)
_EXPLORER_RE = re.compile(r"^\s*\"?explorer(?:\.exe)?\"?(?:\s|$)", re.IGNORECASE)


def _call_name(node: object) -> str:
    if not isinstance(node, ast.Call):
        return ""
    f = node.func
    return f.id if isinstance(f, ast.Name) else getattr(f, "attr", "")


def _docstring_nodes(tree: ast.AST) -> set[int]:
    """ids of Constant nodes that are bare-expression prose (docstrings, string statements)."""
    out: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            out.add(id(node.value))
    return out


def _startupinfo_bound_names(tree: ast.AST) -> set[str]:
    bound: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and _call_name(node.value) in _STARTUPINFO_HELPERS:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            bound |= {t.id for t in targets if isinstance(t, ast.Name)}
    return bound


def _subprocess_names(tree: ast.AST) -> tuple[set[str], set[str]]:
    """(module aliases for subprocess, bare names imported from subprocess that spawn)."""
    modules: set[str] = set()
    funcs: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.name == "subprocess":
                    modules.add(a.asname or "subprocess")
        elif isinstance(node, ast.ImportFrom) and node.module == "subprocess":
            for a in node.names:
                if a.name in _SPAWN_FUNCS:
                    funcs.add(a.asname or a.name)
    return modules, funcs


def _splats_startupinfo(kw: ast.keyword, bound: set[str]) -> bool:
    if kw.arg is not None:
        return False
    if _call_name(kw.value) in _STARTUPINFO_HELPERS:
        return True
    return isinstance(kw.value, ast.Name) and kw.value.id in bound


def _pos(node: ast.AST) -> tuple[int, int]:
    return node.lineno, node.col_offset


def _is_str(node: object, *values: str) -> bool:
    return isinstance(node, ast.Constant) and node.value in values


def _is_none(node: object) -> bool:
    return isinstance(node, ast.Constant) and node.value is None


_FUNC_NODES = (ast.FunctionDef, ast.AsyncFunctionDef)


class _Flags:
    """Answers whether a `**` splat in one module carries creationflags."""

    def __init__(self, tree: ast.AST) -> None:
        #: id(node) -> enclosing function (None at module level).
        self.scope: dict[int, ast.AST | None] = {}
        self.functions: dict[str, list[ast.AST]] = {}
        self.binds: dict[int, set[str]] = {}
        #: (id(scope) or 0, name) -> [(position, bound expression, or True for a key write)]
        self.events: dict[tuple[int, str], list[tuple[tuple[int, int], object]]] = {}
        self.returns: dict[int, list[ast.Return]] = {}
        self.memo: dict[tuple, bool] = {}
        self._visit(tree, None)

    def _visit(self, node: ast.AST, scope: ast.AST | None) -> None:
        self.scope[id(node)] = scope
        self._record(node, scope)
        if isinstance(node, _FUNC_NODES):
            self.functions.setdefault(node.name, []).append(node)
            a = node.args
            params = [*a.posonlyargs, *a.args, *a.kwonlyargs, a.vararg, a.kwarg]
            self.binds[id(node)] = {p.arg for p in params if p is not None}
            scope = node
        for child in ast.iter_child_nodes(node):
            self._visit(child, scope)

    def _record(self, node: ast.AST, scope: ast.AST | None) -> None:
        key = id(scope) if scope is not None else 0

        def event(name: str, value: object) -> None:
            self.events.setdefault((key, name), []).append((_pos(node), value))

        if scope is not None and isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            self.binds[key].add(node.id)
        if isinstance(node, ast.Return) and scope is not None:
            self.returns.setdefault(key, []).append(node)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
            for t in node.targets if isinstance(node, ast.Assign) else [node.target]:
                if isinstance(t, ast.Name):
                    event(t.id, node.value)
                elif (
                    isinstance(t, ast.Subscript)
                    and isinstance(t.value, ast.Name)
                    and _is_str(t.slice, "creationflags")
                ):
                    event(t.value.id, True)
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
        ):
            name = node.func.value.id
            if node.func.attr == "setdefault" and node.args and _is_str(node.args[0], "creationflags"):
                event(name, True)
            elif node.func.attr == "update":
                for arg in node.args:
                    event(name, arg)
                for kw in node.keywords:
                    if kw.arg in (None, "creationflags"):
                        event(name, True if kw.arg else kw.value)

    def carries(
        self, expr: object, scope: ast.AST | None, pos: tuple[int, int], seen: frozenset = frozenset()
    ) -> bool:
        def sub(e: object) -> bool:
            return self.carries(e, scope, pos, seen)

        if expr is True:
            return True
        if isinstance(expr, ast.Dict):
            return any(
                _is_str(k, "creationflags") or (k is None and sub(v)) for k, v in zip(expr.keys, expr.values)
            )
        if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.BitOr):
            return sub(expr.left) or sub(expr.right)
        if isinstance(expr, ast.IfExp):
            return sub(expr.body) or sub(expr.orelse)
        if isinstance(expr, ast.Name):
            owner = scope
            while owner is not None and expr.id not in self.binds[id(owner)]:
                owner = self.scope[id(owner)]
            key = (id(owner) if owner is not None else 0, expr.id)
            memo = (*key, pos)
            if memo not in self.memo:
                events = self.events.get(key, [])
                self.memo[memo] = any(p < pos and self.carries(v, owner, p, seen) for p, v in events)
            return self.memo[memo]
        if not isinstance(expr, ast.Call):
            return False
        name = _call_name(expr)
        if name in _HELPERS:
            return True
        if not isinstance(expr.func, ast.Name):
            return False
        if name == "dict":
            return any(sub(a) for a in expr.args) or any(
                k.arg == "creationflags" or (k.arg is None and sub(k.value)) for k in expr.keywords
            )
        if name in seen:
            return False
        return any(
            self.carries(r.value, fn, _pos(r), seen | {name})
            for fn in self.functions.get(name, [])
            for r in self.returns.get(id(fn), [])
        )


def _platform_test(test: ast.expr) -> tuple[bool, bool]:
    """(Windows is ruled out when `test` is true, Windows is ruled out when `test` is false)."""
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        when_true, when_false = _platform_test(test.operand)
        return when_false, when_true
    if (isinstance(test, ast.Name) and test.id == "IS_WIN") or (
        isinstance(test, ast.Attribute) and test.attr == "IS_WIN"
    ):
        return False, True
    if not (isinstance(test, ast.Compare) and len(test.ops) == 1 and isinstance(test.left, ast.Attribute)):
        return False, False
    left, op, right = test.left, test.ops[0], test.comparators[0]
    subject = (getattr(left.value, "id", ""), left.attr)
    if not isinstance(op, (ast.Eq, ast.NotEq)):
        return False, False
    if (subject == ("sys", "platform") and _is_str(right, "win32")) or (
        subject == ("os", "name") and _is_str(right, "nt")
    ):
        result = (False, True)
    elif subject == ("sys", "platform") and _is_str(right, "darwin", "linux"):
        result = (True, False)
    else:
        return False, False
    return result if isinstance(op, ast.Eq) else (result[1], result[0])


def _always_leaves(body: list[ast.stmt]) -> bool:
    if not body:
        return False
    last = body[-1]
    if isinstance(last, ast.If):
        return _always_leaves(last.body) and _always_leaves(last.orelse)
    return isinstance(last, (ast.Return, ast.Raise, ast.Continue))


def _non_windows_nodes(tree: ast.AST) -> set[int]:
    """ids of nodes a platform test keeps from running on Windows."""
    out: set[int] = set()

    def block(stmts: list, excluded: bool) -> None:
        for stmt in stmts:
            if excluded:
                out.update(id(n) for n in ast.walk(stmt))
            elif isinstance(stmt, ast.If):
                when_true, when_false = _platform_test(stmt.test)
                block(stmt.body, when_true)
                block(stmt.orelse, when_false)
                excluded = when_false and _always_leaves(stmt.body)
            else:
                for field in ("body", "orelse", "finalbody"):
                    block(getattr(stmt, field, []), False)
                for part in [*getattr(stmt, "handlers", []), *getattr(stmt, "cases", [])]:
                    block(part.body, False)

    block(getattr(tree, "body", []), False)
    return out


_RE_FUNCS = frozenset({"compile", "search", "match", "fullmatch", "findall", "finditer", "split", "sub", "subn"})
_POSITIONAL_WORDS = frozenset({"explorer", "explorer.exe", "pythonw", "pythonw.exe", "start-process"})
_LAUNCHERS = frozenset({"cmd", "powershell", "pwsh", "start", "start-process"})


def _in_launch_position(elts: list, i: int) -> bool:
    if i == 0:
        return elts[0].value.lower() != "start-process"
    for prev in reversed(elts[:i]):
        if isinstance(prev, ast.Starred):
            return True
        if not (isinstance(prev, ast.Constant) and isinstance(prev.value, str)):
            # A resolved program path at the head, with only switches after it, may be a shell.
            return prev is elts[0] and i > 1
        word = prev.value.lower()
        if re.split(r"[\\/]", word)[-1].removesuffix(".exe") in _LAUNCHERS:
            return True
        if not word.startswith(("-", "/")):
            return False
    return False


def _non_launch_literals(tree: ast.AST) -> set[int]:
    """ids of string constants that are compared, matched or listed, never launched."""
    out: set[int] = set()

    def skip(node: object) -> None:
        for e in node.elts if isinstance(node, (ast.Tuple, ast.List, ast.Set)) else [node]:
            out.add(id(e))

    for node in ast.walk(tree):
        if isinstance(node, ast.Compare):
            for operand in [node.left, *node.comparators]:
                skip(operand)
        elif isinstance(node, ast.Set):
            skip(node)
        elif isinstance(node, ast.Call):
            func, name = node.func, _call_name(node)
            if isinstance(func, ast.Name) and name in ("set", "frozenset"):
                for arg in node.args:
                    skip(arg)
            elif isinstance(func, ast.Attribute) and getattr(func.value, "id", "") == "re" and name in _RE_FUNCS:
                for pattern in node.args[:1] + [k.value for k in node.keywords if k.arg == "pattern"]:
                    out.update(id(n) for n in ast.walk(pattern))
            elif isinstance(func, ast.Attribute) and name in ("startswith", "endswith", "replace"):
                for arg in node.args[:1] if name == "replace" else node.args:
                    skip(arg)
        if isinstance(node, (ast.List, ast.Tuple)):
            for i, e in enumerate(node.elts):
                if (
                    isinstance(e, ast.Constant)
                    and isinstance(e.value, str)
                    and e.value.lower() in _POSITIONAL_WORDS
                    and not _in_launch_position(node.elts, i)
                ):
                    out.add(id(e))
    return out


def _mask_only_nodes(tree: ast.AST) -> set[int]:
    """ids of CREATE_NEW_CONSOLE references used only to test flag bits."""
    parents = {id(child): node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    reads: dict[str, list[ast.AST]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            reads.setdefault(node.id, []).append(node)

    def top_of_or(node: ast.AST) -> tuple[ast.AST, ast.AST | None]:
        parent = parents.get(id(node))
        while isinstance(parent, ast.BinOp) and isinstance(parent.op, ast.BitOr):
            node, parent = parent, parents.get(id(parent))
        return node, parent

    def masked(node: ast.AST) -> bool:
        parent = top_of_or(node)[1]
        return isinstance(parent, ast.BinOp) and isinstance(parent.op, ast.BitAnd)

    def name_masked(name: ast.AST, seen: frozenset = frozenset()) -> bool:
        ident = getattr(name, "id", "")
        uses = reads.get(ident, [])
        return ident not in seen and bool(uses) and all(use_masked(u, seen | {ident}) for u in uses)

    def use_masked(use: ast.AST, seen: frozenset) -> bool:
        top, parent = top_of_or(use)
        if isinstance(parent, (ast.Assign, ast.AnnAssign)) and parent.value is top:
            targets = parent.targets if isinstance(parent, ast.Assign) else [parent.target]
            return all(name_masked(t, seen) for t in targets)
        return masked(use)

    out: set[int] = set()
    for node in ast.walk(tree):
        ref = node.id if isinstance(node, ast.Name) else getattr(node, "attr", "")
        if ref.lstrip("_") != "CREATE_NEW_CONSOLE":
            continue
        top, parent = top_of_or(node)
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            ok = name_masked(node)
        elif isinstance(parent, (ast.Assign, ast.AnnAssign)) and parent.value is top:
            targets = parent.targets if isinstance(parent, ast.Assign) else [parent.target]
            ok = all(name_masked(t) for t in targets)
        else:
            ok = masked(node)
        if ok:
            out.add(id(node))
    return out


def _launches_start_process(low: str) -> bool:
    return low == "start-process" or re.search(r"(?<!`)start-process(?=\s)", low) is not None


_LITERAL_WORDS = re.compile(
    r"pythonw|create_new_console|shellexecute|cmd|start-process|explorer|difftool|mergetool|editor|visual"
)


def _literal_categories(text: str) -> list[str]:
    low = text.lower()
    if not _LITERAL_WORDS.search(low):
        return []
    found = {
        "pythonw": re.search(r"pythonw(?!arnings)", low),
        "create_new_console": "create_new_console" in low,
        "shellexecute": "shellexecute" in low,
        "cmd_start": _CMD_START_RE.search(text),
        "start_process": _launches_start_process(low) and not re.search(r"-windowstyle\s+hidden", low),
        "explorer": _EXPLORER_RE.match(text),
        "difftool": low in ("difftool", "mergetool") or re.search(r"\bgit\s+(?:difftool|mergetool)\b", low),
        "editor": text in ("EDITOR", "VISUAL"),
    }
    return [cat for cat, hit in found.items() if hit]


def _scan_tree(tree: ast.AST) -> list[tuple[str, int]]:
    """Each exclusion pass runs only once a node needs it: most modules hold no candidate."""
    mods, funcs = _subprocess_names(tree)
    prose = lru_cache(None)(lambda: _docstring_nodes(tree) | _non_launch_literals(tree))
    bound = lru_cache(None)(lambda: _startupinfo_bound_names(tree))
    flags = lru_cache(None)(lambda: _Flags(tree))
    non_windows = lru_cache(None)(lambda: _non_windows_nodes(tree))
    masks = lru_cache(None)(lambda: _mask_only_nodes(tree))
    hits: list[tuple[str, int]] = []

    def add(cat: str, node: ast.AST) -> None:
        hits.append((cat, node.lineno))

    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            if node.attr == "CREATE_NEW_CONSOLE":
                if id(node) not in masks():
                    add("create_new_console", node)
            elif node.attr == "startfile":
                add("startfile", node)
            elif node.attr.startswith("ShellExecute"):
                add("shellexecute", node)
        elif isinstance(node, ast.Name):
            if node.id.lstrip("_") == "CREATE_NEW_CONSOLE":
                if id(node) not in masks():
                    add("create_new_console", node)
            elif node.id.startswith("ShellExecute"):
                add("shellexecute", node)
        elif isinstance(node, ast.ImportFrom):
            for a in node.names:
                if node.module == "os" and a.name == "startfile":
                    add("startfile", node)
        elif isinstance(node, (ast.List, ast.Tuple)):
            lowered = [
                e.value.lower() if isinstance(e, ast.Constant) and isinstance(e.value, str) else None
                for e in node.elts
            ]
            for i in range(len(lowered) - 2):
                if (
                    lowered[i] in ("cmd", "cmd.exe")
                    and lowered[i + 1] == "/c"
                    and lowered[i + 2] is not None
                    and lowered[i + 2].startswith("start")
                ):
                    add("cmd_start", node)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            cats = _literal_categories(node.value)
            if cats and id(node) not in prose():
                for cat in cats:
                    add(cat, node)
        if isinstance(node, ast.Call):
            func = node.func
            is_spawn = (
                isinstance(func, ast.Attribute)
                and func.attr in _SPAWN_FUNCS
                and isinstance(func.value, ast.Name)
                and func.value.id in mods
            ) or (isinstance(func, ast.Name) and func.id in funcs)
            if any(k.arg == "startupinfo" for k in node.keywords) and any(
                _splats_startupinfo(k, bound()) for k in node.keywords
            ):
                add("dup_startupinfo", node)
            if not is_spawn or any(k.arg == "creationflags" for k in node.keywords) or id(node) in non_windows():
                continue
            if any(
                (k.arg == "preexec_fn" and not _is_none(k.value))
                or (k.arg is None and flags().carries(k.value, flags().scope[id(node)], _pos(node)))
                for k in node.keywords
            ):
                continue
            add("raw_spawn", node)
    return sorted(set(hits))


def scan_source(text: str, filename: str = "<synthetic>") -> list[tuple[str, int]]:
    """(category, lineno) hits in one module's source; empty on a syntax error."""
    try:
        return _scan_tree(ast.parse(text, filename=filename))
    except (SyntaxError, ValueError):
        return []


def _scan_path(path: Path) -> list[tuple[str, int]]:
    try:
        return scan_source(path.read_text(encoding="utf-8"), str(path))
    except (OSError, UnicodeDecodeError):
        return []


def _live_modules() -> list[Path]:
    out: list[Path] = []
    for tree in _SCANNED_TREES:
        root = _REPO_ROOT / tree
        if not root.is_dir():
            continue
        for path in root.rglob("*.py"):
            parts = set(path.relative_to(root).parts)
            if parts & _EXCLUDED_DIR_NAMES or path.name.startswith("test_"):
                continue
            out.append(path)
    return sorted(out)


def _census() -> dict[str, dict[str, int]]:
    """{relpath: {category: count}} for every live module with at least one hit."""
    return _census_of(_REPO_ROOT)


@lru_cache(maxsize=2)
def _census_of(root: Path) -> dict[str, dict[str, int]]:
    census: dict[str, dict[str, int]] = {}
    for path in _live_modules():
        counts = Counter(cat for cat, _ in _scan_path(path))
        if counts:
            census[path.relative_to(root).as_posix()] = dict(counts)
    return census


# ---------------------------------------------------------------------------
# Frozen baseline: pre-existing hits at authoring. Ratchet -- shrink, never grow.
# ---------------------------------------------------------------------------
_BASELINE: dict[str, dict[str, int]] = {
    'coordinator/bin/age-sweep-lessons.py': {'raw_spawn': 2},
    'coordinator/bin/claude-author.py': {'raw_spawn': 1},
    'coordinator/bin/cross-repo-memo.py': {'editor': 1, 'raw_spawn': 1},
    'coordinator/bin/spinoff-deliverable-and-commit.py': {'raw_spawn': 2},
    'coordinator/bin/unimatrix-install.py': {'pythonw': 1},
    'coordinator/bin/workday-complete-reconcile.py': {'raw_spawn': 2},
    'coordinator/bin/workday-complete-step9-append-changelog.py': {'raw_spawn': 1},
    'coordinator/lib/install/coordinator_install.py': {'explorer': 1},
    'coordinator/lib/percolate/doc_path_refs.py': {'raw_spawn': 1},
    'coordinator/lib/percolate/resolve_target.py': {'raw_spawn': 1},
    'coordinator/lib/resolve-coordinator-clone.py': {'raw_spawn': 2},
    'coordinator/lib/settings_hook_identity.py': {'raw_spawn': 1},
    'coordinator/scripts/setup-github-auth-1password.py': {'raw_spawn': 1},
    'coordinator/scripts/setup.py': {'raw_spawn': 1},
    'coordinator_core/benchmarks/leaf_spawn_migration_verify.py': {'raw_spawn': 1},
    'coordinator_core/benchmarks/process_time.py': {'raw_spawn': 1},
    # Tripwire: names os.startfile to replace it with a function that raises; launches nothing.
    'coordinator_core/conftest.py': {'startfile': 3},
    # Task Scheduler starts it, so no creation flag can be passed; python.exe there opens a console.
    'coordinator_core/install/host_sampler_scheduler.py': {'pythonw': 1},
    'coordinator_core/ops/session_ceremonies.py': {'raw_spawn': 1},
    'coordinator_core/ops/verify_no_powershell_flash.py': {'raw_spawn': 1},
    'coordinator_core/percolate/publish_lease.py': {'raw_spawn': 1},
    'coordinator_core/pyresolve.py': {'pythonw': 3},
    'scripts/cloud_setup.py': {'raw_spawn': 1},
    'scripts/rag_work_target_index.py': {'raw_spawn': 3},
}

_INTERACTIVE_LAUNCHERS = frozenset(
    {
        "coordinator/bin/agy-coordinator.py",
        "coordinator/bin/grok-coordinator.py",
        "coordinator/bin/muse-coordinator.py",
        "coordinator/bin/vibe-coordinator.py",
        "coordinator/bin/unimatrix-codex-launch.py",
        "coordinator/bin/unimatrix-emergency.py",
    }
)
#: Not a launcher: `_invoke_spawn_kw` states zero only when the parent already owns a console.
_PARENT_CONSOLE_ZERO_FLAG = frozenset({"coordinator/bin/lib/cc_invoke.py"})


def _states_zero_creationflags(tree: ast.AST) -> bool:
    """A literal zero creationflags: on a subprocess call or `dict()`, in a dict display, or written
    to a `"creationflags"` key by subscript or `setdefault`."""
    mods, funcs = _subprocess_names(tree)

    def zero(v: ast.AST) -> bool:
        return isinstance(v, ast.Constant) and type(v.value) is int and v.value == 0

    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            if any(_is_str(k, "creationflags") and zero(v) for k, v in zip(node.keys, node.values)):
                return True
        elif isinstance(node, ast.Assign):
            if zero(node.value) and any(
                isinstance(t, ast.Subscript) and _is_str(t.slice, "creationflags") for t in node.targets
            ):
                return True
        elif isinstance(node, ast.Call):
            func = node.func
            if (
                _call_name(node) == "setdefault"
                and len(node.args) == 2
                and _is_str(node.args[0], "creationflags")
                and zero(node.args[1])
            ):
                return True
            is_spawn = (
                isinstance(func, ast.Attribute)
                and func.attr in _SPAWN_FUNCS
                and isinstance(func.value, ast.Name)
                and func.value.id in mods
            ) or (isinstance(func, ast.Name) and func.id in funcs)
            is_dict = isinstance(func, ast.Name) and func.id == "dict"
            if (is_spawn or is_dict) and any(k.arg == "creationflags" and zero(k.value) for k in node.keywords):
                return True
    return False


def test_scan_actually_covers_the_trees_it_claims() -> None:
    """The sweep must not pass by scanning nothing."""
    modules = _live_modules()
    assert len(modules) > 200, f"sweep collected only {len(modules)} modules -- scan is broken"
    for tree in _SCANNED_TREES:
        if (_REPO_ROOT / tree).is_dir():
            assert any(p.is_relative_to(_REPO_ROOT / tree) for p in modules), (
                f"declared tree {tree!r} contributed no modules to the sweep"
            )


def _offenders(census: dict[str, dict[str, int]]) -> list[str]:
    offenders: list[str] = []
    for rel, counts in sorted(census.items()):
        frozen = _BASELINE.get(rel)
        if frozen is None:
            offenders.append(f"{rel}: new file with {dict(sorted(counts.items()))}")
            continue
        for cat, n in sorted(counts.items()):
            if n > frozen.get(cat, 0):
                offenders.append(f"{rel}: {cat} {n} > baseline {frozen.get(cat, 0)}")
    return offenders


def test_no_new_gui_side_effect_launch_beyond_the_frozen_baseline() -> None:
    offenders = _offenders(_census())
    assert not offenders, (
        "A launch that raises a visible window, focus steal or AppStarting cursor landed. Route the "
        "spawn through coordinator_core.win_portability.no_console_creationflags() (splat it; never "
        "pythonw -- use console_python(); never CREATE_NEW_CONSOLE; no startupinfo= beside the splat). "
        "Do not add a baseline entry.\n  " + "\n  ".join(offenders)
    )


def test_planted_launch_is_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    planted = tmp_path / "coordinator_core" / "planted.py"
    planted.parent.mkdir()
    planted.write_text("import subprocess\nsubprocess.run(['git', 'status'])\n", encoding="utf-8")
    monkeypatch.setattr(f"{__name__}._REPO_ROOT", tmp_path)
    assert _offenders(_census()) == ["coordinator_core/planted.py: new file with {'raw_spawn': 1}"]

    rel, counts = next(iter(_BASELINE.items()))
    cat, n = next(iter(counts.items()))
    assert _offenders({rel: {**counts, cat: n + 1}}) == [f"{rel}: {cat} {n + 1} > baseline {n}"]


def test_baseline_has_no_stale_entry() -> None:
    """Ratchets only shrink: an entry whose file or hits are all gone must be deleted."""
    census = _census()
    stale: list[str] = []
    for rel, counts in sorted(_BASELINE.items()):
        if not (_REPO_ROOT / rel).is_file():
            stale.append(f"{rel}: file gone")
            continue
        live = census.get(rel, {})
        for cat, n in sorted(counts.items()):
            if live.get(cat, 0) == 0:
                stale.append(f"{rel}: {cat} baseline {n}, live 0 -- delete it")
    assert not stale, "Baseline above the live count; shrink it:\n  " + "\n  ".join(stale)


def test_only_interactive_launchers_state_zero_creationflags() -> None:
    """A zero flag satisfies `raw_spawn`, so a new one must be added here on purpose."""
    stated = set()
    for path in _live_modules():
        source = path.read_text(encoding="utf-8")
        if "creationflags" in source and _states_zero_creationflags(ast.parse(source)):
            stated.add(path.relative_to(_REPO_ROOT).as_posix())
    assert stated == _INTERACTIVE_LAUNCHERS | _PARENT_CONSOLE_ZERO_FLAG

    for source, expected in (
        ("import subprocess\nsubprocess.run(['x'], creationflags=0)\n", True),
        ("kw = {'creationflags': 0}\n", True),
        ("kw = dict(creationflags=0)\n", True),
        ("kw['creationflags'] = 0\n", True),
        ("kw.setdefault('creationflags', 0)\n", True),
        ("kw.get('creationflags', 0)\n", False),
        ('"""subprocess.run(x, creationflags=0) and {"creationflags": 0}."""\n', False),
        ("import subprocess\nsubprocess.run(['x'], creationflags=flags)\n", False),
        ("import other\nother.run(['x'], creationflags=0)\n", False),
    ):
        assert _states_zero_creationflags(ast.parse(source)) is expected, source


def test_documented_inline_creationflags_carve_out_passes_the_guard() -> None:
    """`resolve_coordinator_clone.py`'s inline getattr(subprocess, "CREATE_NO_WINDOW", 0) is
    explicit creationflags, which satisfies the guard without a baseline entry."""
    live = [p for p in _live_modules() if p.name == "resolve_coordinator_clone.py"]
    assert live, "resolve_coordinator_clone.py moved; re-point this pin, do not delete it"
    for path in live:
        assert not [h for h in _scan_path(path) if h[0] == "raw_spawn"], f"{path} trips raw_spawn"


# ---------------------------------------------------------------------------
# The guard fails on each defect class (synthetic modules; both sides pinned).
# ---------------------------------------------------------------------------
_DEFECTS = {
    "pythonw": ("pythonw", "import subprocess\nsubprocess.run(['pythonw.exe', 'x.py'], creationflags=0)\n"),
    "create_new_console": (
        "create_new_console",
        "import subprocess\nsubprocess.run(['x'], creationflags=subprocess.CREATE_NEW_CONSOLE)\n",
    ),
    "startfile": ("startfile", "import os\nos.startfile('x.txt')\n"),
    "shellexecute": ("shellexecute", "import ctypes\nctypes.windll.shell32.ShellExecuteW(0, 'open', 'x', None, None, 1)\n"),
    "cmd_start_string": ("cmd_start", "import os\nos.system('cmd /c start notepad')\n"),
    "cmd_start_argv": (
        "cmd_start",
        "import subprocess\nsubprocess.run(['cmd', '/c', 'start', 'x'], creationflags=0)\n",
    ),
    "start_process": ("start_process", "CMD = 'powershell -Command Start-Process notepad'\n"),
    "explorer": ("explorer", "import subprocess\nsubprocess.run(['explorer.exe', 'C:/x'], creationflags=0)\n"),
    "difftool": ("difftool", "ARGV = ['git', 'difftool', 'HEAD']\n"),
    "mergetool": ("difftool", "ARGV = ['git', 'mergetool']\n"),
    "editor": ("editor", "import os\ne = os.environ.get('EDITOR')\n"),
    "raw_run": ("raw_spawn", "import subprocess\nsubprocess.run(['git', 'status'])\n"),
    "raw_popen": ("raw_spawn", "import subprocess as sp\nsp.Popen(['git', 'status'])\n"),
    "raw_from_import": ("raw_spawn", "from subprocess import check_output\ncheck_output(['git', 'status'])\n"),
    "unrelated_splat": ("raw_spawn", "import subprocess\nsubprocess.run(['x'], **extra)\n"),
    "dup_startupinfo": (
        "dup_startupinfo",
        "import subprocess\nfrom coordinator_core.win_portability import no_console_creationflags\n"
        "subprocess.run(['x'], startupinfo=si, **no_console_creationflags())\n",
    ),
    "dup_startupinfo_bound": (
        "dup_startupinfo",
        "import subprocess\nkw = no_console_creationflags()\nsubprocess.run(['x'], startupinfo=si, **kw)\n",
    ),
    "dict_without_key": ("raw_spawn", "import subprocess\nkw = {'cwd': '.'}\nsubprocess.run(['x'], **kw)\n"),
    "key_set_in_other_function": (
        "raw_spawn",
        "import subprocess\ndef a(kw):\n    kw['creationflags'] = 0\ndef b(kw):\n    subprocess.run(['x'], **kw)\n",
    ),
    "key_set_after_call": (
        "raw_spawn",
        "import subprocess\nkw = {}\nsubprocess.run(['x'], **kw)\nkw['creationflags'] = 0\n",
    ),
    "local_shadows_module_dict": (
        "raw_spawn",
        "import subprocess\nkw = {'creationflags': 0}\ndef f():\n    kw = {}\n    subprocess.run(['x'], **kw)\n",
    ),
    "closure_without_flags": (
        "raw_spawn",
        "import subprocess\nkw = {'creationflags': 0}\ndef f():\n    kw = {}\n    def run(a):\n"
        "        subprocess.run(a, **kw)\n    return run\n",
    ),
    "unrelated_function_splat": (
        "raw_spawn",
        "import subprocess\ndef k():\n    return {'cwd': '.'}\nsubprocess.run(['x'], **k())\n",
    ),
    "preexec_none": ("raw_spawn", "import subprocess\nsubprocess.Popen(['x'], preexec_fn=None)\n"),
    "new_session_only": ("raw_spawn", "import subprocess\nsubprocess.Popen(['x'], start_new_session=True)\n"),
    "windows_branch": (
        "raw_spawn",
        "import subprocess, sys\nif sys.platform == 'win32':\n    subprocess.run(['x'])\n",
    ),
    "else_of_non_windows_test": (
        "raw_spawn",
        "import os, subprocess\nif os.name != 'nt':\n    pass\nelse:\n    subprocess.run(['x'])\n",
    ),
    "windows_test_without_return": (
        "raw_spawn",
        "import subprocess\ndef f():\n    if IS_WIN:\n        pass\n    subprocess.run(['x'])\n",
    ),
    "after_non_darwin_without_raise": (
        "raw_spawn",
        "import subprocess, sys\ndef f():\n    if sys.platform != 'darwin':\n        pass\n    subprocess.run(['x'])\n",
    ),
    "other_test": ("raw_spawn", "import subprocess\nif verbose:\n    pass\nelse:\n    subprocess.run(['x'])\n"),
    "powershell_argv": ("start_process", "ARGV = ['powershell', 'Start-Process', 'notepad']\n"),
    "powershell_switch_argv": ("start_process", "ARGV = ['powershell', '-Command', 'Start-Process', 'notepad']\n"),
    "cmd_explorer_argv": ("explorer", "ARGV = ['cmd', '/c', 'explorer', path]\n"),
    "starred_explorer_argv": ("explorer", "ARGV = [*prefix, 'explorer', path]\n"),
    "resolved_shell_argv": ("start_process", "ARGV = [pwsh, '-Command', 'Start-Process', 'notepad']\n"),
    "pythonw_replacement": ("pythonw", "exe = sys.executable.replace('python.exe', 'pythonw.exe')\n"),
    "explorer_argv_head": ("explorer", "ARGV = ('explorer', path)\n"),
    "pythonw_argv_head": ("pythonw", "ARGV = ['pythonw.exe', 'x.py']\n"),
    "start_process_fstring": ("start_process", "cmd = f'powershell Start-Process {exe}'\n"),
    "start_process_bare_string": ("start_process", "program = 'Start-Process'\n"),
    "pythonw_argument": ("pythonw", "exe = path.with_name('pythonw.exe')\n"),
    "console_flag_through_name": (
        "create_new_console",
        "import subprocess\nf = subprocess.CREATE_NEW_CONSOLE\nsubprocess.run(['x'], creationflags=f)\n",
    ),
    "console_mask_also_passed": (
        "create_new_console",
        "import subprocess\nf = subprocess.CREATE_NEW_CONSOLE\nif g & f:\n    pass\n"
        "subprocess.run(['x'], creationflags=f)\n",
    ),
    "console_mask_combined_then_passed": (
        "create_new_console",
        "import subprocess\nf = subprocess.CREATE_NEW_CONSOLE\nk = f | 0x200\nif g & f:\n    pass\n"
        "subprocess.run(['x'], creationflags=k)\n",
    ),
}


@pytest.mark.parametrize("name", sorted(_DEFECTS))
def test_guard_flags_each_defect_class(name: str, tmp_path: Path) -> None:
    category, source = _DEFECTS[name]
    module = tmp_path / "synthetic.py"
    module.write_text(source, encoding="utf-8")
    assert category in {cat for cat, _ in _scan_path(module)}, f"{name} not flagged as {category}"


_CLEAN = {
    "helper_splat": (
        "import subprocess\nfrom coordinator_core.win_portability import no_console_creationflags\n"
        "subprocess.run(['x'], **no_console_creationflags())\n"
    ),
    "passthrough_splat": "import subprocess\nsubprocess.run(['x'], **no_console_passthrough_kwargs())\n",
    "leaf_splat": "import subprocess\nsubprocess.Popen(['x'], **leaf_spawn_creationflags())\n",
    "bound_splat": "import subprocess\n_NC = no_console_creationflags()\nsubprocess.run(['x'], **_NC)\n",
    "explicit_creationflags": "import subprocess\nsubprocess.run(['x'], creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))\n",
    "hidden_start_process": "CMD = 'powershell Start-Process x -WindowStyle Hidden'\n",
    "prose_only": (
        '"""Never pythonw, never CREATE_NEW_CONSOLE, never os.startfile, never cmd /c start."""\n'
        "# pythonw CREATE_NEW_CONSOLE explorer difftool\n"
        "def f():\n    '''pythonw.exe is forbidden here.'''\n"
    ),
    "non_spawn_run": "import other\nother.run(['x'])\n",
    "dict_display_splat": "import subprocess\nkw = {'creationflags': 0}\nsubprocess.run(['x'], **kw)\n",
    "derived_dict_splat": (
        "import subprocess\na = {**no_console_creationflags()}\nb = dict(a) if x else {}\nc = b | {'cwd': '.'}\n"
        "subprocess.run(['x'], **c)\n"
    ),
    "key_assigned": "import subprocess\ndef f(kw):\n    kw['creationflags'] = 0\n    subprocess.run(['x'], **kw)\n",
    "key_setdefault": (
        "import subprocess\ndef f(**kw):\n    kw.setdefault('creationflags', 0)\n    subprocess.run(['x'], **kw)\n"
    ),
    "key_update": (
        "import subprocess\ndef f():\n    kw: dict = {}\n    kw.update(leaf_spawn_creationflags())\n"
        "    subprocess.run(['x'], **kw)\n"
    ),
    "local_function_splat": (
        "import subprocess\ndef k():\n    if x:\n        kw = dict(no_console_creationflags())\n        return kw\n"
        "    return {}\nsubprocess.run(['x'], **k())\n"
    ),
    "closure_splat": (
        "import subprocess\ndef f():\n    kw = no_console_passthrough_kwargs()\n"
        "    def run(a):\n        subprocess.run(a, **kw)\n    return run\n"
    ),
    "plain_dict_beside_startupinfo": (
        "import subprocess\nkw = leaf_spawn_creationflags()\nsubprocess.run(['x'], startupinfo=si, **kw)\n"
    ),
    "preexec_fn": "import subprocess\nsubprocess.Popen(['x'], preexec_fn=setup)\n",
    "else_of_windows_test": "import subprocess\nif IS_WIN:\n    pass\nelse:\n    subprocess.run(['x'])\n",
    "non_windows_body": "import subprocess, sys\nif sys.platform == 'linux':\n    subprocess.run(['x'])\n",
    "after_windows_return": (
        "import subprocess, sys\ndef f():\n    if sys.platform == 'win32':\n        return\n"
        "    try:\n        subprocess.run(['ps'])\n    except OSError:\n        pass\n"
    ),
    "after_non_darwin_raise": (
        "import subprocess, sys\ndef f():\n    if sys.platform != 'darwin':\n        raise SystemExit()\n"
        "    subprocess.run(['cc'])\n"
    ),
    "compared_words": (
        "a = low == 'pythonw.exe'\nb = low in ('start-process', 'start', 'explorer')\nc = 'EDITOR' in env\n"
        "d = {'start', 'start-process', 'difftool'}\ne = frozenset(['pwsh.exe', 'explorer.exe'])\n"
    ),
    "matched_words": (
        "import re\na = re.compile(r'python|pythonw|start-process ')\nb = s.startswith('start-process ')\n"
        "c = name.replace('pythonw', 'python')\n"
    ),
    "listed_words": (
        "A = ('nohup', 'disown', 'start-process', 'saps')\nB = ('svchost.exe', 'explorer.exe')\n"
        "C = ('start-process', 'saps')\n"
    ),
    "unlaunched_text": (
        "a = 'nohup|start-process|start&/b'\nb = 'a pid (`Start-Process -PassThru`)'\nc = '-W ignore -X pythonwarnings'\n"
    ),
    "console_mask": (
        "import subprocess\n_CREATE_NEW_CONSOLE = 0x10\nown = subprocess.CREATE_NEW_CONSOLE | subprocess.DETACHED_PROCESS\n"
        "if flags & own or flags & _CREATE_NEW_CONSOLE:\n    pass\n"
    ),
    "console_mask_combined": (
        "import subprocess\nown = subprocess.CREATE_NEW_CONSOLE | subprocess.DETACHED_PROCESS\n"
        "keeps = own | subprocess.CREATE_NEW_PROCESS_GROUP\nif flags & own or flags & keeps:\n    pass\n"
    ),
}


@pytest.mark.parametrize("name", sorted(_CLEAN))
def test_guard_passes_the_sanctioned_shapes(name: str, tmp_path: Path) -> None:
    module = tmp_path / "synthetic.py"
    module.write_text(_CLEAN[name], encoding="utf-8")
    assert _scan_path(module) == []


def test_root_conftest_sets_the_prompt_env_and_installs_the_seam() -> None:
    """The root conftest sets both git-prompt vars at import and calls the install; the install
    is gated off an xdist controller (execnet launch stays as xdist issues it)."""
    src = (_REPO_ROOT / "conftest.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    defaults = {
        n.args[0].value
        for n in ast.walk(tree)
        if isinstance(n, ast.Call)
        and getattr(n.func, "attr", "") == "setdefault"
        and n.args
        and isinstance(n.args[0], ast.Constant)
    }
    assert {"GIT_TERMINAL_PROMPT", "GCM_INTERACTIVE"} <= defaults
    configure = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "pytest_configure")
    installs = [n for n in ast.walk(configure) if _call_name(n) == "install_console_less_spawn_default"]
    assert installs, "pytest_configure no longer installs the console-less spawn default"
    assert "dist" in ast.unparse(configure), "install lost its xdist-controller gate"


def test_root_conftest_environment_is_live_when_the_root_conftest_loaded() -> None:
    import os
    import sys

    root_conftest = str(_REPO_ROOT / "conftest.py").lower()
    if not any(str(getattr(m, "__file__", "")).lower() == root_conftest for m in list(sys.modules.values())):
        pytest.skip("root conftest not loaded (coordinator_core rootdir regime)")
    assert "GIT_TERMINAL_PROMPT" in os.environ and "GCM_INTERACTIVE" in os.environ
    if sys.platform == "win32":
        import _winapi

        assert getattr(_winapi.CreateProcess, "_console_less_default", False)


def test_baseline_categories_are_known() -> None:
    for rel, counts in _BASELINE.items():
        assert set(counts) <= set(_CATEGORIES), f"{rel}: unknown category in {sorted(counts)}"
