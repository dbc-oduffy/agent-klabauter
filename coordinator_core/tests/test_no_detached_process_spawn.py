"""
coordinator_core.tests.test_no_detached_process_spawn — DETACHED_PROCESS is
forbidden in live engine code, because it is a console-window amplifier.

Why this guard exists, in one paragraph. `DETACHED_PROCESS` gives the child no
console at all. Every console-subsystem descendant of that child -- `git.exe`,
each hook interpreter, `claude.exe` itself -- then has no console to inherit and
allocates its OWN `conhost.exe`, WITH a visible window. A single detached spawn
therefore turns its whole process subtree into a window factory. The correct flag
is `CREATE_NO_WINDOW`, which gives the child a console that HAS no window; that
windowless console IS inherited, so one flag on the root spawn silences the
entire subtree.

The trap this guard is really aimed at. `DETACHED_PROCESS | CREATE_NO_WINDOW`
LOOKS like belt-and-braces suppression and is in fact a no-op: Win32 documents
`CREATE_NO_WINDOW` as ignored whenever `DETACHED_PROCESS` or
`CREATE_NEW_CONSOLE` is set. Two live sites in this engine carried exactly that
spelling and so read as console-suppressed while flashing; measured, the
combination was indistinguishable from bare `DETACHED_PROCESS` (6 visible
console windows across 3 spawns, versus 0 for `CREATE_NO_WINDOW` alone). A guard
that only forbade the bare form would have passed both of them, which is why
this one forbids the NAME outright rather than any particular combination.

Detached LIFETIME is not what `DETACHED_PROCESS` buys and is not lost by
dropping it -- measured, not assumed: Windows does not reap children on parent
exit, so a `CREATE_NO_WINDOW` child outlives a hard-killed parent identically.
Ctrl-C isolation is carried by `CREATE_NEW_PROCESS_GROUP`, which is untouched.

negative-spec -- this guard scans CODE, never prose. Docstrings and comments
naming `DETACHED_PROCESS` are how the surrounding negative-specs explain the
rule, and flagging those would force the explanation to be deleted in order to
satisfy the guard. Widen this to new spawn shapes; never narrow it to a single
flag combination, which is the exact hole that let the no-op spelling ship.

Sanctioned route, 2026-10-14: `git/run.py :: run_git` reaches `leaf_spawn_creationflags()`
only through `_console_flags`, and only for an argv `_is_leaf_argv` accepts against the closed
`_LEAF_CONSOLE_SUBCOMMANDS` list (subcommands that cannot spawn a descendant). It never spells
the forbidden name; `test_run_git_reaches_the_leaf_route_only_behind_the_classifier` pins that.

Measurement: `state/audits/2026-08-21-detached-process-console-window-storm.md`.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

_ENGINE_ROOT = Path(__file__).resolve().parent.parent
_REPO_ROOT = _ENGINE_ROOT.parent

#: Every tree in this repo that ships runnable Python, not just the engine
#: package. negative-spec -- do NOT narrow this back to `coordinator_core/`.
#: The three sites that carried the defect all happened to live there, and a
#: guard scoped to where today's instances happen to be is the "reports clean
#: because of what it declines to look at" failure this whole audit is about:
#: a new detached spawn under `coordinator/bin/` or `bin/` would have been
#: invisible. Add trees here as they appear; never remove one.
_SCANNED_TREES = ("coordinator_core", "coordinator", "bin", "scripts")

#: Test trees are excluded because a regression test's whole job is to assert
#: the flag is ABSENT, which requires naming it.
_EXCLUDED_DIR_NAMES = frozenset({"tests", "__pycache__", "_vendor", "node_modules"})

_FORBIDDEN = "DETACHED_PROCESS"


def _live_modules() -> list[Path]:
    out: list[Path] = []
    for tree in _SCANNED_TREES:
        root = _REPO_ROOT / tree
        if not root.is_dir():
            continue
        for path in root.rglob("*.py"):
            parts = set(path.relative_to(root).parts)
            if parts & _EXCLUDED_DIR_NAMES:
                continue
            if path.name.startswith("test_"):
                continue
            out.append(path)
    return sorted(out)


def test_scan_actually_covers_the_trees_it_claims() -> None:
    """The sweep must not pass by scanning nothing.

    An empty or near-empty file list would make `test_no_live_module_references
    _detached_process` vacuously green -- the precondition-measures-itself trap.
    This asserts the sweep really reaches each declared tree.
    """
    modules = _live_modules()
    assert len(modules) > 200, f"sweep collected only {len(modules)} modules -- scan is broken"
    for tree in _SCANNED_TREES:
        if not (_REPO_ROOT / tree).is_dir():
            continue
        assert any(
            str(p).replace("\\", "/").find(f"/{tree}/") != -1 or p.is_relative_to(_REPO_ROOT / tree)
            for p in modules
        ), f"declared tree {tree!r} contributed no modules to the sweep"


def _code_references(path: Path) -> list[int]:
    """Return line numbers where `DETACHED_PROCESS` appears in CODE.

    Walks the AST rather than the text, so the name is only reported when it is
    an actual attribute access (`subprocess.DETACHED_PROCESS`), a bare/underscored
    identifier, or a string literal used as a `getattr` lookup key. Prose --
    docstrings and `#` comments -- never reaches the AST as any of those, so the
    negative-specs that explain this rule do not trip it.
    """
    try:
        text = path.read_text(encoding="utf-8")
        # Every hit spells `_FORBIDDEN` in the source (attribute, identifier,
        # or getattr key).
        if _FORBIDDEN not in text:
            return []
        tree = ast.parse(text, filename=str(path))
    except (OSError, SyntaxError):
        return []

    hits: list[int] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == _FORBIDDEN:
            hits.append(node.lineno)
        elif isinstance(node, ast.Name) and node.id.lstrip("_") == _FORBIDDEN:
            hits.append(node.lineno)
        elif isinstance(node, ast.Call) and getattr(node.func, "id", None) == "getattr":
            for arg in node.args[1:2]:
                if isinstance(arg, ast.Constant) and arg.value == _FORBIDDEN:
                    hits.append(node.lineno)
    return sorted(set(hits))


#: The only functions in the repo allowed to name `DETACHED_PROCESS`, keyed by
#: repo-relative module path -> enclosing function name. Scoped to the function
#: rather than the file so a second, unreviewed reference elsewhere in
#: `win_portability.py` still reds.
#:
#: 2026-09-06 -- `win_portability.py :: leaf_spawn_creationflags` is the shared
#: PRIMITIVE this rule is expressed through, not an instance of the defect it
#: forbids. It landed as C3 of
#: `archive/specs/2026-08/2026-08-25-leaf-spawns-stop-paying-for-a-console.md`
#: (AC-5) and is now the single place the flag is spelled: 33 leaf spawns moved
#: onto it, and every one of them is a spawn with no console-subsystem
#: descendant of its own, which is exactly the case where the subtree-console
#: storm this guard exists to prevent cannot arise. The primitive's own
#: docstring carries that hazard and names `spawn-hidden.py :: _NO_WINDOW` and
#: `auto_push.py :: _windows_detached_flags` as sites that must never migrate
#: onto it. Behaviour is pinned separately by
#: `coordinator_core/tests/test_leaf_spawn_creationflags.py`.
#:
#: negative-spec -- this is a NAMED-SITE carve-out, never a flag-combination
#: one. Do not widen an entry to a whole file, and do not add an entry for a
#: caller: a caller splats `leaf_spawn_creationflags()`, so it never spells the
#: name and never needs to be here. An entry that stops matching must be
#: deleted -- `test_allowlist_has_no_stale_entry` enforces that.
_ALLOWED_SITES: dict[str, frozenset[str]] = {
    # `init` adds the flag only for `_is_leaf_git_spawn` (closed verb list, output captured);
    # pinned by `coordinator_core/tests/test_hide_child_consoles.py`.
    "coordinator_core/__init__.py": frozenset({"_hide_child_consoles", "init"}),
    # The last two only test whether a caller chose the flag; neither sets it.
    "coordinator_core/win_portability.py": frozenset(
        {"leaf_spawn_creationflags", "install_console_less_spawn_default", "CreateProcess"}
    ),
}


def _enclosing_functions(path: Path) -> dict[int, str]:
    """Map every line inside a function body to that function's name."""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except (OSError, SyntaxError):
        return {}
    owner: dict[int, str] = {}
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for line in range(node.lineno, (node.end_lineno or node.lineno) + 1):
            owner[line] = node.name
    return owner


def _allowlisted_hits(path: Path) -> list[int]:
    """Line numbers in `path` that an `_ALLOWED_SITES` entry covers."""
    rel = path.relative_to(_REPO_ROOT).as_posix()
    allowed = _ALLOWED_SITES.get(rel)
    if not allowed:
        return []
    owner = _enclosing_functions(path)
    return [ln for ln in _code_references(path) if owner.get(ln) in allowed]


def test_allowlist_has_no_stale_entry() -> None:
    """A carve-out that no longer covers anything must be deleted.

    Ratchets only shrink. An entry left behind after its site moved or was
    migrated silently re-opens the hole for whatever lands at that name next.
    """
    for rel, functions in _ALLOWED_SITES.items():
        path = _REPO_ROOT / rel
        assert path.is_file(), f"_ALLOWED_SITES names {rel}, which does not exist -- delete the entry"
        owner = _enclosing_functions(path)
        live = {owner.get(ln) for ln in _code_references(path)}
        for function in sorted(functions):
            assert function in live, (
                f"_ALLOWED_SITES[{rel!r}] still carves out {function!r}, but that "
                "function no longer references DETACHED_PROCESS. Delete the entry."
            )


def test_no_live_module_references_detached_process() -> None:
    offenders: list[str] = []
    for path in _live_modules():
        allowed = set(_allowlisted_hits(path))
        for lineno in _code_references(path):
            if lineno in allowed:
                continue
            offenders.append(f"{path.relative_to(_REPO_ROOT).as_posix()}:{lineno}")

    assert not offenders, (
        "DETACHED_PROCESS is forbidden in live engine code -- it leaves the child "
        "console-less, so every descendant allocates its own WINDOWED console.\n"
        "Use CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP instead. ORing "
        "DETACHED_PROCESS with CREATE_NO_WINDOW is NOT a fix: Win32 ignores "
        "CREATE_NO_WINDOW whenever DETACHED_PROCESS is set.\n"
        "Sites:\n  " + "\n  ".join(offenders)
    )


@pytest.mark.parametrize(
    "module_relpath",
    [
        "ops/workflow_fire/fire.py",
        "hooks/auto_push.py",
        "ops/ceremony/detached_spawn.py",
    ],
)
def test_known_detached_spawn_sites_stay_windowless(module_relpath: str) -> None:
    """The three sites that carried the defect are pinned by name.

    The sweep above would catch a regression here too, but naming them keeps the
    failure legible: these are the spawn paths whose SUBTREES flash, and a
    reviewer seeing this test fail should know the operator-visible symptom
    rather than only that a lint rule tripped.
    """
    path = _ENGINE_ROOT / module_relpath
    assert path.is_file(), f"{module_relpath} moved; re-point this guard, do not delete it"
    assert not _code_references(path), (
        f"coordinator_core/{module_relpath} references DETACHED_PROCESS again -- "
        "this is the console-window storm regressing."
    )


def test_run_git_reaches_the_leaf_route_only_behind_the_classifier() -> None:
    """`leaf_spawn_creationflags` appears in run.py's code only inside `_console_flags`,
    which must branch on `_is_leaf_argv`, itself keyed on the closed leaf list.

    A second use of the primitive in run.py, or a classifier that stops reading the list, is
    the unconditional switch the 2026-08-21 audit measured as a window storm.
    """
    path = _ENGINE_ROOT / "git" / "run.py"
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    funcs = {n.name: n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}

    def names_in(node: ast.AST) -> set[str]:
        return {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}

    users = {
        name
        for name, fn in funcs.items()
        if "leaf_spawn_creationflags" in names_in(fn)
    }
    assert users == {"_console_flags"}, f"run.py uses the leaf primitive in {sorted(users)}"
    assert "_is_leaf_argv" in names_in(funcs["_console_flags"])
    assert "_LEAF_CONSOLE_SUBCOMMANDS" in names_in(funcs["_is_leaf_argv"])
    assert not _code_references(path)
