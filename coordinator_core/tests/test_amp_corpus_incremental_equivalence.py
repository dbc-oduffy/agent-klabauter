"""Falsifiers for the budgeted gate's persisted corpus: the uncached `_build_corpus_uncached` is the oracle."""

from __future__ import annotations

import ast
import dataclasses
import pathlib
import re
import shutil
from pathlib import Path

import pytest

from coordinator_core.tests import _amp_corpus_incremental as corpus_mod
from coordinator_core.tests import _amp_scan_incremental as inc
from coordinator_core.tests import test_no_unbatched_per_item_git_spawn as gate
from coordinator_core.tests import test_no_uncounted_spawn_on_budgeted_path as budgeted
from coordinator_core.tests._amp_corpus_incremental import corpus_incremental

pytestmark = pytest.mark.complete

_PKG = "coordinator_core"

_CORPUS: dict[str, str] = {
    f"{_PKG}/__init__.py": "",
    f"{_PKG}/pkg/__init__.py": "from .impl import g as h\n",
    f"{_PKG}/pkg/impl.py": (
        "import subprocess\n\ndef g(path):\n    subprocess.run(['git', 'commit', path], cwd='/repo')\n\n"
        "_TABLE = {'g': g}\n"
    ),
    f"{_PKG}/helper.py": (
        "import subprocess\n\ndef run_one(path):\n    subprocess.run(['git', 'add', path], cwd='/repo')\n\n"
        "def other(path):\n    return path\n\n"
        "_DISPATCH = {'one': run_one, 'other': other, 'dyn': make()}\n"
        "_LIST = [run_one, other]\n_TUP = (other,)\n_SET = {run_one}\n"
    ),
    f"{_PKG}/runner.py": "def execute(table, args):\n    return table[args[0]](args)\n",
    f"{_PKG}/entry.py": (
        "import asyncio\n"
        "import coordinator_core.pkg.impl as impl\n"
        "from coordinator_core import helper, runner\n"
        "from coordinator_core.helper import run_one, _DISPATCH as TABLE\n"
        "from coordinator_core.pkg import h\n\n"
        "_bound = helper.run_one\n"
        "_ANN: dict = {'a': run_one, 'b': helper.run_one, 'c': impl.g}\n\n"
        "def _entry(args):\n"
        "    run_one(args)\n    h(args)\n    helper.other(args)\n"
        "    return runner.execute(TABLE, args)\n\n"
        "async def _hop(loop, x, y):\n"
        "    await asyncio.to_thread(run_one, x)\n"
        "    await loop.run_in_executor(None, impl.g, x)\n"
        "    await asyncio.to_thread(y[0], x)\n"
    ),
    f"{_PKG}/rel.py": (
        "from . import helper\nfrom .helper import run_one as ro\n\n"
        "def use(p):\n    ro(p)\n    helper.run_one(p)\n"
    ),
    f"{_PKG}/shapes.py": (
        "import os.path\n"
        "import coordinator_core.helper\n"
        "from coordinator_core.helper import *\n"
        "from coordinator_core import helper\n"
        "from .. import helper as up\n"
        "try:\n    from coordinator_core.helper import run_one as ro2\nexcept ImportError:\n    ro2 = None\n\n"
        "def f():\n    from coordinator_core import runner\n    return runner.execute({}, [])\n\n"
        "_T = (helper_fn, helper.attr, 3, 'x')\n_E: dict = {}\n_D = {**other_map, 'k': ro2}\n"
        "_NAMED = coordinator_core.helper.run_one\n_L = helper.run_one\n_N: int\n"
    ),
    f"{_PKG}/plain.py": "def plain():\n    return 1\n",
    f"{_PKG}/loop.py": (
        "import subprocess\n\ndef sweep(items):\n    for q in items:\n        subprocess.run(['git', 'add', q])\n"
    ),
    "coordinator/bin/script.py": (
        "import subprocess\nfrom coordinator_core.helper import run_one\n\n"
        "def main(argv):\n    run_one(argv)\n    subprocess.run(['git', 'status'])\n"
    ),
}

_ENTRY = (f"{_PKG}/entry.py", "_entry")
_HOP = (f"{_PKG}/entry.py", "_hop")


def _uncached(roots):
    original = budgeted._scope_roots
    budgeted._scope_roots = lambda: tuple(roots)
    try:
        return budgeted._build_corpus_uncached()
    finally:
        budgeted._scope_roots = original


def _sync(root: pathlib.Path, files: dict[str, str | None]) -> None:
    wanted = {rel for rel, text in files.items() if text is not None}
    for path in list(root.rglob("*.py")):
        if path.relative_to(root).as_posix() not in wanted:
            path.unlink()
    for rel in wanted:
        target = root / rel
        data = files[rel].encode("utf-8")
        if target.exists() and target.read_bytes() == data:
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)


def _assert_corpora_equal(cached, oracle) -> None:
    cached_index, *cached_rest = cached
    oracle_index, *oracle_rest = oracle
    for field in dataclasses.fields(gate._FuncIndex):
        if field.name != "func_defs":
            assert getattr(cached_index, field.name) == getattr(oracle_index, field.name), field.name
    assert isinstance(cached_index.func_defs, inc._LazyFuncDefs)
    assert set(cached_index.func_defs) == set(oracle_index.func_defs)
    assert len(cached_rest) == len(oracle_rest) == 6
    _, imports, func_aliases, local_aliases, tables, table_aliases = oracle_rest
    hop_report = list(budgeted._UNRESOLVED_THREAD_HOP_CALLEES)
    for key, node in oracle_index.func_defs.items():
        facts = cached_index.func_defs[key]
        assert isinstance(facts, budgeted._FuncFacts), key
        assert (facts.name, facts.to_obj()) == (
            node.name,
            budgeted._FuncFacts.of_node(node).to_obj(),
        ), key
        args = (key[0], oracle_index, imports, func_aliases, local_aliases, tables, table_aliases)
        assert budgeted._direct_call_targets(facts, *args) == budgeted._direct_call_targets(
            node, *args
        ), key
        bare = args[:5]
        assert budgeted._direct_call_targets(facts, *bare) == budgeted._direct_call_targets(
            node, *bare
        ), key
    budgeted._UNRESOLVED_THREAD_HOP_CALLEES[:] = hop_report
    for position, (c, o) in enumerate(zip(cached_rest, oracle_rest)):
        assert list(c.items()) == list(o.items()), position


def _assert_equal(roots, cache_dir):
    cached, stats = corpus_incremental(tuple(roots), cache_dir)
    _assert_corpora_equal(cached, _uncached(roots))
    return stats


@pytest.fixture
def tree(tmp_path: Path):
    root = tmp_path / "tree"
    root.mkdir()
    files: dict[str, str | None] = dict(_CORPUS)
    _sync(root, files)
    return root, files, tmp_path / "cache"


def test_oracle_is_not_vacuous(tree) -> None:
    root, _, _ = tree
    index, spawn_sites, imports, func_aliases, local_aliases, tables, table_aliases = _uncached((root,))
    assert any(spawn_sites.values())
    assert any(imports.values()) and any(func_aliases.values()) and any(local_aliases.values())
    assert tables and any(table_aliases.values())
    assert index.direct_spawn_funcs and index.func_defs
    reached = budgeted._reachable_functions(
        {_ENTRY, _HOP}, index, imports, func_aliases, local_aliases, tables, table_aliases
    )
    assert (f"{_PKG}/helper.py", "run_one") in reached
    assert (f"{_PKG}/pkg/impl.py", "g") in reached
    assert budgeted._on_path_spawn_sites(reached, spawn_sites, set())


def test_cold_then_warm_equal_the_uncached_corpus(tree) -> None:
    root, _, cache = tree
    cold = _assert_equal((root,), cache)
    assert not cold.tree_hit and len(cold.summarised) == len(cold.parsed) > 0
    warm = _assert_equal((root,), cache)
    assert warm.tree_hit and warm.summarised == () and warm.parsed == ()


def test_cache_dir_none_equals_uncached_and_writes_nothing(tree) -> None:
    root, _, cache = tree
    stats = _assert_equal((root,), None)
    assert not stats.tree_hit
    assert not cache.exists()


def test_store_lives_in_its_own_namespace_and_never_clobbers_the_per_item_head(tree) -> None:
    root, _, cache = tree
    inc.scan_incremental((root,), cache)
    corpus_incremental((root,), cache)
    assert (cache / "head.bin").is_file() and (cache / corpus_mod._NAMESPACE / "head.bin").is_file()
    assert inc.scan_incremental((root,), cache)[1].tree_hit
    assert corpus_incremental((root,), cache)[1].tree_hit


def _delete_spawn(text: str) -> str:
    return re.sub(r"\bsubprocess\.(run|Popen|call)\(", "print(", text)


def _rename_first_def(text: str) -> str:
    match = re.search(r"def (\w+)\(", text)
    if match is None:
        return text
    name = match.group(1)
    return re.sub(rf"\b{re.escape(name)}\b", f"{name}_x", text)


def _drop_table_member(text: str) -> str:
    return re.sub(r"'(one|a|g)': \w+(\.\w+)?,? ?", "", text)


_EDITS = {
    "delete_spawn": _delete_spawn,
    "rename_callee": _rename_first_def,
    "add_alias": lambda t: t + "\nimport subprocess as _sp_alias\n",
    "shift_lines": lambda t: "\n" + t,
    "touch_comment": lambda t: t + "# touched\n",
    "drop_table_member": _drop_table_member,
    "add_local_alias": lambda t: t + "\n_late = helper.run_one\n",
}


def test_comment_only_edit_rewrites_the_head_and_keeps_the_body(tree) -> None:
    root, files, cache = tree
    store_dir = cache / corpus_mod._NAMESPACE
    _assert_equal((root,), cache)
    bodies = {p.name: p.stat().st_mtime_ns for p in store_dir.glob("body-*.bin")}
    rel = sorted(_CORPUS)[0]
    files[rel] = files[rel] + "# touched\n"
    _sync(root, files)
    assert _assert_equal((root,), cache).summarised == (rel,)
    assert {p.name: p.stat().st_mtime_ns for p in store_dir.glob("body-*.bin")} == bodies
    assert _assert_equal((root,), cache).tree_hit


@pytest.mark.parametrize("kind", sorted(_EDITS))
@pytest.mark.parametrize("rel", sorted(_CORPUS))
def test_single_file_edit_sweep(tree, rel, kind) -> None:
    root, files, cache = tree
    _assert_equal((root,), cache)
    edited = _EDITS[kind](files[rel])
    if edited == files[rel]:
        pytest.skip("edit does not apply to this file")
    files[rel] = edited
    _sync(root, files)
    stats = _assert_equal((root,), cache)
    assert stats.summarised == (rel,) == stats.parsed
    again = _assert_equal((root,), cache)
    assert again.tree_hit and again.parsed == ()


def _mut_add_file(files) -> None:
    files[f"{_PKG}/extra.py"] = (
        "import subprocess\nfrom coordinator_core.helper import run_one\n\n"
        "def extra(i):\n    subprocess.run(['git', 'add', i])\n\n_X = {'e': extra, 'r': run_one}\n"
    )


def _mut_delete_file(files) -> None:
    files[f"{_PKG}/helper.py"] = None


def _mut_syntax_error(files) -> None:
    files[f"{_PKG}/helper.py"] = "def (:\n"


def _mut_import_redirect(files) -> None:
    files[f"{_PKG}/entry.py"] = files[f"{_PKG}/entry.py"].replace(
        "from coordinator_core.helper import run_one,", "from coordinator_core.rel import ro as run_one,"
    )


def _mut_package_name_collision(files) -> None:
    files[f"{_PKG}/pkg.py"] = "def g(path):\n    return path\n"


def _mut_table_target_rename(files) -> None:
    files[f"{_PKG}/helper.py"] = files[f"{_PKG}/helper.py"].replace("_DISPATCH", "_DISPATCH2")


_MUTATIONS = {
    "add_file": _mut_add_file,
    "delete_file": _mut_delete_file,
    "syntax_error": _mut_syntax_error,
    "import_redirect": _mut_import_redirect,
    "package_name_collision": _mut_package_name_collision,
    "table_target_rename": _mut_table_target_rename,
}


@pytest.mark.parametrize("name", sorted(_MUTATIONS))
def test_cross_file_mutations_stay_equal(tree, name) -> None:
    root, files, cache = tree
    _assert_equal((root,), cache)
    _MUTATIONS[name](files)
    _sync(root, files)
    _assert_equal((root,), cache)
    assert _assert_equal((root,), cache).tree_hit


def test_one_edit_reparses_exactly_that_file(tree) -> None:
    root, files, cache = tree
    _assert_equal((root,), cache)
    rel = f"{_PKG}/plain.py"
    files[rel] += "CONST = 2\n"
    _sync(root, files)
    stats = _assert_equal((root,), cache)
    assert stats.summarised == (rel,) and stats.parsed == (rel,) and not stats.tree_hit


def test_walk_over_the_warm_corpus_equals_the_uncached_walk(tree) -> None:
    root, _, cache = tree
    corpus_incremental((root,), cache)
    cached, stats = corpus_incremental((root,), cache)
    assert stats.tree_hit and stats.parsed == ()
    reached = budgeted._reachable_functions({_ENTRY, _HOP}, *cached[:1], *cached[2:])
    cached_report = budgeted._unresolved_thread_hop_report()
    cached_sites = budgeted._on_path_spawn_sites(reached, cached[1], set())

    oracle = _uncached((root,))
    oracle_reached = budgeted._reachable_functions({_ENTRY, _HOP}, *oracle[:1], *oracle[2:])
    assert reached == oracle_reached
    assert budgeted._unresolved_thread_hop_report() == cached_report != ()
    assert cached_sites == budgeted._on_path_spawn_sites(oracle_reached, oracle[1], set())
    assert cached_sites


def test_warm_walk_parses_no_file(tree, monkeypatch) -> None:
    root, _, cache = tree
    corpus_incremental((root,), cache)
    cached, stats = corpus_incremental((root,), cache)
    assert stats.tree_hit

    def refuse(*args, **kwargs):
        raise AssertionError("warm call-edge walk parsed a file")

    monkeypatch.setattr(ast, "parse", refuse)
    reached = budgeted._reachable_functions({_ENTRY, _HOP}, *cached[:1], *cached[2:])
    assert _ENTRY in reached and _HOP in reached


@pytest.mark.parametrize("kind", ["touch_comment", "shift_lines"])
def test_a_facts_equal_edit_is_served_once_and_never_reparsed(tree, kind) -> None:
    root, files, cache = tree
    edited_rel, other_rel = f"{_PKG}/entry.py", f"{_PKG}/plain.py"
    _assert_equal((root,), cache)
    files[edited_rel] = _EDITS[kind](files[edited_rel])
    _sync(root, files)
    first = _assert_equal((root,), cache)
    assert first.summarised == (edited_rel,)
    assert _assert_equal((root,), cache).tree_hit

    files[other_rel] += "CONST = 2\n"
    _sync(root, files)
    later = _assert_equal((root,), cache)
    assert later.summarised == (other_rel,) == later.parsed


def test_a_facts_equal_edit_that_moves_a_hop_serves_the_new_hop_lineno(tree) -> None:
    root, files, cache = tree
    rel = f"{_PKG}/entry.py"
    _assert_equal((root,), cache)
    files[rel] = "\n\n" + files[rel]
    _sync(root, files)
    cached, _ = corpus_incremental((root,), cache)
    cached, _ = corpus_incremental((root,), cache)
    budgeted._UNRESOLVED_THREAD_HOP_CALLEES.clear()
    budgeted._reachable_functions({_HOP}, *cached[:1], *cached[2:])
    cached_report = budgeted._unresolved_thread_hop_report()
    oracle = _uncached((root,))
    budgeted._UNRESOLVED_THREAD_HOP_CALLEES.clear()
    budgeted._reachable_functions({_HOP}, *oracle[:1], *oracle[2:])
    assert cached_report == budgeted._unresolved_thread_hop_report() != ()


def test_a_top_level_function_check_answers_from_the_corpus_keys(tree, monkeypatch) -> None:
    root, _, cache = tree
    cached, _ = corpus_incremental((root,), cache)
    monkeypatch.setattr(budgeted, "_build_corpus", lambda: cached[:5])
    monkeypatch.setattr(budgeted, "_REPO_ROOT", root)

    def refuse(*args, **kwargs):
        raise AssertionError("a corpus file was parsed")

    monkeypatch.setattr(ast, "parse", refuse)
    assert budgeted._is_top_level_function(f"{_PKG}/entry.py", "_entry")
    assert budgeted._is_top_level_function(f"{_PKG}/entry.py", "_hop")
    assert not budgeted._is_top_level_function(f"{_PKG}/entry.py", "missing")
    assert not budgeted._is_top_level_function(f"{_PKG}/entry.py", "impl")
    monkeypatch.undo()
    outside = root / "outside.py"
    outside.write_text("def solo():\n    return 1\n", encoding="utf-8")
    monkeypatch.setattr(budgeted, "_build_corpus", lambda: cached[:5])
    monkeypatch.setattr(budgeted, "_REPO_ROOT", root)
    assert budgeted._is_top_level_function("outside.py", "solo")
    assert not budgeted._is_top_level_function("outside.py", "other")


def test_a_file_edited_mid_scan_costs_only_that_file_on_the_next_run(tree, monkeypatch) -> None:
    root, files, cache = tree
    rel = f"{_PKG}/plain.py"
    real_load = inc._Scan.load

    def racing_load(self, relpath):
        if relpath == rel and relpath not in self._loaded:
            (root / rel).write_text("def plain():\n    return 2\n", encoding="utf-8")
        return real_load(self, relpath)

    monkeypatch.setattr(inc._Scan, "load", racing_load)
    corpus_incremental((root,), cache)
    monkeypatch.setattr(inc._Scan, "load", real_load)
    stats = _assert_equal((root,), cache)
    assert stats.summarised == (rel,) and stats.parsed == (rel,)


def test_corpus_build_clears_the_unresolved_thread_hop_report(tree) -> None:
    root, _, cache = tree
    budgeted._UNRESOLVED_THREAD_HOP_CALLEES.append(("stale.py", "stale", 1))
    corpus_incremental((root,), cache)
    assert budgeted._unresolved_thread_hop_report() == ()


@pytest.mark.parametrize("victim", ["head.bin", "body"])
def test_corrupt_store_reads_as_a_cold_cache(tree, victim) -> None:
    root, _, cache = tree
    _assert_equal((root,), cache)
    store_dir = cache / corpus_mod._NAMESPACE
    blobs = [p for p in store_dir.iterdir() if p.is_file() and (p.name == victim or victim in p.name)]
    assert blobs, [p.name for p in store_dir.iterdir()]
    for blob in blobs:
        blob.write_bytes(b"\x00not a marshal blob")
    stats = _assert_equal((root,), cache)
    assert not stats.tree_hit and stats.summarised


def test_a_changed_analyzer_digest_invalidates_every_fact(tree, monkeypatch) -> None:
    root, _, cache = tree
    cold = _assert_equal((root,), cache)
    monkeypatch.setattr(corpus_mod, "_analyzer_digest", lambda: "another-analyzer")
    stats = _assert_equal((root,), cache)
    assert not stats.tree_hit and stats.summarised == cold.summarised


def test_analyzer_sources_cover_both_gates_the_detector_and_this_module() -> None:
    names = {p.name for p in corpus_mod._analyzer_sources()}
    assert {
        "_amp_corpus_incremental.py",
        "test_no_unbatched_per_item_git_spawn.py",
        "test_no_uncounted_spawn_on_budgeted_path.py",
        "detect.py",
    } <= names


def test_analyzer_digest_follows_a_source_edit(tmp_path, monkeypatch) -> None:
    source = tmp_path / "analyzer_source.py"
    source.write_text("a = 1\n", encoding="utf-8")
    monkeypatch.setattr(corpus_mod, "_analyzer_sources", lambda: (source,))
    before = corpus_mod._analyzer_digest()
    source.write_text("a = 2\n", encoding="utf-8")
    assert corpus_mod._analyzer_digest() != before


@pytest.mark.cadence
def test_live_scope_copy_cold_and_one_edit_equal_uncached(tmp_path: Path) -> None:
    copy_root = tmp_path / "copy"
    named = shutil.ignore_patterns("__pycache__", ".pytest_cache", "*.pyc")

    def ignore(directory: str, names: list[str]) -> set[str]:
        """trap: a live daemon leaves a unix socket under a scope root, which copytree cannot copy."""
        special = {
            name
            for name in names
            if not (Path(directory) / name).is_dir() and not (Path(directory) / name).is_file()
        }
        return set(named(directory, names)) | special

    for scope in gate._GATE_SCOPE_ROOTS:
        shutil.copytree(gate._REPO_ROOT / scope, copy_root / scope, ignore=ignore)
    roots = (copy_root,)
    cache = tmp_path / "copy-cache"
    assert not _assert_equal(roots, cache).tree_hit
    assert corpus_incremental(roots, cache)[1].tree_hit

    target = next(
        p
        for p in sorted((copy_root / _PKG).rglob("*.py"))
        if "tests" not in p.relative_to(copy_root).parts
        and re.search(r"^def \w+\(", p.read_text("utf-8"), re.M)
    )
    head, _, rest = target.read_text("utf-8").partition("\n")
    target.write_bytes((head + "\n\n" + rest).encode("utf-8"))
    stats = _assert_equal(roots, cache)
    assert stats.summarised == (target.relative_to(copy_root).as_posix(),)


def _summary_of(tmp_path: Path, text: str):
    path = tmp_path / "probe.py"
    path.write_text(text, encoding="utf-8")
    (record,) = gate._load_file_records([("probe.py", path)])
    return record, gate._summarise(record)


def test_summarise_without_repo_module_bindings_adds_no_qualified_call_imports(tmp_path) -> None:
    _, summary = _summary_of(
        tmp_path, "import os\nfrom os import path\n\ndef f():\n    os.getcwd()\n    path.join('a')\n"
    )
    assert {name for name, _ in summary.raw_imports} == {"path"}


def test_summarise_with_a_repo_module_binding_resolves_qualified_calls(tmp_path) -> None:
    _, summary = _summary_of(
        tmp_path,
        "from coordinator_core.tests import _amp_scan_store as s\n\ndef f():\n    s.load_head(1, 2)\n",
    )
    raw = dict(summary.raw_imports)
    assert ("load_head", "coordinator_core.tests._amp_scan_store") in raw["load_head"]


def test_summarising_never_mutates_the_shared_cached_tree(tmp_path) -> None:
    text = "from coordinator_core.tests import _amp_scan_store as s\n\ndef f():\n    s.load_head(1, 2)\n"
    record, _ = _summary_of(tmp_path, text)
    gate._summarise(record)
    again = gate._load_file_records([("probe.py", tmp_path / "probe.py")])[0]
    assert again is record
    assert ast.dump(record.tree) == ast.dump(ast.parse(text))
