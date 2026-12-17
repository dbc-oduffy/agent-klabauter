"""Enumeration test: every non-test module that writes the plan-tasks fence reaches it through `spine_dump`.

A new fence writer that dumps rows or splices a `locate_fenced_block` span without the
`spine_dump` gate fails here, so the next bypass is caught at test time.
"""

from __future__ import annotations

import ast
from functools import lru_cache
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
CORE = REPO_ROOT / "coordinator_core"
SPINE_DUMP_MODULE = "coordinator_core.ops.spine_dump"

# Named writers that import spine_dump themselves.
DIRECT_WRITERS = {
    "ops/plan_tasks_mutate.py",
    "ops/dispatch_emit/inventory_mint.py",
    "ops/plan_apply_mechanical_repairs.py",
    "ops/plan_capture_persist.py",
    "execute_plan_assemble/row_spans.py",
    "ops/dispatch_emit/plan_row_coding.py",
}
# Named writers that reach the dumper through plan_tasks_mutate / inventory_mint helpers.
DELEGATE_WRITERS = {
    "ops/dispatch_emit/sizing_m_mint.py",
    "ops/dispatch_emit/sizing_xs_mint.py",
    "ops/dispatch_emit/stranded_part_rebuild.py",
    "ops/gate_liveness/reconcile.py",
    "ops/dispatch_emit/ask_gate.py",
    "ops/plan_seam_fix.py",
    "ops/plan_signoff.py",
    "execute_plan_assemble/close_out_and_stamp.py",
}
# Modules that read the fence span for analysis and never write it back.
SPAN_READ_ONLY = {
    "ops/plan_merge.py",
    "ops/plan_reapprove_mechanical_tags.py",
    "ops/dispatch_emit/plan_delta.py",
    "frontmatter/primitives.py",
}
FENCE_READ_ONLY_ASSERTED = {"ops/plan_merge.py", "ops/dispatch_emit/requirements_ledger.py"}

DELEGATE_SYMBOLS = {"_dump_rows", "_splice_body"}
DELEGATE_SOURCES = ("plan_tasks_mutate", "inventory_mint")
WRITER_SYMBOLS = {
    "_dump_rows",
    "dump_spine_rows",
    "splice_spine",
    "_splice_body",
    "_patch_body",
    "_patch_row_chunk",
}
GATE_SYMBOLS = {"splice_spine", "assert_spine_parses", "_splice_body", "_gate_body"}


def _rel(path: Path) -> str:
    return path.relative_to(CORE).as_posix()


def _non_test_modules() -> list[Path]:
    out = []
    for path in sorted(CORE.rglob("*.py")):
        parts = path.relative_to(CORE).parts
        if "tests" in parts or "__pycache__" in parts:
            continue
        if path.name.startswith("test_") or path.name.endswith("_test.py"):
            continue
        out.append(path)
    return out


@lru_cache(maxsize=None)
def _tree(rel: str) -> ast.Module:
    return ast.parse((CORE / rel).read_text(encoding="utf-8"))


def _call_names(node: ast.AST) -> set[str]:
    names = set()
    for n in ast.walk(node):
        if isinstance(n, ast.Call):
            f = n.func
            if isinstance(f, ast.Name):
                names.add(f.id)
            elif isinstance(f, ast.Attribute):
                names.add(f.attr)
    return names


def _referenced_names(tree: ast.AST) -> set[str]:
    names = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Name):
            names.add(n.id)
        elif isinstance(n, ast.Attribute):
            names.add(n.attr)
        elif isinstance(n, ast.ImportFrom):
            names.update(a.name for a in n.names)
    return names


def _imported_modules(tree: ast.AST) -> set[str]:
    mods = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.ImportFrom) and n.module:
            mods.add(n.module)
            mods.update(f"{n.module}.{a.name}" for a in n.names)
        elif isinstance(n, ast.Import):
            mods.update(a.name for a in n.names)
    return mods


def _imports_spine_dump(tree: ast.AST) -> bool:
    return any(m == SPINE_DUMP_MODULE for m in _imported_modules(tree))


def _locates_fence(tree: ast.AST) -> bool:
    return "locate_fenced_block" in _call_names(tree)


def _reads_span_attr(node: ast.AST) -> bool:
    return any(isinstance(n, ast.Attribute) and n.attr == "span" for n in ast.walk(node))


def _has_slice_concat(node: ast.AST) -> bool:
    for n in ast.walk(node):
        if isinstance(n, ast.BinOp) and isinstance(n.op, ast.Add):
            for side in (n.left, n.right):
                if isinstance(side, ast.Subscript) and isinstance(side.slice, ast.Slice):
                    return True
    return False


def _functions(tree: ast.AST) -> list[ast.AST]:
    return [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]


@lru_cache(maxsize=None)
def _span_readers() -> frozenset[str]:
    """Non-test modules that locate the fence and read its `.span` attribute."""
    out = set()
    for path in _non_test_modules():
        rel = _rel(path)
        tree = _tree(rel)
        if _locates_fence(tree) and _reads_span_attr(tree):
            out.add(rel)
    return frozenset(out)


def test_named_writer_files_exist() -> None:
    for rel in DIRECT_WRITERS | DELEGATE_WRITERS | SPAN_READ_ONLY | FENCE_READ_ONLY_ASSERTED:
        assert (CORE / rel).is_file(), rel


@pytest.mark.parametrize("rel", sorted(DIRECT_WRITERS))
def test_direct_writer_imports_spine_dump(rel: str) -> None:
    assert _imports_spine_dump(_tree(rel)), f"{rel} writes the spine fence but does not import {SPINE_DUMP_MODULE}"


@pytest.mark.parametrize("rel", sorted(DELEGATE_WRITERS))
def test_delegate_writer_reaches_dumper_through_routed_helper(rel: str) -> None:
    tree = _tree(rel)
    assert _referenced_names(tree) & DELEGATE_SYMBOLS, f"{rel} uses no routed _dump_rows/_splice_body helper"
    sources = {m for m in _imported_modules(tree) if any(s in m for s in DELEGATE_SOURCES)}
    assert sources, f"{rel} imports no routed delegate module ({DELEGATE_SOURCES})"
    for src in DELEGATE_SOURCES:
        if any(src in m for m in sources):
            owner = next(r for r in DIRECT_WRITERS if r.endswith(f"{src}.py"))
            assert _imports_spine_dump(_tree(owner)), f"{owner} (delegate source of {rel}) is not routed"


def test_span_readers_are_exactly_the_named_writers_plus_read_only() -> None:
    """A module splicing a located fence span must be a named writer or a named read-only module."""
    known = DIRECT_WRITERS | DELEGATE_WRITERS | SPAN_READ_ONLY
    unknown = _span_readers() - known
    assert not unknown, f"unnamed module reads a plan-tasks fence span (new writer bypass?): {sorted(unknown)}"


def test_every_fence_splicer_gates_its_splice() -> None:
    """A function that reads a fence span and rebuilds text by slice-concatenation must call the gate."""
    offenders = []
    for rel in sorted(_span_readers() - SPAN_READ_ONLY):
        for fn in _functions(_tree(rel)):
            if _reads_span_attr(fn) and _has_slice_concat(fn) and not (_call_names(fn) & GATE_SYMBOLS):
                offenders.append(f"{rel}:{fn.name}")
    assert not offenders, f"fence splice without a spine_dump gate: {offenders}"


@pytest.mark.parametrize("rel", sorted(SPAN_READ_ONLY | FENCE_READ_ONLY_ASSERTED))
def test_read_only_modules_never_write_the_fence(rel: str) -> None:
    tree = _tree(rel)
    called = _call_names(tree)
    assert not (called & WRITER_SYMBOLS), f"{rel} is asserted fence-read-only but calls {sorted(called & WRITER_SYMBOLS)}"
    assert not _imports_spine_dump(tree), f"{rel} is asserted fence-read-only but imports spine_dump"
    if rel == "ops/dispatch_emit/requirements_ledger.py":
        assert not _reads_span_attr(tree), f"{rel} reads a fence span"


def test_plan_merge_never_dumps_yaml() -> None:
    called = _call_names(_tree("ops/plan_merge.py"))
    assert not ({"dump", "safe_dump"} & called)


def test_exactly_one_non_delegate_dumper() -> None:
    dumpers = []
    delegates = []
    safe_dumper_subclasses = []
    for path in _non_test_modules():
        rel = _rel(path)
        tree = _tree(rel)
        for n in ast.walk(tree):
            if isinstance(n, ast.ClassDef):
                for base in n.bases:
                    base_name = base.attr if isinstance(base, ast.Attribute) else getattr(base, "id", "")
                    if base_name == "SafeDumper" and (
                        rel in DIRECT_WRITERS | DELEGATE_WRITERS | {"ops/spine_dump.py"}
                    ):
                        safe_dumper_subclasses.append(f"{rel}:{n.name}")
            if isinstance(n, ast.FunctionDef) and n.name in {"dump_spine_rows", "_dump_rows"}:
                calls = _call_names(n)
                if "dump_spine_rows" in calls and n.name == "_dump_rows":
                    delegates.append(f"{rel}:{n.name}")
                else:
                    dumpers.append(f"{rel}:{n.name}")
    assert dumpers == ["ops/spine_dump.py:dump_spine_rows"], dumpers
    assert safe_dumper_subclasses == ["ops/spine_dump.py:SpineDumper"], safe_dumper_subclasses
    assert sorted(delegates) == [
        "ops/dispatch_emit/inventory_mint.py:_dump_rows",
        "ops/plan_tasks_mutate.py:_dump_rows",
    ], delegates


def test_row_dumps_in_named_writers_sit_behind_the_gate() -> None:
    """Any module that yaml-dumps inside a named writer must import the gate, so a raw dump cannot land unparsed."""
    for rel in sorted(DIRECT_WRITERS | DELEGATE_WRITERS):
        tree = _tree(rel)
        if {"dump", "safe_dump"} & _call_names(tree):
            routed = _imports_spine_dump(tree) or bool(_referenced_names(tree) & DELEGATE_SYMBOLS)
            assert routed, f"{rel} yaml-dumps without a routed splice"
