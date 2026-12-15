"""Publish's git enumerations never walk untracked `state/warp` run scratch.

Pins the three publish.py enumerations that read untracked files (`_dirty_paths_under`'s `-uall`
status, `_dirty_publisher_paths`'s `ls-files -o`, `_identity_scan_rels`'s changed-set scope): with
10,000 untracked `state/warp` files beside 3 changed paths, each reports the changed set only.

Run: python -m pytest coordinator/bin/tests/test_publish_enumeration_excludes_state_warp.py -q
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process]

_BIN_DIR = Path(__file__).resolve().parent.parent
_SCRATCH_FILES = 10_000


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, _BIN_DIR / filename)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


publish = _load("publish_enumeration_excludes_state_warp_under_test", "publish.py")


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=str(root), capture_output=True, text=True, check=True, **no_console_creationflags()
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "coordinator" / "lib" / "percolate").mkdir(parents=True)
    _git(tmp_path, "init", "-q", str(root))
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    _git(root, "config", "commit.gpgsign", "false")
    (root / "coordinator" / "a.py").write_text("a = 1\n", encoding="utf-8")
    (root / "coordinator" / "b.py").write_text("b = 1\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "seed")
    for d in range(100):
        run = root / "state" / "warp" / f"ask-20261101T0000{d:02d}-aaaaaa" / "prompts"
        run.mkdir(parents=True)
        for i in range(_SCRATCH_FILES // 100):
            (run / f"p{i}.md").write_text("x\n", encoding="utf-8")
    return root


def _change_three(root: Path) -> list:
    (root / "coordinator" / "a.py").write_text("a = 2\n", encoding="utf-8")
    (root / "coordinator" / "b.py").unlink()
    (root / "coordinator" / "lib" / "percolate" / "new.py").write_text("n = 1\n", encoding="utf-8")
    return ["coordinator/a.py", "coordinator/b.py", "coordinator/lib/percolate/new.py"]


def test_dirty_paths_under_reports_the_changed_set_not_the_run_scratch(repo) -> None:
    changed = _change_three(repo)

    got = publish._dirty_paths_under(repo, [repo / "coordinator"])

    assert sorted(got) == changed
    assert not any(p.startswith("state/warp") for p in got)


def test_dirty_publisher_paths_reports_the_changed_publisher_set_only(repo) -> None:
    _change_three(repo)

    got = publish._dirty_publisher_paths(repo, _git(repo, "rev-parse", "HEAD"))

    assert got == ["coordinator/lib/percolate/new.py"]


def test_identity_scan_rels_is_the_changed_set_plus_seeds(repo) -> None:
    changed = _change_three(repo)

    rels = publish._identity_scan_rels(
        repo, {repo: {repo / rel for rel in changed}}, full_sweep=False, has_paths_mode=True
    )

    assert rels == [*sorted(changed), *publish._IDENTITY_CHECKER_SEED_RELS]
    assert not any(r.startswith("state/warp") for r in rels)


def test_a_mirror_scope_that_names_state_warp_is_the_only_way_it_is_walked(repo) -> None:
    """The refusal side: scoping the status to the record root does report its untracked scratch."""
    got = publish._dirty_paths_under(repo, [repo / "state" / "warp"])

    assert len(got) == _SCRATCH_FILES
