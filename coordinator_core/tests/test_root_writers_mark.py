"""Engine modules that resolve a scratch, build or durable root mark what they create there.

A module passes when it calls a marking helper (a name in `HELPERS`, or `run_scratch.claim`)
or has a `READ_ONLY_OR_PATH_ONLY` row saying why it need not.
The check is per module: a module that calls a helper once is not checked creation by creation.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCAN_DIRS = ("coordinator_core", "coordinator/bin", "scripts")

ROOT_KEYS = frozenset({"paths.scratch_root", "paths.build_root", "paths.durable_root"})
KEY_NAMES = frozenset({"SCRATCH_KEY", "_SCRATCH_KEY", "SCRATCH_ROOT_KEY"})
RESOLVERS = frozenset({
    "scratch_root", "build_root", "_scratch_root", "resolve_scratch_root", "_default_scratch_root",
    "_configured_scratch_root", "publish_engine_export_base", "legacy_publish_engine_export_base",
    "publish_gate_state_base", "publish_transform_memo_base", "build_output_dir", "kind_dir_for",
    "round_root", "resolve_destination", "resolve_authorised_destination", "loose_home", "_transform_memo_dir",
})
HELPERS = frozenset({
    "ensure_root_entry", "ensure_claim", "mkdtemp_in", "temp_dir_in", "mark_root_child", "mkdtemp_for_clone",
})
_PREFILTER = re.compile("|".join(sorted(map(re.escape, ROOT_KEYS | KEY_NAMES | RESOLVERS))))

READ_ONLY_OR_PATH_ONLY = {
    "coordinator/bin/unimatrix-relay.py": "reads run legs under the root; its mkdirs are socket and drop dirs",
    "coordinator_core/bash_guards/_dc_rm.py": "guard: compares a target path with the root",
    "coordinator_core/bash_guards/_rm_work_elsewhere.py": "guard: compares a target path with the root",
    "coordinator_core/bash_guards/destructive_rm_support.py": "guard: compares a target path with the root",
    "coordinator_core/bash_guards/guard_self_clone_into_repo.py": "guard: compares a clone destination with the root",
    "coordinator_core/group_em/low_disk.py": "reads free space at the root",
    "coordinator_core/group_em/run_delta.py": "builds the far box's program; that program marks its own folder",
    "coordinator_core/hooks/_em_write_budget.py": "guard: classifies a hand-write target",
    "coordinator_core/ops/box_dir_census.py": "read-only census",
    "coordinator_core/ops/box_root_inventory.py": "read-only inventory",
    "coordinator_core/ops/box_scratch_inputs.py": "read-only listing",
    "coordinator_core/ops/cruft_sweep.py": "sweeps under the root; its mkdirs are its own lock and log",
    "coordinator_core/ops/dispatch_emit/artifact_outputs.py": "path-only: parses and resolves; delivery is elsewhere",
    "coordinator_core/ops/dispatch_emit/run_add_writes.py": "path check only; its mkdir is inside the repo run dir",
    "coordinator_core/ops/dispatch_emit/runtime_writes.py": "path-only: maps settings keys to roots",
    "coordinator_core/ops/dispatch_emit/scratch_outputs.py": "path-only: parses and resolves declared outputs",
    "coordinator_core/ops/reconcile_bind_conflict_paths.py": "checks that a checkout lies under the root",
    "coordinator_core/ops/scratch_delete.py": "deletes under the root; its mkdir is the repo tombstone dir",
    "coordinator_core/provenance/contract.py": "path-only: declares ephemeral roots",
    "coordinator_core/scratch_reads.py": "read-only scan of file text",
    "coordinator_core/session/scratch_citations.py": "read-only citation check",
    "coordinator_core/warm/recovery_roots.py": "path check only",
    "coordinator_core/write_guards/_drive_root.py": "guard: names the roots a refused write may go to",
    "scripts/cloud_setup.py": "creates and registers the roots themselves, no entry in them",
}


def _name(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    return node.attr if isinstance(node, ast.Attribute) else None


def _is_test_module(rel: Path, tree: ast.Module) -> bool:
    """A test directory, a conftest, or a `test_*.py` that defines tests; the name alone never decides."""
    if "tests" in rel.parts or rel.name == "conftest.py":
        return True
    return rel.name.startswith("test_") and any(
        isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and n.name.lower().startswith("test")
        for n in tree.body
    )


def _resolves_root(tree: ast.Module) -> bool:
    local = {n.name for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value in ROOT_KEYS:
            return True
        if isinstance(node, (ast.Name, ast.Attribute)) and _name(node) in KEY_NAMES:
            return True
        # A bare call to a same-module function is judged by that function's own body.
        if isinstance(node, ast.Call) and _name(node.func) in RESOLVERS:
            if not (isinstance(node.func, ast.Name) and node.func.id in local):
                return True
    return False


def _calls_helper(tree: ast.Module) -> bool:
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if _name(node.func) in HELPERS:
            return True
        if isinstance(node.func, ast.Attribute) and node.func.attr == "claim" and _name(node.func.value) == "run_scratch":
            return True
    return False


def scan(repo_root: Path) -> dict[str, bool]:
    """``{module: calls a helper}`` for every non-test module under `SCAN_DIRS` that resolves a root."""
    found: dict[str, bool] = {}
    for top in SCAN_DIRS:
        for path in sorted((repo_root / top).rglob("*.py")):
            text = path.read_text(encoding="utf-8", errors="replace")
            if not _PREFILTER.search(text):
                continue
            rel = path.relative_to(repo_root)
            tree = ast.parse(text, filename=str(path))
            if not _is_test_module(rel, tree) and _resolves_root(tree):
                found[rel.as_posix()] = _calls_helper(tree)
    return found


def unmarked(found: dict[str, bool], table: dict[str, str]) -> list[str]:
    return sorted(m for m, helped in found.items() if not helped and m not in table)


def stale(found: dict[str, bool], table: dict[str, str]) -> list[str]:
    """Rows whose module is gone, no longer resolves a root, or now calls a helper."""
    return sorted(m for m in table if found.get(m, True))


@pytest.fixture(scope="module")
def engine_scan() -> dict[str, bool]:
    return scan(REPO_ROOT)


def test_every_root_resolving_module_marks_or_is_listed(engine_scan):
    missed = unmarked(engine_scan, READ_ONLY_OR_PATH_ONLY)
    assert not missed, (
        "these resolve a scratch, build or durable root without a marking helper "
        "(run_scratch.ensure_root_entry, run_scratch.claim, temp_layout.mkdtemp_in): " + ", ".join(missed)
    )


def test_no_table_row_is_stale(engine_scan):
    assert not stale(engine_scan, READ_ONLY_OR_PATH_ONLY)


def test_far_box_program_marks_its_folder():
    source = (REPO_ROOT / "coordinator_core/group_em/run_delta.py").read_text(encoding="utf-8")
    assert "run_scratch.mark_root_child(dest" in source


def test_product_modules_named_like_tests_are_scanned(engine_scan):
    for module in (
        "coordinator_core/ops/test_leg_remote.py",
        "coordinator_core/ops/test_leg_job.py",
        "coordinator_core/percolate/test_transform_parity.py",
    ):
        assert module in engine_scan


def _plant(tmp_path: Path, rel: str, source: str) -> dict[str, bool]:
    path = tmp_path / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8")
    return scan(tmp_path)


@pytest.mark.parametrize("source", [
    'd = configured("paths.scratch_root")\nPath(d, "x").mkdir()\n',
    'd = configured("paths.durable_root")\nPath(d, "x").mkdir()\n',
    'd = run_scratch.build_root() / "x"\nd.mkdir()\n',
    'from a import SCRATCH_KEY\nd = registry_get(SCRATCH_KEY)\nPath(d, "x").mkdir()\n',
    'd = ao.resolve_destination(entry)\nd.parent.mkdir(parents=True)\n',
])
def test_planted_unmarked_writer_is_red(tmp_path, source):
    found = _plant(tmp_path, "coordinator_core/test_planted.py", source)
    assert unmarked(found, {}) == ["coordinator_core/test_planted.py"]


@pytest.mark.parametrize("resolver", sorted(RESOLVERS))
def test_each_resolver_name_reaches_a_root(tmp_path, resolver):
    found = _plant(tmp_path, "scripts/planted.py", f"d = owner.{resolver}(x)\nd.mkdir()\n")
    assert unmarked(found, {}) == ["scripts/planted.py"]


def test_the_detached_test_leg_is_scanned(engine_scan):
    assert "coordinator_core/ops/dispatch_test_leg.py" in engine_scan


@pytest.mark.parametrize("call", [
    "run_scratch.ensure_root_entry(d, 'w')",
    "run_scratch.claim('r', 'k')",
    "temp_layout.mkdtemp_in('p', d)",
])
def test_planted_writer_using_a_helper_passes(tmp_path, call):
    found = _plant(tmp_path, "scripts/planted.py", f"d = run_scratch.scratch_root()\n{call}\n")
    assert found == {"scripts/planted.py": True}
    assert unmarked(found, {}) == []


def test_an_unrelated_claim_method_is_not_a_helper(tmp_path):
    found = _plant(tmp_path, "scripts/planted.py", "d = run_scratch.scratch_root()\nqueue.claim(d)\nd.mkdir()\n")
    assert unmarked(found, {}) == ["scripts/planted.py"]


def test_a_module_that_defines_tests_is_not_scanned(tmp_path):
    source = 'def test_x():\n    configured("paths.scratch_root")\n'
    assert _plant(tmp_path, "coordinator_core/test_planted.py", source) == {}


@pytest.mark.parametrize("found", [{}, {"m.py": True}])
def test_a_stale_row_is_red(found):
    assert stale(found, {"m.py": "read-only"}) == ["m.py"]
    assert stale({"m.py": False}, {"m.py": "read-only"}) == []
