"""The safe wrapper's post-commit `porcelain_records` report is scoped to declared and committed paths."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import pathlib
import subprocess

import pytest
from coordinator_core.testing import git_setup

pytestmark = pytest.mark.complete

_BIN_DIR = pathlib.Path(__file__).resolve().parent.parent


def _load_cli_module():
    loader = importlib.machinery.SourceFileLoader(
        "coordinator_safe_commit_scoped_status", str(_BIN_DIR / "coordinator-safe-commit.py")
    )
    spec = importlib.util.spec_from_loader("coordinator_safe_commit_scoped_status", loader)
    mod = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    loader.exec_module(mod)
    return mod


def _git(root: pathlib.Path, *argv: str) -> str:
    return git_setup.run(["git", *argv], cwd=root, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture()
def dirty_repo(tmp_path: pathlib.Path) -> pathlib.Path:
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@example.invalid")
    _git(tmp_path, "config", "user.name", "t")
    for rel in ("declared.txt", "peer_tracked.txt"):
        (tmp_path / rel).write_text("v1\n", encoding="utf-8")
    _git(tmp_path, "add", "--", "declared.txt", "peer_tracked.txt")
    _git(tmp_path, "commit", "-q", "-m", "seed")
    (tmp_path / "declared.txt").write_text("v2\n", encoding="utf-8")
    (tmp_path / "peer_tracked.txt").write_text("peer edit\n", encoding="utf-8")
    (tmp_path / "noise").mkdir()
    for i in range(20):
        (tmp_path / "noise" / f"f{i}.txt").write_text("x\n", encoding="utf-8")
    return tmp_path


def _report(mod, capsys, root: pathlib.Path, sha, declared) -> dict:
    mod._print_committed_state(str(root), sha, declared)
    line = [ln for ln in capsys.readouterr().err.splitlines() if ln.startswith("{")][-1]
    return json.loads(line)


def test_records_hold_only_the_declared_path_not_the_dirty_tree(dirty_repo, capsys) -> None:
    mod = _load_cli_module()
    report = _report(mod, capsys, dirty_repo, None, ["declared.txt"])
    assert report["porcelain_records"] == [" M declared.txt"]


def test_committed_paths_join_the_scope_once_the_commit_landed(dirty_repo, capsys) -> None:
    mod = _load_cli_module()
    _git(dirty_repo, "add", "--", "declared.txt")
    _git(dirty_repo, "commit", "-q", "-m", "land declared")
    (dirty_repo / "declared.txt").write_text("v3\n", encoding="utf-8")
    sha = _git(dirty_repo, "rev-parse", "HEAD")
    report = _report(mod, capsys, dirty_repo, sha, [])
    assert report["committed_paths"] == ["declared.txt"]
    assert report["porcelain_records"] == [" M declared.txt"]


def test_an_empty_scope_reports_no_records_never_the_whole_tree(dirty_repo, capsys) -> None:
    mod = _load_cli_module()
    assert _report(mod, capsys, dirty_repo, None, [])["porcelain_records"] == []
    assert mod._scoped_porcelain_records(str(dirty_repo), []) == []


def test_a_large_declared_list_is_batched_and_still_scoped(dirty_repo, capsys) -> None:
    mod = _load_cli_module()
    ghosts = [f"ghost/{'d' * 60}/{i}.txt" for i in range(600)]
    batches = mod._argv_batches(sorted(ghosts))
    assert len(batches) > 1
    records = mod._scoped_porcelain_records(str(dirty_repo), [*ghosts, "declared.txt"])
    assert records == [" M declared.txt"]


def test_a_failing_batch_reports_none_not_a_partial_list(dirty_repo) -> None:
    mod = _load_cli_module()
    assert mod._scoped_porcelain_records(str(dirty_repo / "not-a-repo-dir-xyz"), ["declared.txt"]) is None


def test_declared_paths_cover_present_deleted_and_untracked() -> None:
    mod = _load_cli_module()
    params = {"paths": ["a"], "deleted_paths": ["b"], "untracked_paths": ["c"], "message": "m"}
    assert mod._declared_paths(params) == ["a", "b", "c"]
    assert mod._declared_paths({"paths": ["a"]}) == ["a"]
