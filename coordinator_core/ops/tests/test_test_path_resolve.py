"""test_path_resolve maps a bare subproject test path to its repo-relative file and groups targets by rootdir."""
from __future__ import annotations

import subprocess
from pathlib import Path

from coordinator_core.ops import test_path_resolve as tpr
from coordinator_core.testing import git_setup
from coordinator_core.testing.git_template import git_template_session, init_repo_from_template  # noqa: F401


def _repo(tmp_path: Path) -> Path:
    sub = tmp_path / "sub"
    (sub / "tests").mkdir(parents=True)
    (sub / "pyproject.toml").write_text("[project]\nname='x'\n")
    (sub / "tests" / "test_live_cell.py").write_text("def test_a():\n    assert True\n")
    return tmp_path


def _tracked(files: list[str], calls: list[int] | None = None):
    def read() -> list[str]:
        if calls is not None:
            calls.append(1)
        return files
    return read


def test_rootdir_for_finds_the_subproject_marker(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    assert tpr.rootdir_for(root, "sub/tests/test_live_cell.py") == root / "sub"


def test_rootdir_for_returns_root_when_no_marker_below_it(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("")
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "test_a.py").write_text("")
    assert tpr.rootdir_for(tmp_path, "pkg/test_a.py") == tmp_path


def test_rootdir_for_picks_the_nearest_marker(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    (root / "sub" / "tests" / "conftest.py").write_text("")
    assert tpr.rootdir_for(root, "sub/tests/test_live_cell.py") == root / "sub" / "tests"


def test_unique_bare_path_maps_to_the_subproject(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    got = tpr.resolve_target(root, "tests/test_live_cell.py", _tracked(["sub/tests/test_live_cell.py", "README.md"]))
    assert got.path == "sub/tests/test_live_cell.py"
    assert got.rootdir == root / "sub"
    assert got.resolved
    assert got.candidates == ("sub/tests/test_live_cell.py",)


def test_the_node_suffix_is_kept(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    got = tpr.resolve_target(root, "tests/test_live_cell.py::test_a", _tracked(["sub/tests/test_live_cell.py"]))
    assert got.path == "sub/tests/test_live_cell.py::test_a"


def test_backslashes_are_normalised(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    got = tpr.resolve_target(root, "tests\\test_live_cell.py", _tracked(["sub/tests/test_live_cell.py"]))
    assert got.path == "sub/tests/test_live_cell.py"


def test_a_path_existing_under_root_is_kept_and_spawns_no_listing(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    calls: list[int] = []
    got = tpr.resolve_target(root, "sub/tests/test_live_cell.py", _tracked([], calls))
    assert got.path == "sub/tests/test_live_cell.py"
    assert got.rootdir == root / "sub"
    assert calls == []


def test_an_ambiguous_path_is_never_guessed(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    files = ["a/tests/test_live_cell.py", "b/tests/test_live_cell.py"]
    got = tpr.resolve_target(root, "tests/test_live_cell.py", _tracked(files))
    assert not got.resolved
    assert got.path == "tests/test_live_cell.py"
    assert got.candidates == tuple(files)


def test_an_unmatched_path_stays_unresolved_with_no_candidates(tmp_path: Path) -> None:
    got = tpr.resolve_target(tmp_path, "tests/none.py", _tracked(["sub/tests/other.py"]))
    assert not got.resolved
    assert got.candidates == ()


def test_the_suffix_match_respects_the_path_boundary(tmp_path: Path) -> None:
    got = tpr.resolve_target(tmp_path, "tests/test_a.py", _tracked(["sub/mytests/test_a.py"]))
    assert not got.resolved


def test_a_batch_reads_the_listing_once_and_only_when_needed(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    calls: list[int] = []
    out = tpr.resolve_targets(
        root, ["tests/test_live_cell.py", "tests/gone.py"], _tracked(["sub/tests/test_live_cell.py"], calls),
    )
    assert [r.resolved for r in out] == [True, False]
    assert len(calls) == 1
    calls.clear()
    tpr.resolve_targets(root, ["sub/tests/test_live_cell.py"], _tracked([], calls))
    assert calls == []


def test_group_by_rootdir_makes_targets_relative_to_their_rootdir(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    (root / "top_test.py").write_text("")
    groups = tpr.group_by_rootdir(root, ["sub/tests/test_live_cell.py::test_a", "top_test.py", "-x"])
    assert groups == {root / "sub": ["tests/test_live_cell.py::test_a"], root: ["top_test.py", "-x"]}


def test_default_listing_reads_git_ls_files(tmp_path: Path) -> None:
    import subprocess

    root = _repo(tmp_path)
    init_repo_from_template(root)
    git_setup.run(["git", "-C", str(root), "add", "-A"], check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    got = tpr.resolve_target(root, "tests/test_live_cell.py")
    assert got.path == "sub/tests/test_live_cell.py"
