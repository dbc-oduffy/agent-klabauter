"""Process-time bar for the amplification scan's blob-sha cache: a warm unchanged-tree rescan and a
one-edit rescan each cost under 500ms process time (DR-344 brightline) and spawn nothing.

Cadence tier: one cold populate of the live scope costs about 19s.
"""

from __future__ import annotations

import pathlib
import re
import shutil
import sys
import time

import pytest

from coordinator_core.benchmarks.process_time import in_process_time_ms
from coordinator_core.tests._amp_scan_incremental import scan_incremental
from coordinator_core.tests.test_no_unbatched_per_item_git_spawn import (
    _GATE_SCOPE_ROOTS,
    _REPO_ROOT,
    _gate_scope_paths,
)

pytestmark = pytest.mark.cadence

BAR_MS = 500.0

_SPAWN_EVENTS = frozenset(
    {"subprocess.Popen", "os.system", "os.spawn", "os.posix_spawn", "os.startfile"}
)

#: A mid-graph module that other scanned modules import from.
_EDIT_TARGET = "coordinator_core/atomic_replace.py"


class _SpawnCounter:
    """sys.addaudithook cannot be removed, so the hook stays installed and counts only while
    `active`. A Popen.__init__ patch would miss os.system and os.spawn*."""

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
    """Copies the non-test sources of the gate's scope roots under `dest`, preserving the
    repo-relative layout."""
    ignore = shutil.ignore_patterns("tests", "test_*", "__pycache__", "*.pyc")
    for root in _GATE_SCOPE_ROOTS:
        shutil.copytree(_REPO_ROOT / root, dest / root, ignore=ignore)
    return (dest,)


def test_warm_unchanged_tree_rescan_under_bar(tmp_path: pathlib.Path) -> None:
    roots = _gate_scope_paths()
    cache_dir = tmp_path / "cache"
    scan_incremental(roots, cache_dir)

    with _SPAWNS as spawns:
        result = {}

        def warm() -> None:
            result["stats"] = scan_incremental(roots, cache_dir)[1]

        timing = in_process_time_ms(warm)

    assert result["stats"].tree_hit, "warm rescan of an unchanged tree must be an L0 hit"
    assert spawns.count == 0, f"warm rescan spawned {spawns.count} process(es)"
    assert timing["process_time_ms"] < BAR_MS, timing


@pytest.fixture(scope="module")
def populated(tmp_path_factory: pytest.TempPathFactory):
    """A copied scoped tree with a fully populated cache: `(roots, cache_dir, target, original)`."""
    base = tmp_path_factory.mktemp("amp_warm")
    roots = _copy_scoped_sources(base / "tree")
    cache_dir = base / "cache"
    target = base / "tree" / _EDIT_TARGET
    original = target.read_bytes()
    scan_incremental(roots, cache_dir)
    return roots, cache_dir, target, original


def _reset(populated) -> None:
    roots, cache_dir, target, original = populated
    target.write_bytes(original)
    scan_incremental(roots, cache_dir)


def _body_variants(original: bytes) -> tuple[bytes, bytes]:
    """Two rewrites of the first indented integer assignment in a function body: the digest moves
    and no call fact does, and the line count is kept so no later function's digest moves."""
    match = re.search(rb"^(    \w+ = )(\d+)$", original, re.MULTILINE)
    assert match, f"{_EDIT_TARGET} has no indented integer assignment to rewrite"
    line = match.group(0)
    return tuple(
        original.replace(line, match.group(1) + str(int(match.group(2)) + bump).encode(), 1)
        for bump in (1000, 2000)
    )


def _first_call_ms(populated, content: bytes) -> tuple[float, object]:
    roots, cache_dir, target, _original = populated
    target.write_bytes(content)
    with _SPAWNS as spawns:
        start = time.process_time()
        stats = scan_incremental(roots, cache_dir)[1]
        elapsed = (time.process_time() - start) * 1000.0
    assert spawns.count == 0, f"first one-edit rescan spawned {spawns.count} process(es)"
    return elapsed, stats


def _steady_ms(populated, variants: tuple[bytes, bytes]) -> tuple[dict, list]:
    roots, cache_dir, target, _original = populated
    state = {"flip": 0, "stats": []}

    def edit_and_rescan() -> None:
        state["flip"] ^= 1
        target.write_bytes(variants[state["flip"]])
        state["stats"].append(scan_incremental(roots, cache_dir)[1])

    with _SPAWNS as spawns:
        timing = in_process_time_ms(edit_and_rescan)

    assert state["stats"], "the timed callable never ran"
    assert not any(s.tree_hit for s in state["stats"]), "every edited rescan must be an L0 miss"
    assert spawns.count == 0, f"one-edit rescan spawned {spawns.count} process(es)"
    return timing, state["stats"]


def test_one_edit_rescan_under_bar(populated) -> None:
    _reset(populated)
    original = populated[3]
    timing, _stats = _steady_ms(populated, (original + b"\n# edit-a\n", original + b"\n# edit-bb\n"))
    assert timing["process_time_ms"] < BAR_MS, timing


def test_comment_edit_first_call_under_bar(populated) -> None:
    _reset(populated)
    elapsed, stats = _first_call_ms(populated, populated[3] + b"\n# first-call\n")
    assert len(stats.parsed) == 1, stats.parsed
    assert elapsed < BAR_MS, elapsed


def test_function_body_edit_first_call_and_steady_under_bar(populated) -> None:
    _reset(populated)
    variants = _body_variants(populated[3])
    elapsed, first = _first_call_ms(populated, variants[0])
    assert len(first.parsed) == 1, first.parsed
    assert elapsed < BAR_MS, f"first call {elapsed:.1f}ms"
    timing, stats = _steady_ms(populated, variants)
    assert all(len(s.parsed) == 1 for s in stats), [s.parsed for s in stats]
    assert timing["process_time_ms"] < BAR_MS, timing
