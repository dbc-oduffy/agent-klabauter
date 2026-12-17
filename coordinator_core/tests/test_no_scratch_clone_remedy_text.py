"""Guard: no engine halt/remedy/next_action string recommends a scratch clone.

Scans the string literals (docstrings excluded) of non-test engine source under
coordinator_core/ and coordinator/bin/ for scratch-clone guidance. The allowlist names
the only permitted mentions: publish/percolate's live-mirror clone and the
cruft-sweep deletion of leftover clones, plus two denial texts that refuse a clone.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SCAN_ROOTS = ("coordinator_core", "coordinator/bin")
SKIP_PARTS = {"tests", "benchmarks", "__pycache__"}

_CLONE_GUIDANCE = re.compile(
    r"scratch[\s-]+clone|clone-merge|(?:throwaway|temporary)\s+clone",
    re.IGNORECASE,
)

# Whole files whose scratch-clone strings are the publish/percolate live-mirror clone
# or cruft-sweep's deletion of leftover clones.
ALLOWED_FILES = frozenset(
    {
        "coordinator/bin/publish.py",
        "coordinator/bin/percolate-round.py",
        "coordinator/bin/klabauter-promote.py",
        "coordinator/bin/klabauter-reconcile.py",
        "coordinator/bin/cruft-sweep.py",
        "coordinator_core/ops/cruft_sweep.py",
        "coordinator_core/percolate/engine.py",
    }
)

# (file, literal substring): denial texts that refuse a clone rather than recommend one.
ALLOWED_STRINGS = (
    (
        "coordinator_core/bash_guards/block_subagent_destructive_action.py",
        "a subagent may not clone a local repository",
    ),
    (
        "coordinator_core/bash_guards/_dc_rm.py",
        "Scratch clone holds work that exists only here",
    ),
)


def _docstring_nodes(tree: ast.AST) -> set[int]:
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = node.body
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                ids.add(id(body[0].value))
    return ids


def find_violations(rel: str, source: str) -> list[tuple[str, int, str]]:
    """Return `(rel, lineno, text)` for each non-docstring literal recommending a scratch clone."""
    if rel in ALLOWED_FILES:
        return []
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    skip = _docstring_nodes(tree)
    found: list[tuple[str, int, str]] = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Constant) and isinstance(node.value, str)):
            continue
        if id(node) in skip or not _CLONE_GUIDANCE.search(node.value):
            continue
        if any(rel == f and sub in node.value for f, sub in ALLOWED_STRINGS):
            continue
        found.append((rel, node.lineno, node.value.strip()[:120]))
    return found


def _engine_sources():
    for root in SCAN_ROOTS:
        for path in sorted((REPO_ROOT / root).rglob("*.py")):
            rel_parts = path.relative_to(REPO_ROOT).parts
            if SKIP_PARTS.intersection(rel_parts) or path.name.startswith("test_"):
                continue
            yield path.relative_to(REPO_ROOT).as_posix(), path


def test_no_engine_remedy_text_recommends_a_scratch_clone():
    violations: list[tuple[str, int, str]] = []
    for rel, path in _engine_sources():
        violations.extend(find_violations(rel, path.read_text(encoding="utf-8", errors="replace")))
    assert not violations, "scratch-clone guidance in engine text:\n" + "\n".join(
        f"  {r}:{n}: {t}" for r, n, t in violations
    )


def test_planted_next_action_recommending_a_scratch_clone_is_caught():
    planted = 'next_action = "merge it in a scratch clone, then copy back"\n'
    assert find_violations("coordinator_core/ops/example.py", planted)
    assert find_violations("coordinator/bin/example.py", 'x = "run clone-merge"\n')


def test_docstring_and_allowlisted_mentions_are_not_flagged():
    doc = '"""Module note: a scratch clone differs."""\nx = 1\n'
    assert not find_violations("coordinator_core/ops/example.py", doc)
    assert not find_violations("coordinator/bin/publish.py", 'y = "scratch clone of the mirror"\n')
    deny = 'm = "BLOCKED: a subagent may not clone a local repository (a scratch clone)."\n'
    assert not find_violations(
        "coordinator_core/bash_guards/block_subagent_destructive_action.py", deny
    )
    assert find_violations("coordinator_core/ops/example.py", deny)
