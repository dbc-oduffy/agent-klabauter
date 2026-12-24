"""Ratchet: a month tree's home may not be joined to a file name that carries no month.

A writer takes its path from `record_homes.record_path` or `output_tree_layout.write_rel`/
`shard_path`; a reader of one known name takes it from `locate`. A site is exempt by class when:

- the path only reaches a layout resolver (`_RESOLVERS`) in that function; or
- the path is only tested or read there, and the function also handles the month form.

What is left is pinned in `_PINS` by `file::function` with a count. Pins only shrink: a new site
fails, and so does a pin whose site is gone. The scan cannot see a join onto a home passed in as a
parameter or returned by a helper.

Negative-spec: static scan only (stdlib `ast`, no import of scanned modules, no git spawn).
"""

from __future__ import annotations

import ast
import re
from collections import Counter
from functools import lru_cache

import pytest

from coordinator_core.session.tests.test_no_flat_only_output_tree_listing import (
    _ends_at_tree,
    _handles_month,
    _parts,
    _production_sources,
    _scopes,
    _split,
)

pytestmark = pytest.mark.complete

_LAYOUT_MODULES = (
    "coordinator_core/session/output_tree_layout.py",
    "coordinator_core/session/record_homes.py",
)
_RESOLVERS = ("locate", "resolve", "layout_edge", "plan_sidecar_rel", "flat_rel", "resolve_artifact")
_MONTH_AWARE_CALLS = ("locate", "write_rel", "shard_path", "record_path")
_READ_METHODS = ("is_file", "exists", "is_dir", "read_text", "read_bytes", "stat")
_PATH_TESTS = ("isfile", "exists", "isdir", "getmtime", "getsize")
_WRAPPERS = ("str", "fspath", "Path", "as_posix")
_MONTH_EXPR = re.compile(r"month|shard|yyyy|\[:7\]|%Y-%m|\\d\{4\}|\[0-9\]", re.I)
_FIXED_NAMES = ("REDIRECTS.md", "INDEX.md", "README.md", ".gitkeep", ".archive", "archive")

_BOTH_FORMS = "tries the flat and the month form itself"
_LOCATED = "flat spelling handed to locate, kept when nothing is found"
_TEMPLATE = "claim path template; its users call locate"
_ORIGIN = "maps an archived record to its flat origin name"
_GENERATED = "generated plan scripts and their sidecars, not records"
_PROBE = "probe or one-shot script: builds a fixture or moves flat files"
_COMPARED = "flat spelling compared against flat_rel of a cite"
_LISTED = "name is a month-aware listing's path, month folder included"

_PINS: dict[str, tuple[int, str]] = {
    "coordinator_core/session/claims.py::<module>": (2, _TEMPLATE),
    "coordinator_core/session/claim_neighbours.py::<module>": (2, _TEMPLATE),
    "coordinator_core/session/claims.py::_resolve_plan_rel": (1, _BOTH_FORMS),
    "coordinator_core/session/claims.py::claim_plan": (2, "message and record text after _resolve_plan_rel"),
    "coordinator_core/session/claims.py::_evidence_still_holds": (1, _COMPARED),
    "coordinator_core/session/liveness.py::_derived_relinquishment_evidence": (1, _COMPARED),
    "coordinator_core/session/claimed_plan.py::_resolve_plan_slug_path": (1, _LOCATED),
    "coordinator_core/baton_assemble/__init__.py::_repo_rel_handoff_path": (1, _LOCATED),
    "coordinator_core/claude_md_budget.py::resolve_ledger_path": (1, _LOCATED),
    "coordinator_core/hooks/claude_md_ledger.py::resolve_ledger_path": (1, _LOCATED),
    "coordinator_core/commit_ledger/store.py::_legacy_resolve_predecessor_id": (1, "then searches recursively"),
    "coordinator_core/dag.py::_ref_candidates": (1, "literal cite candidates, shared with the git-history check"),
    "coordinator_core/distill/curation_status.py::compute_curation_status": (1, "name is a recursive scan's path"),
    "coordinator_core/rulings/store.py::state_signature": (1, "the joined name is a month folder"),
    "coordinator_core/housekeeping/handoff_layout.py::live_tree": (1, "the migration's flat source"),
    "coordinator_core/frontmatter/schema_validate.py::index_dir": (1, _ORIGIN),
    "coordinator_core/ops/deliverable_cascade.py::_plan_origin": (1, _ORIGIN),
    "coordinator_core/ops/plan_run_state.py::build_run_index": (1, "reads run folders, which lie flat"),
    "coordinator_core/ops/coordinator_complete_entry.py::_entry_scope_paths": (1, _BOTH_FORMS),
    "coordinator_core/ops/plan_seam_check.py::_open_outside_plans": (3, "lists the month folders itself"),
    "coordinator_core/ops/dispatch_emit/ask_gate.py::_baton_plan_paths": (1, _BOTH_FORMS),
    "coordinator_core/ops/dispatch_emit/requirements_ledger.py::_relocated_plan": (1, _BOTH_FORMS),
    "coordinator_core/ops/dispatch_emit/research_build_split.py::split_plan_rel": (2, "an undated stem has no month"),
    "coordinator_core/ops/fleet/prune_emitted.py::prune_emitted_output": (3, _GENERATED),
    "coordinator_core/ops/fleet/prune_emitted.py::_plan_path": (1, "looks in every month folder itself"),
    "coordinator_core/ops/fleet/prune_emitted.py::rel": (1, _GENERATED),
    "coordinator_core/workstream_complete/close_residue.py::baton_deployment_state": (1, _BOTH_FORMS),
    "coordinator_core/workstream_complete/directives_commit_tail.py::active_handoff_relpath": (1, _BOTH_FORMS),
    "coordinator_core/bash_guards/_alternative_liveness.py::_trigger_validate_frontmatter_schema_advisory": (1, _PROBE),
    "coordinator/bin/workday-start-inbox-blitz-assemble.py::taken": (1, _BOTH_FORMS),
    "scripts/measure_submit_path_cpu.py::put_sizing": (1, _PROBE),
    "scripts/migrate_root_sizings_to_shard.py::<module>": (1, "REDIRECTS.md path"),
    "scripts/migrate_root_sizings_to_shard.py::migrate": (1, _PROBE),
    "coordinator_core/dag.py::_successor_edge_reversal": (1, _BOTH_FORMS),
    "coordinator_core/updatedocs/plan_prune.py::compute_plan_prune_candidates": (1, _LISTED),
    "coordinator/bin/coordinator-subsession.py::_build_fidelity_report": (1, _LISTED),
    "coordinator/bin/coordinator-doc-new.py::_scaffold_sidecar": (1, _LOCATED),
}


def _fstring_text(node: ast.JoinedStr) -> str:
    return "".join(
        str(v.value) if isinstance(v, ast.Constant) else "{" + ast.unparse(v.value) + "}" for v in node.values
    )


def _joined(node, bound) -> tuple[list[str], ast.AST | None]:
    """`(home parts, name expression)` when `node` joins a name onto a path, else `([], None)`."""
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        return _parts(node.left, bound), node.right
    if isinstance(node, ast.Call) and getattr(node.func, "attr", "") in ("join", "joinpath") and len(node.args) > 1:
        base = _parts(node.func.value, bound) if node.func.attr == "joinpath" else []
        for i, arg in enumerate(node.args[:-1]):
            base += _parts(arg, bound) or (["?"] if i else [])
        return base, node.args[-1]
    if isinstance(node, ast.JoinedStr):
        values = node.values
        for i in range(1, len(values)):
            if not isinstance(values[i], ast.FormattedValue):
                continue
            prefix = "".join(str(x.value) if isinstance(x, ast.Constant) else "\0" for x in values[:i])
            if not prefix.endswith("/"):
                continue
            if "\0" not in prefix:
                base = _split(prefix)
            elif i == 2 and prefix == "\0/":
                base = _parts(values[0].value, bound)
            else:
                continue
            if _ends_at_tree(base):
                return base, values[i].value
    return [], None


def _is_flat_join(node, bound) -> bool:
    base, name = _joined(node, bound)
    if name is None or not base or not _ends_at_tree(base):
        return False
    text = _fstring_text(name) if isinstance(name, ast.JoinedStr) else ast.unparse(name)
    if _MONTH_EXPR.search(text):
        return False
    if isinstance(name, ast.Constant) and isinstance(name.value, str):
        return not (name.value in _FIXED_NAMES or any(c in name.value for c in "*?["))
    return True


def _call_name(call: ast.Call) -> str:
    return getattr(call.func, "attr", getattr(call.func, "id", ""))


def _reaches_resolver(node, parents) -> bool:
    child = node
    while child in parents:
        parent = parents[child]
        if isinstance(parent, ast.stmt):
            return False
        if isinstance(parent, ast.Call) and child is not parent.func and _call_name(parent).lstrip("_") in _RESOLVERS:
            return True
        child = parent
    return False


def _opens_for_reading(call: ast.Call, mode_index: int) -> bool:
    modes = [kw.value for kw in call.keywords if kw.arg == "mode"] + list(call.args[mode_index:mode_index + 1])
    return not modes or (isinstance(modes[0], ast.Constant) and modes[0].value in ("r", "rb"))


def _only_reads(node, parents) -> bool:
    child = node
    while child in parents:
        parent = parents[child]
        if isinstance(parent, ast.Attribute):
            if parent.attr in _READ_METHODS:
                return True
            if parent.attr == "open":
                call = parents.get(parent)
                return isinstance(call, ast.Call) and _opens_for_reading(call, 0)
            if parent.attr not in _WRAPPERS:
                return False
        elif isinstance(parent, ast.Call) and child is not parent.func:
            if _call_name(parent) in _PATH_TESTS:
                return True
            if _call_name(parent) == "open":
                return _opens_for_reading(parent, 1)
            if _call_name(parent) not in _WRAPPERS:
                return False
        elif isinstance(parent, ast.Return):
            return _returned_only_if_found(child, parents.get(parent), parents)
        elif not isinstance(parent, ast.Call):
            return False
        child = parent
    return False


def _returned_only_if_found(node, branch, parents) -> bool:
    """`if p.is_file(): return p`: the flat form wins only when it is there."""
    if not isinstance(node, ast.Name) or not isinstance(branch, ast.If):
        return False
    return any(
        isinstance(n, ast.Attribute) and n.attr in ("is_file", "exists") and getattr(n.value, "id", "") == node.id
        for n in ast.walk(branch.test)
    )


def _uses(node, scope, parents) -> list[ast.AST]:
    """The expression itself, or every load of the name(s) it is assigned to."""
    child = node
    while child in parents and not isinstance(parents[child], ast.stmt):
        parent = parents[child]
        if isinstance(parent, ast.Call) and _call_name(parent) not in _WRAPPERS:
            return [node]
        child = parent
    stmt = parents.get(child)
    if not isinstance(stmt, (ast.Assign, ast.AnnAssign)):
        return [node]
    targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
    names = {t.id for t in targets if isinstance(t, ast.Name)}
    loads = [
        n for n in ast.walk(scope) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load) and n.id in names
    ]
    return loads or [node]


def _flat_joins(source: str) -> list[tuple[str, int]]:
    """`(function, line)` of each month-less join that no exemption class covers."""
    out = []
    for name, scope, nodes, bound in _scopes(source):
        hits = [n for n in nodes if _is_flat_join(n, bound)]
        if not hits:
            continue
        parents = {c: p for p in ast.walk(scope) for c in ast.iter_child_nodes(p)}
        month_aware = _handles_month(nodes) or any(
            isinstance(n, ast.Call) and _call_name(n) in _MONTH_AWARE_CALLS for n in nodes
        )
        for hit in hits:
            uses = _uses(hit, scope, parents)
            if all(_reaches_resolver(u, parents) for u in uses):
                continue
            if month_aware and all(_reaches_resolver(u, parents) or _only_reads(u, parents) for u in uses):
                continue
            out.append((name, hit.lineno))
    return out


@lru_cache(maxsize=1)
def _sites() -> dict[str, list[int]]:
    found: dict[str, list[int]] = {}
    for rel, text in _production_sources():
        if rel in _LAYOUT_MODULES:
            continue
        for name, line in _flat_joins(text):
            found.setdefault(f"{rel}::{name}", []).append(line)
    return found


def test_no_new_flat_writers_of_month_trees() -> None:
    grown = {k: v for k, v in _sites().items() if len(v) > _PINS.get(k, (0, ""))[0]}
    assert not grown, (
        "month tree joined to a name with no month (write through record_homes.record_path or "
        f"output_tree_layout.write_rel; read through locate): {grown}"
    )


def test_pinned_writer_sites_still_exist() -> None:
    found = Counter({k: len(v) for k, v in _sites().items()})
    stale = {k: found[k] for k, (n, _why) in _PINS.items() if found[k] < n}
    assert not stale, f"pinned site(s) shrank or vanished -- lower or remove the pin: {stale}"


@pytest.mark.parametrize(
    "source",
    [
        "def f(root, name, t):\n    (root / 'state' / 'handoffs' / name).write_text(t)\n",
        "def f(root, name):\n    p = os.path.join(root, 'docs', 'plans', name)\n    open(p, 'w')\n",
        "def f(slug):\n    return f'docs/plans/{slug}.md'\n",
        "def f(root, name):\n    return (root / 'state' / 'sizings' / name).read_text()\n",
        "def f(root, name):\n    p = root / 'state' / 'handoffs' / name\n    write_rel('x', name)\n    return p\n",
        "def f(root, name):\n    p = root / 'state' / 'handoffs' / name\n    if p.exists():\n        return p\n",
        "def f(root, name):\n    p = root / 'state' / 'sizings' / name\n    locate(root, str(p))\n    p.unlink()\n",
    ],
)
def test_scan_catches_flat_writes_and_flat_only_reads(source: str) -> None:
    assert len(_flat_joins(source)) == 1


@pytest.mark.parametrize(
    "source",
    [
        "def f(root, name):\n    return write_rel('state/handoffs', name)\n",
        "def f(root, slug):\n    return locate(root, f'docs/plans/{slug}.md')\n",
        "def f(root, slug):\n    rel = f'docs/plans/{slug}.md'\n    return locate(root, rel)\n",
        "def f(root, name):\n    p = root / 'state' / 'handoffs' / name\n    if p.exists():\n        return p\n"
        "    return write_rel('state/handoffs', name)\n",
        "def f(root, name):\n    return root / 'state' / 'handoffs' / name[:7] / name\n",
    ],
)
def test_scan_passes_resolved_and_month_aware_reads(source: str) -> None:
    assert _flat_joins(source) == []
