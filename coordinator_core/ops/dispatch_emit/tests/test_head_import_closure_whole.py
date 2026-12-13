"""The candidate tree's import closure over the deferred-emit and requirements-ledger modules is whole.

Reads the working tree being landed (the files a landing would commit), never `git archive HEAD`: a HEAD read can
pass only after the commit review blocks on. The clean-HEAD-export import is a post-land EM step.
"""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.ops.ceremony.commit_gates import _module_bindings
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

REPO = Path(__file__).resolve().parents[4]
WATCHED = ("deferred_emit_script", "requirements_ledger")
ENTRY_MODULES = (
    "coordinator_core.ops.dispatch_emit.op",
    "coordinator_core.ops.dispatch_emit.deferred_emit_script",
    "coordinator_core.ops.dispatch_emit.reemit",
    "coordinator_core.ops.dispatch_emit.fan_launcher",
    "coordinator_core.hooks.submit_engine_ask",
)


def _bindings(tree: ast.Module) -> set:
    """Names bound at module level only (a name bound inside a function does not count)."""
    return set(_module_bindings(tree)[0])


def _absolute_module(path: Path, node: ast.ImportFrom):
    """Dotted module a `from` import names, resolving a relative import against `path`'s package; None when it escapes."""
    if not node.level:
        return node.module
    pkg = list(path.relative_to(REPO).with_suffix("").parts[:-1])
    keep = len(pkg) - (node.level - 1)
    if keep < 0:
        return None
    return ".".join(pkg[:keep] + (node.module.split(".") if node.module else []))


def _non_test_sources(pkg: Path):
    for path in sorted(pkg.rglob("*.py")):
        if "tests" in path.relative_to(pkg).parts:
            continue
        yield path


def test_every_name_imported_from_the_watched_modules_is_defined_in_the_candidate_tree():
    pkg = REPO / "coordinator_core"
    defined = {}
    for stem in WATCHED:
        path = pkg / "ops" / "dispatch_emit" / f"{stem}.py"
        defined[stem] = _bindings(ast.parse(path.read_bytes()))
    dangling = []
    for path in _non_test_sources(pkg):
        try:
            tree = ast.parse(path.read_bytes())
        except (SyntaxError, ValueError):
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom):
                continue
            module = _absolute_module(path, node)
            if module is None:
                continue
            stem = module.rpartition(".")[2]
            if stem not in WATCHED or not module.startswith("coordinator_core.ops.dispatch_emit"):
                continue
            for alias in node.names:
                if alias.name != "*" and alias.name not in defined[stem]:
                    dangling.append(f"{path.relative_to(REPO).as_posix()}:{node.lineno} {stem}.{alias.name}")
    assert not dangling, dangling


def test_fold_retractions_is_defined_in_the_candidate_requirements_ledger():
    path = REPO / "coordinator_core" / "ops" / "dispatch_emit" / "requirements_ledger.py"
    assert "fold_retractions" in _bindings(ast.parse(path.read_bytes()))


def test_the_entry_modules_import_from_the_candidate_tree():
    code = (
        "import sys; sys.path.insert(0, sys.argv[1])\n"
        + "".join(f"import {m}\n" for m in ENTRY_MODULES)
        + "from coordinator_core.ops.dispatch_emit.requirements_ledger import fold_retractions\n"
        + "print('closure-ok')\n"
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-c", code, str(REPO)], cwd=str(REPO), capture_output=True,
        text=True, timeout=300, **no_console_creationflags(),
    )
    assert "closure-ok" in proc.stdout, proc.stderr[-2000:]
