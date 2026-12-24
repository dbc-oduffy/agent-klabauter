"""Process-time bar for the budgeted gate's persisted corpus: a warm unchanged-tree setup and a
one-edit setup each cost under 500ms process time (DR-344 brightline) and spawn nothing.

Cadence tier: one cold populate of the copied scope costs tens of seconds.
"""

from __future__ import annotations

import subprocess
import ast
import copy
import gc
import pathlib
import shutil
import sys

import pytest

from coordinator_core.benchmarks.process_time import in_process_time_ms
from coordinator_core.tests import _amp_scan_incremental as inc
from coordinator_core.tests import _amp_scan_store as store
from coordinator_core.tests import test_no_uncounted_spawn_on_budgeted_path as budgeted
from coordinator_core.tests._amp_corpus_incremental import corpus_incremental
from coordinator_core.tests.test_no_unbatched_per_item_git_spawn import (
    _GATE_SCOPE_ROOTS,
    _REPO_ROOT,
    _WALK_CACHE,
)

pytestmark = pytest.mark.cadence

BAR_MS = 500.0

_SPAWN_EVENTS = frozenset(
    {"subprocess.Popen", "os.system", "os.spawn", "os.posix_spawn", "os.startfile"}
)

_EDIT_TARGET = "coordinator_core/atomic_replace.py"


class _SpawnCounter:
    """trap: sys.addaudithook cannot be removed, so the hook stays installed and counts only while
    `active`; a Popen.__init__ patch would miss os.system and os.spawn*."""

    def __init__(self) -> None:
        self.active = False
        self.count = 0
        sys.addaudithook(self._hook)

    def _hook(self, event: str, _args: tuple) -> None:
        if self.active and event in _SPAWN_EVENTS:
            self.count += 1

    def __enter__(self) -> "_SpawnCounter":
        self.count = 0
        self.active = True
        return self

    def __exit__(self, *_exc: object) -> None:
        self.active = False


_SPAWNS = _SpawnCounter()


def _copy_scoped_sources(dest: pathlib.Path) -> tuple[pathlib.Path, ...]:
    """Copies the non-test sources of the gate's scope roots under `dest`, keeping the repo-relative layout."""
    named = shutil.ignore_patterns("tests", "test_*", "__pycache__", "*.pyc")

    def ignore(directory: str, names: list[str]) -> set[str]:
        """trap: a live daemon leaves a unix socket under a scope root, which copytree cannot copy."""
        special = {
            name
            for name in names
            if not (pathlib.Path(directory) / name).is_dir()
            and not (pathlib.Path(directory) / name).is_file()
        }
        return set(named(directory, names)) | special

    for root in _GATE_SCOPE_ROOTS:
        shutil.copytree(_REPO_ROOT / root, dest / root, ignore=ignore)
    return (dest,)


def _populate(roots: tuple[pathlib.Path, ...], cache_dir: pathlib.Path) -> None:
    """Cold populate, then drops what a cold build leaves in-process so the timed call starts as a fresh process would."""
    corpus_incremental(roots, cache_dir)
    _WALK_CACHE.clear()
    gc.collect()


def test_warm_unchanged_tree_setup_under_bar(tmp_path: pathlib.Path) -> None:
    roots = _copy_scoped_sources(tmp_path / "tree")
    cache_dir = tmp_path / "cache"
    _populate(roots, cache_dir)

    with _SPAWNS as spawns:
        result = {}

        def warm() -> None:
            result["stats"] = corpus_incremental(roots, cache_dir)[1]

        timing = in_process_time_ms(warm)

    stats = result["stats"]
    assert stats.tree_hit, "warm setup of an unchanged tree must be an L0 hit"
    assert stats.summarised == () and stats.parsed == (), stats
    assert spawns.count == 0, f"warm setup spawned {spawns.count} process(es)"
    assert timing["process_time_ms"] < BAR_MS, timing


def test_one_edit_setup_reparses_only_that_file_under_bar(tmp_path: pathlib.Path) -> None:
    roots = _copy_scoped_sources(tmp_path / "tree")
    cache_dir = tmp_path / "cache"
    target = tmp_path / "tree" / _EDIT_TARGET
    original = target.read_bytes()
    variants = (original + b"\n# edit-a\n", original + b"\n# edit-bb\n")
    _populate(roots, cache_dir)

    state = {"flip": 0, "stats": []}

    def edit_and_setup() -> None:
        state["flip"] ^= 1
        target.write_bytes(variants[state["flip"]])
        state["stats"].append(corpus_incremental(roots, cache_dir)[1])

    with _SPAWNS as spawns:
        timing = in_process_time_ms(edit_and_setup)

    assert state["stats"], "the timed callable never ran"
    for stats in state["stats"]:
        assert not stats.tree_hit, "every edited setup must be an L0 miss"
        assert stats.summarised == (_EDIT_TARGET,) == stats.parsed, stats
    assert spawns.count == 0, f"one-edit setup spawned {spawns.count} process(es)"
    assert timing["process_time_ms"] < BAR_MS, timing


def _live_entry_keys(index) -> set[tuple[str, str]]:
    keys = {
        (relpath, names[0])
        for relpath, names in budgeted._BUDGETED_ENTRYPOINTS.values()
    }
    return {key for key in keys if key in index.func_defs}


def _walk_parse_count(monkeypatch, corpus) -> tuple[int, set]:
    """Parses counted while `_reachable_functions` walks every budgeted entrypoint over `corpus`."""
    parses: list[int] = []
    real_parse = ast.parse

    def counting_parse(*args, **kwargs):
        parses.append(1)
        return real_parse(*args, **kwargs)

    monkeypatch.setattr(ast, "parse", counting_parse)
    entries = _live_entry_keys(corpus[0])
    reached = budgeted._reachable_functions(entries, *corpus[:1], *corpus[2:])
    monkeypatch.undo()
    return len(parses), reached


def test_warm_walk_of_the_live_entrypoints_parses_no_scope_file(
    tmp_path: pathlib.Path, monkeypatch
) -> None:
    roots = _copy_scoped_sources(tmp_path / "tree")
    cache_dir = tmp_path / "cache"
    _populate(roots, cache_dir)
    corpus, stats = corpus_incremental(roots, cache_dir)
    assert stats.tree_hit and stats.parsed == ()

    walked, reached = _walk_parse_count(monkeypatch, corpus)
    assert len(reached) > len(_live_entry_keys(corpus[0])) > 0
    assert walked == 0, f"a warm walk parsed {walked} scope file(s)"

    paths = {
        path.relative_to(roots[0]).as_posix(): path
        for scope in _GATE_SCOPE_ROOTS
        for path in sorted((roots[0] / scope).rglob("*.py"))
    }
    control = inc._Scan(
        paths, {rel: store.content_key(path.read_bytes()) for rel, path in paths.items()}
    )
    ast_backed = inc._LazyFuncDefs(set(corpus[0].func_defs), control.func_nodes)
    withheld_index = copy.copy(corpus[0])
    withheld_index.func_defs = ast_backed
    withheld = (withheld_index, *corpus[1:])
    control_parses, control_reached = _walk_parse_count(monkeypatch, withheld)
    assert control_parses > 0, "the AST-backed control walk parsed nothing, so the count is vacuous"
    assert control_reached == reached


def test_walk_after_a_served_comment_edit_parses_no_scope_file(
    tmp_path: pathlib.Path, monkeypatch
) -> None:
    roots = _copy_scoped_sources(tmp_path / "tree")
    cache_dir = tmp_path / "cache"
    target = tmp_path / "tree" / _EDIT_TARGET
    _populate(roots, cache_dir)
    target.write_bytes(target.read_bytes() + b"\n# served once\n")
    edited = corpus_incremental(roots, cache_dir)[1]
    assert edited.summarised == (_EDIT_TARGET,)
    _WALK_CACHE.clear()
    gc.collect()

    corpus, stats = corpus_incremental(roots, cache_dir)
    assert stats.tree_hit and stats.summarised == () and stats.parsed == (), stats
    walked, _ = _walk_parse_count(monkeypatch, corpus)
    assert walked == 0, f"a walk in the scan after a served edit parsed {walked} scope file(s)"


def test_parse_classes_separate_the_harness_floor_from_a_scope_file_parse() -> None:
    from coordinator_core.benchmarks import amp_corpus_setup as setup

    roots = _GATE_SCOPE_ROOTS
    classify = setup.classify_parse
    assert classify("/site-packages/_pytest/_code/source.py::getstatementrange_ast", "source", roots) == setup.HARNESS_FLOOR
    assert classify("coordinator_core/tests/x.py::f", "/var/folders/t/coordinator_core/h.py", roots) == setup.FIXTURE_PARSE
    assert classify("coordinator_core/tests/x.py::f", "<source string>", roots) == setup.SOURCE_STRING_PARSE
    assert classify("coordinator_core/tests/x.py::f", "coordinator_core/ops/a.py", roots) == setup.SCOPE_FILE_PARSE
    assert classify("coordinator_core/tests/x.py::f", "coordinator/bin/a.py", roots) == setup.SCOPE_FILE_PARSE
    assert classify("coordinator_core/tests/x.py::f", "docs/a.py", roots) == setup.FIXTURE_PARSE


def test_spawn_caller_names_the_frame_behind_a_counting_popen_wrapper() -> None:
    from coordinator_core.benchmarks import amp_corpus_setup as setup
    from coordinator_core.benchmarks.spawn_counter import _count_spawns_attributed

    seen: list[str] = []
    mp = pytest.MonkeyPatch()
    try:
        with _count_spawns_attributed(mp):
            import subprocess

            real_init = subprocess.Popen.__init__

            def probe(self, *a, **kw):
                seen.append(setup._spawn_caller())

            subprocess.Popen.__init__ = probe  # type: ignore[method-assign]
            try:
                subprocess.Popen(["true"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            finally:
                subprocess.Popen.__init__ = real_init  # type: ignore[method-assign]
    finally:
        mp.undo()
    assert seen and "test_amp_corpus_warm_process_time.py::test_spawn_caller" in seen[0], seen


def test_is_top_level_function_serves_a_scope_file_from_the_index_and_parses_a_fixture(
    tmp_path: pathlib.Path, monkeypatch
) -> None:
    scope_rel = "coordinator_core/atomic_replace.py"
    fixture = tmp_path / "outside.py"
    fixture.write_text("def only_here():\n    return 1\n", encoding="utf-8")
    fake_index = type("I", (), {"func_defs": {(scope_rel, "atomic_replace"): object()}})()
    corpus = (fake_index, {}, {scope_rel: {}}, {}, {}, {}, {})
    monkeypatch.setattr(budgeted, "_build_corpus", lambda: corpus)
    monkeypatch.setattr(budgeted, "_REPO_ROOT", tmp_path)

    parses: list[int] = []
    real_parse = ast.parse
    monkeypatch.setattr(ast, "parse", lambda *a, **k: (parses.append(1), real_parse(*a, **k))[1])

    assert budgeted._is_top_level_function(scope_rel, "atomic_replace") is True
    assert budgeted._is_top_level_function(scope_rel, "absent") is False
    assert parses == [], "a scope file in the corpus must be answered from the index, never parsed"
    assert budgeted._is_top_level_function("outside.py", "only_here") is True
    assert parses == [1], "a file outside the corpus keeps its own parse"
