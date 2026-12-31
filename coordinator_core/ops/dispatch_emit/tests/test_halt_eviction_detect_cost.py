"""plan_tree_eviction's import-closure judge costs one stat per candidate file, not one per importer
per pass. Driven through `plan_tree_eviction` on a 300-file run whose broken chain forces many passes."""

from __future__ import annotations

import subprocess
import time
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit.halted_record_eviction import EVICTED_PARKED, plan_tree_eviction
from coordinator_core.testing import git_setup
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

REC = "state/warp/run-x"
SHARED = 20
FILLER = 300
CHAIN = 6
BROKEN = [f"chain/c{i}.py" for i in range(CHAIN)]

BASE_IS_FILE = 25300
BASE_PROCESS_MS = 640
MAX_PROCESS_MS = 300


def _git(root: Path, *args: str) -> None:
    git_setup.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args],
        cwd=root, check=True, capture_output=True, **no_console_creationflags(),
    )


def _write(root: Path, rel: str, text: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(text.encode("utf-8"))


def _filler_head(i: int) -> str:
    return f"X = {i}\n"


def _filler_run(i: int) -> str:
    a, b = i % SHARED, (i * 7 + 3) % SHARED
    return (
        f"from lib import m{a:02d} as a\nimport lib.m{b:02d} as b\n"
        f"X = {i}\nY = a.f() + b.f()\n"
    )


@pytest.fixture
def world(tmp_path: Path) -> tuple:
    root = tmp_path / "root"
    (root / REC).mkdir(parents=True)
    _git(root, "init", "-q")
    _write(root, "lib/__init__.py", "")
    for k in range(SHARED):
        _write(root, f"lib/m{k:02d}.py", "def f():\n    return 1\n")
    for i in range(FILLER):
        _write(root, f"pkg/f{i:03d}.py", _filler_head(i))
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "head")
    for i in range(FILLER):
        _write(root, f"pkg/f{i:03d}.py", _filler_run(i))
    _write(root, BROKEN[0], "def f(:\n")
    for i in range(1, CHAIN):
        mod = BROKEN[i - 1][:-3].replace("/", ".")
        _write(root, BROKEN[i], f"from {mod} import f\n")
    own = sorted([f"pkg/f{i:03d}.py" for i in range(FILLER)] + BROKEN)
    return root, own


def _plan(root: Path, own: list):
    withheld: dict = {}
    ev = plan_tree_eviction(root, REC, own, set(own), own, withheld, [])
    return ev, withheld


def test_chain_of_broken_files_is_judged_at_bounded_stat_cost(world, monkeypatch) -> None:
    root, own = world
    _plan(root, own[:3])
    probes: list = []
    real_is_file = Path.is_file

    def counting(self, *a, **kw):
        probes.append(str(self))
        return real_is_file(self, *a, **kw)

    monkeypatch.setattr(Path, "is_file", counting)
    start = time.process_time()
    ev, withheld = _plan(root, own)
    process_ms = (time.process_time() - start) * 1000
    monkeypatch.undo()

    assert ev is not None
    assert ev.unimportable == sorted(BROKEN)
    assert {withheld[p] for p in own} == {EVICTED_PARKED}
    assert len(probes) == len(set(probes)), f"{len(probes)} is_file probes over {len(set(probes))} paths (base {BASE_IS_FILE})"
    assert process_ms <= MAX_PROCESS_MS, f"{process_ms:.0f} ms process time (base {BASE_PROCESS_MS})"


def test_findings_match_a_per_pass_recompute(world) -> None:
    """The cross-pass reuse never changes a verdict: the cached run equals a run that recomputes every pass."""
    from coordinator_core.ops.dispatch_emit import halt_tree_check

    root, own = world
    cached = halt_tree_check.broken_paths(root, own, own)
    fresh = halt_tree_check.broken_paths(root, own, own, reuse=False)
    assert cached == fresh
    assert sorted(cached) == sorted(BROKEN)


def test_alias_reader_of_a_module_evicted_in_a_later_pass_is_rejudged(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import halt_tree_check

    root = tmp_path / "root"
    root.mkdir()
    _git(root, "init", "-q")
    _write(root, "pkg/__init__.py", "")
    _write(root, "pkg/g.py", "def f():\n    return 0\n\ndef k():\n    return 0\n")
    _write(root, "pkg/user.py", "x = 1\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "head")
    _write(root, "chain/c0.py", "def f(:\n")
    _write(root, "pkg/g.py", "from chain.c0 import f\ndef k():\n    return 1\n")
    _write(root, "pkg/user.py", "import pkg.g as gg\nx = gg.f()\ny = gg.k()\nz = gg.missing()\n")
    own = ["chain/c0.py", "pkg/g.py", "pkg/user.py"]
    cached = halt_tree_check.broken_paths(root, own, own)
    assert cached == halt_tree_check.broken_paths(root, own, own, reuse=False)
    assert {"chain/c0.py", "pkg/g.py"} <= set(cached)
