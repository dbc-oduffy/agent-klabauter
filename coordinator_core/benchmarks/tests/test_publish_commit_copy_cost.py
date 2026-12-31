"""publish_commit_copy_cost: the copy mode against a tiny repo, and the refusals that keep a failed
sample from reading as a measurement."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from coordinator_core.benchmarks import publish_commit_copy_cost as cost
from coordinator_core.testing import git_setup

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

_FAKE_CLONE = """\
import importlib.abc

def materialise_commit_clone(repo, sha, cache):
    dest = cache / sha
    if not dest.is_dir():
        package = dest / "probe_pkg"
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("")
        (dest / "data.txt").write_text("x")
    return dest

class _CommitFill(importlib.abc.MetaPathFinder):
    def __init__(self, clone):
        pass

    def find_spec(self, fullname, path=None, target=None):
        return None
"""


def _git(root: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True, text=True, creationflags=_NO_WINDOW
    ).stdout.strip()


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    module = root / cost.CLONE_MODULE_REL
    module.parent.mkdir(parents=True)
    module.write_text(_FAKE_CLONE, encoding="utf-8")
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "-c", "user.email=t@example.invalid", "-c", "user.name=t", "commit", "-q", "-m", "one")
    return root


def _args(repo: Path, *extra: str) -> list[str]:
    head = _git(repo, "rev-parse", "HEAD")
    return ["--mode", "copy", "--repo", str(repo), "--sha", head, "--loader-sha", head, "--samples", "1", *extra]


def test_copy_mode_prints_cold_and_warm_and_survives_the_file_being_deleted(repo: Path, capsys) -> None:
    args = _args(repo, "--module", "probe_pkg")
    (repo / cost.CLONE_MODULE_REL).unlink()
    assert cost.main(args) == 0
    lines = capsys.readouterr().out.splitlines()
    cold = next(line for line in lines if line.startswith("cold: "))
    warm = next(line for line in lines if line.startswith("warm: "))
    assert "wall_ms=" in cold and "process_ms=" in cold and cold.endswith("files_written=2")
    assert warm.endswith("files_written=0")


def test_a_sample_whose_import_misses_the_clone_is_not_a_measurement(repo: Path, capsys) -> None:
    assert cost.main(_args(repo, "--module", "json")) == 1
    captured = capsys.readouterr()
    assert "no measurement" in captured.err
    assert "wall_ms" not in captured.out


def test_a_failing_git_call_is_not_a_measurement(repo: Path, capsys) -> None:
    assert cost.main(["--mode", "copy", "--repo", str(repo), "--sha", "0" * 40]) == 1
    captured = capsys.readouterr()
    assert "no measurement: git rev-parse failed" in captured.err
    assert "wall_ms" not in captured.out


def test_pinned_mode_prints_medians_through_the_real_loader(repo: Path, capsys) -> None:
    loader = repo / cost.PINNED_MODULE_REL
    loader.write_bytes((Path(__file__).resolve().parents[3] / cost.PINNED_MODULE_REL).read_bytes())
    package = repo / "coordinator_core"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.email=t@example.invalid", "-c", "user.name=t", "commit", "-q", "-m", "loader")
    args = ["--mode", "pinned", "--repo", str(repo), "--samples", "1", "--module", "coordinator_core"]
    assert cost.main(args) == 0
    row = next(line for line in capsys.readouterr().out.splitlines() if line.startswith("pinned: "))
    assert "wall_ms=" in row and "process_ms=" in row and row.endswith("files_written=0")


def test_pinned_mode_reads_unavailable_without_the_loader(repo: Path, capsys) -> None:
    assert cost.main(["--mode", "pinned", "--repo", str(repo)]) == 1
    assert "pinned: unavailable" in capsys.readouterr().out
