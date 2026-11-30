"""Process-time bar for the budgeted gate's persisted corpus: a warm unchanged-tree setup and a
one-edit setup each cost under 500ms process time (DR-344 brightline) and spawn nothing.

Cadence tier: one cold populate of the copied scope costs tens of seconds.
"""

from __future__ import annotations

import gc
import pathlib
import shutil
import sys

import pytest

from coordinator_core.benchmarks.process_time import in_process_time_ms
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
    ignore = shutil.ignore_patterns("tests", "test_*", "__pycache__", "*.pyc")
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
