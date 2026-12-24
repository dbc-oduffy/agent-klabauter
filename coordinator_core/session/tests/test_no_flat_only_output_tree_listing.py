"""Ratchet: a flat-only lister of an output-tree may not grow.

The month-sharded record trees (`output_tree_layout.trees()`) hold `<tree>/<YYYY-MM>/<file>` entries
beside flat legacy ones, so a listing of the tree's own level misses them. Two scans:

- literals: a string ending `<tree>/*.<ext>`. `_FLAT_ONLY_SITES` pins each file's exact count.
- per function: a month tree's home built and listed (non-recursive glob, iterdir, scandir, listdir)
  with no month handling in that function. `_LISTER_SITES` pins `file::function`.

Pins only shrink: a new site, or a count above the pin, fails; so does a count below it.

Not counted: test scaffolding (`assemble._is_test_scaffolding`); for the literal scan only,
docstrings, a column-0 op declaration (`MUTATES = ["docs/plans/*.md"]` is a declaration, not a
reader) and a file that imports `output_tree_layout`. The per-function scan cannot see a listing made
through a helper, such as `list_md(plans_dir)`, or of a home passed in as a parameter.

Negative-spec: static scan only (stdlib `ast`, no import of scanned modules, no git spawn).
"""

from __future__ import annotations

import ast
import os
import re
from collections import Counter
from functools import lru_cache

from coordinator_core.ops.generator_census.assemble import _is_test_scaffolding
from coordinator_core.ops.generator_census.declarations import DECLARATION_NAMES
from coordinator_core.session import output_tree_layout

import pytest
from pathlib import Path

pytestmark = pytest.mark.complete

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
_SCAN_TOPS = ("coordinator_core", "coordinator/bin")

_FLAT_GLOB = re.compile(
    r"(?:^|/)(?:" + "|".join(re.escape(t) for t in output_tree_layout.trees()) + r")/\*\.\w+$"
)

_FLAT_ONLY_SITES = {
    # type-registry entries (a month alias sits beside one); neither lists a folder
    "coordinator_core/frontmatter/schema_validate.py": 2,
    # the last two are fnmatch patterns: `*` crosses a folder
    "coordinator_core/workstream_complete/directives_memo_lifecycle.py": 1,
    "coordinator_core/write_guards/nudge_baton_body_bar.py": 1,
}


def _imports_output_tree_layout(tree: ast.AST) -> bool:
    """True when the module imports `output_tree_layout`; a comment or string naming it does not count."""
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (
            (node.module or "").endswith("output_tree_layout")
            or any(a.name == "output_tree_layout" for a in node.names)
        ):
            return True
        if isinstance(node, ast.Import) and any(a.name.endswith("output_tree_layout") for a in node.names):
            return True
    return False


def _flat_literal_count(text: str) -> int:
    """Count flat tree-glob string literals outside docstrings and column-0 op declarations."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return 0
    if _imports_output_tree_layout(tree):
        return 0
    skip: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            first = node.body[0] if node.body else None
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                skip.add(id(first.value))
    for node in tree.body:
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, ast.AnnAssign):
            targets = [node.target]
        else:
            continue
        if any(isinstance(t, ast.Name) and t.id in DECLARATION_NAMES for t in targets):
            skip.update(id(n) for n in ast.walk(node))
    return sum(
        1
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and id(node) not in skip
        and _FLAT_GLOB.search(node.value)
    )


@lru_cache(maxsize=1)
def _sites() -> dict[str, int]:
    found: Counter[str] = Counter()
    for top in _SCAN_TOPS:
        for dirpath, _dirs, files in os.walk(os.path.join(_REPO_ROOT, top)):
            for fn in files:
                if not fn.endswith(".py"):
                    continue
                path = os.path.join(dirpath, fn)
                rel = os.path.relpath(path, _REPO_ROOT).replace(os.sep, "/")
                if _is_test_scaffolding(rel):
                    continue
                try:
                    with open(path, "r", encoding="utf-8") as fh:
                        text = fh.read()
                except OSError:
                    continue
                n = _flat_literal_count(text)
                if n:
                    found[rel] = n
    return dict(found)


def test_no_new_flat_only_output_tree_listers() -> None:
    grown = {p: n for p, n in _sites().items() if n > _FLAT_ONLY_SITES.get(p, 0)}
    assert not grown, (
        "flat-only output-tree glob literal(s) above the pinned count (list via "
        f"output_tree_layout.iter_entries instead): {grown}"
    )


def test_pinned_sites_still_carry_their_literals() -> None:
    found = _sites()
    stale = {p: n for p, n in _FLAT_ONLY_SITES.items() if found.get(p, 0) < n}
    assert not stale, f"pinned site(s) shrank or vanished -- lower or remove the pin: {stale}"


def test_detector_counts_listers_and_exempts_declarations_docstrings_and_shard_aware_files() -> None:
    assert _flat_literal_count('x = root.glob("docs/plans/*.md")\n') == 1
    assert _flat_literal_count('y = f"{r}/state/sizings/*.yaml"\n') == 1
    assert _flat_literal_count('z = ("state/handoffs/*.md", "docs/delivery/*.md")\n') == 2
    assert _flat_literal_count('MUTATES = ["docs/plans/*.md"]\n') == 0
    assert _flat_literal_count('"""docs/plans/*.md"""\nx = 1\n') == 0
    assert _flat_literal_count('def f():\n    """state/handoffs/*.md"""\n') == 0
    assert _flat_literal_count('x = "docs/plans/*/*.md"\n') == 0
    assert _flat_literal_count('x = "docs/decisions/*.md"\n') == 0
    shard_aware = "from coordinator_core.session import output_tree_layout\nx = 'docs/plans/*.md'\n"
    assert _flat_literal_count(shard_aware) == 0
    assert _flat_literal_count('def f():\n    MUTATES = ["docs/plans/*.md"]\n') == 1


_FUNCTION_SCAN_TOPS = (*_SCAN_TOPS, "scripts")
_TREE_PARTS = tuple(t.split("/") for t in output_tree_layout.trees())
_LIST_METHODS = ("glob", "iterdir", "listdir", "scandir")
_MONTH_NAME = re.compile(r"iter_tree_entries|iter_entries|iter_dir_entries|is_month_dir|month|shard", re.I)
_MONTH_TEXT = re.compile(r"\\d\{4\}-\\d\{2\}|\[0-9\]\[0-9\]|\[0-9\]\{4\}|\*\*|^\*/|\?\?\?\?-\?\?")

_LISTER_SITES = {
    "coordinator_core/roadmap/plan_gate.py::_live_handoff_paths": (1, "lists the month folders itself"),
    "coordinator_core/ops/plan_seam_check.py::_open_outside_plans": (1, "lists the month folders itself"),
    "coordinator_core/ops/fleet/prune_emitted.py::prune_emitted_output": (1, "lists generated scripts, not records"),
}


def _split(value: str) -> list[str]:
    return [p for p in re.split(r"[\\/]+", value) if p and p != "."]


def _parts(node, bound: dict) -> list[str]:
    """Path components an expression builds, as far as they are readable; `?` for an unknown one."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return _split(node.value)
    if isinstance(node, ast.Name):
        return list(bound.get(node.id, []))
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        return _parts(node.left, bound) + (_parts(node.right, bound) or ["?"])
    if not isinstance(node, ast.Call):
        return []
    name = getattr(node.func, "attr", getattr(node.func, "id", ""))
    if name in ("home_dir", "home_rel") and node.args:
        kind = node.args[-1]
        return ["state", kind.value] if isinstance(kind, ast.Constant) else []
    if name in ("join", "joinpath"):
        out = _parts(node.func.value, bound) if name == "joinpath" else []
        for i, arg in enumerate(node.args):
            out += _parts(arg, bound) or (["?"] if i else [])
        return out
    if name in ("Path", "PurePosixPath", "str", "fspath"):
        return [p for arg in node.args for p in _parts(arg, bound)]
    return []


def _ends_at_tree(parts: list[str]) -> bool:
    return any(parts[-len(t):] == t for t in _TREE_PARTS if len(parts) >= len(t))


def _own_nodes(scope):
    """Nodes of one module or function, nested functions left to their own pass."""
    stack = list(ast.iter_child_nodes(scope))
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        yield node
        stack.extend(ast.iter_child_nodes(node))


def _tree_bindings(nodes, base: dict) -> dict:
    """Names bound to a month tree's home."""
    bound = dict(base)
    assigns = (n for n in nodes if isinstance(n, (ast.Assign, ast.AnnAssign)))
    for node in sorted(assigns, key=lambda n: n.lineno):
        if node.value is None:
            continue
        parts = _parts(node.value, bound)
        for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
            if isinstance(target, ast.Name):
                if _ends_at_tree(parts):
                    bound[target.id] = parts
                else:
                    bound.pop(target.id, None)
    return bound


def _scopes(source: str):
    """`(function name or "<module>", function node, its own nodes, tree bindings)` per scope."""
    tree = ast.parse(source)
    module = _tree_bindings(_own_nodes(tree), {})
    for scope in ast.walk(tree):
        if isinstance(scope, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef)):
            nodes = list(_own_nodes(scope))
            bound = module if scope is tree else _tree_bindings(nodes, module)
            yield getattr(scope, "name", "<module>"), scope, nodes, bound


def _handles_month(nodes) -> bool:
    for node in nodes:
        if isinstance(node, ast.Name) and _MONTH_NAME.search(node.id):
            return True
        if isinstance(node, ast.Attribute) and (_MONTH_NAME.search(node.attr) or node.attr == "rglob"):
            return True
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and _MONTH_TEXT.search(node.value):
            return True
    return False


def _listed_path(call: ast.Call):
    func = call.func
    if not isinstance(func, ast.Attribute) or func.attr not in _LIST_METHODS:
        return None
    if isinstance(func.value, ast.Name) and func.value.id in ("os", "glob"):
        return call.args[0] if call.args else None
    return func.value


def _flat_listings(source: str) -> list[tuple[str, int]]:
    """`(function, line)` of each listing of a month tree's own level with no month handling."""
    out = []
    for name, _scope, nodes, bound in _scopes(source):
        for node in nodes:
            target = _listed_path(node) if isinstance(node, ast.Call) else None
            if target is None:
                continue
            parts = _parts(target, bound)
            while parts and re.search(r"[*?\[]", parts[-1]):
                parts.pop()
            if _ends_at_tree(parts) and not _handles_month(nodes):
                out.append((name, node.lineno))
    return out


def _production_sources(tops=_FUNCTION_SCAN_TOPS):
    for top in tops:
        for dirpath, _dirs, files in os.walk(os.path.join(_REPO_ROOT, top)):
            for fn in files:
                path = os.path.join(dirpath, fn)
                rel = os.path.relpath(path, _REPO_ROOT).replace(os.sep, "/")
                if fn.endswith(".py") and not fn.startswith("test_") and not _is_test_scaffolding(rel):
                    with open(path, "r", encoding="utf-8") as fh:
                        yield rel, fh.read()


@lru_cache(maxsize=1)
def _lister_sites() -> dict[str, int]:
    return dict(Counter(f"{rel}::{name}" for rel, text in _production_sources() for name, _ in _flat_listings(text)))


def test_no_new_flat_only_listing_functions() -> None:
    grown = {k: n for k, n in _lister_sites().items() if n > _LISTER_SITES.get(k, (0, ""))[0]}
    assert not grown, f"lists only the flat level of a month tree (use iter_dir_entries or iter_entries): {grown}"


def test_pinned_listing_functions_still_list() -> None:
    found = _lister_sites()
    stale = {k: n for k, (n, _why) in _LISTER_SITES.items() if found.get(k, 0) < n}
    assert not stale, f"pinned lister(s) shrank or vanished -- lower or remove the pin: {stale}"


def test_function_scan_catches_a_listed_home_and_passes_the_month_aware_form() -> None:
    flat = (
        "def f(root):\n"
        "    handoffs_dir = root / 'state' / 'handoffs'\n"
        "    return handoffs_dir.glob('*.md')\n"
    )
    assert _flat_listings(flat) == [("f", 3)]
    assert _flat_listings("def f(r):\n    return os.listdir(os.path.join(r, 'docs', 'plans'))\n") == [("f", 2)]
    aware = (
        "def f(root):\n"
        "    handoffs_dir = root / 'state' / 'handoffs'\n"
        "    return iter_dir_entries(handoffs_dir, '.md')\n"
    )
    assert _flat_listings(aware) == []


def _write(root, rel, text: str = "---\ntitle: t\n---\nbody\n"):
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


def test_backfill_enumerate_corpus_lists_flat_and_sharded_entries(tmp_path: Path) -> None:
    from coordinator_core.ops import backfill_deliverable_spine as mod

    _write(tmp_path, "docs/plans/2026-01-01-flat.md")
    _write(tmp_path, "docs/plans/2026-11/2026-11-03-sharded.md")
    _write(tmp_path, "state/handoffs/2026-01-01-flat.md")
    _write(tmp_path, "state/handoffs/2026-11/2026-11-03-sharded.md")
    _write(tmp_path, "state/sizings/2026-01-01-flat.yaml")
    _write(tmp_path, "state/sizings/2026-11/2026-11-03-sharded.yaml")
    names = {
        os.path.relpath(p, tmp_path).replace(os.sep, "/") for p in mod.enumerate_corpus(str(tmp_path))
    }
    for rel in (
        "docs/plans/2026-01-01-flat.md",
        "docs/plans/2026-11/2026-11-03-sharded.md",
        "state/handoffs/2026-01-01-flat.md",
        "state/handoffs/2026-11/2026-11-03-sharded.md",
        "state/sizings/2026-01-01-flat.yaml",
        "state/sizings/2026-11/2026-11-03-sharded.yaml",
    ):
        assert rel in names, (rel, sorted(names))


def test_backfill_non_month_subdir_is_not_descended(tmp_path: Path) -> None:
    from coordinator_core.ops import backfill_deliverable_spine as mod

    _write(tmp_path, "docs/plans/notes/2026-11-03-x.md")
    assert mod._list_md_files(str(tmp_path / "docs" / "plans"), recursive=False) == []


def test_normalize_walk_dir_lists_flat_and_sharded_handoffs(tmp_path: Path) -> None:
    from coordinator_core.ops import normalize_claimed_frontmatter as mod

    flat = _write(tmp_path, "state/handoffs/2026-01-01-flat.md")
    sharded = _write(tmp_path, "state/handoffs/2026-11/2026-11-03-sharded.md")
    got = {os.path.normpath(p) for p in mod.walk_dir(str(tmp_path / "state" / "handoffs"))}
    assert got == {os.path.normpath(str(flat)), os.path.normpath(str(sharded))}


def test_orphan_memo_owning_text_reads_flat_and_sharded_artifacts(tmp_path: Path) -> None:
    from coordinator_core.ops import deferral_detect_orphan_memo as mod

    _write(tmp_path, "docs/plans/2026-01-01-a.md", "FLATPLAN\n")
    _write(tmp_path, "docs/plans/2026-11/2026-11-03-b.md", "SHARDEDPLAN\n")
    _write(tmp_path, "state/handoffs/2026-11/2026-11-03-c.md", "SHARDEDBATON\n")
    blob, errs = mod._read_owning_text(tmp_path)
    assert not errs
    assert "FLATPLAN" in blob and "SHARDEDPLAN" in blob and "SHARDEDBATON" in blob
    slug_blob, _ = mod._read_owning_text(tmp_path, mod._SLUG_OWNING_GLOBS)
    assert "SHARDEDPLAN" in slug_blob and "SHARDEDBATON" not in slug_blob
