"""A --source-ref outside the source checkout's current branch refuses before any commit clone is
materialised; an ancestor of, or equal to, the branch proceeds."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

pytestmark = [pytest.mark.spawns_process, pytest.mark.complete]

_BIN = Path(__file__).resolve().parent.parent


@pytest.fixture()
def rnd():
    spec = importlib.util.spec_from_file_location("_pr_source_ref_ancestor_gate", _BIN / "percolate-round.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(autouse=True)
def _managed_temp_under_tmp_path(tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "tmp"))
    (tmp_path / "tmp").mkdir()


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t", *args],
        check=True, capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.strip()


def _commit(repo: Path, text: str) -> str:
    (repo / "coordinator" / "bin" / "percolate-round.py").write_text(f"# {text}\n", encoding="utf-8")
    _git(repo, "commit", "-q", "-am", text)
    return _git(repo, "rev-parse", "HEAD")


def _repo(path: Path) -> tuple[Path, str, str]:
    """A repo on branch `landing` with two commits; returns (repo, first sha, head sha)."""
    (path / "coordinator" / "bin").mkdir(parents=True)
    _git(path, "init", "-q", "-b", "landing")
    (path / "coordinator" / "bin" / "percolate-round.py").write_text("# zero\n", encoding="utf-8")
    _git(path, "add", "-A")
    first = _commit(path, "first")
    return path, first, _commit(path, "second")


def _off_branch_merge(repo: Path, head: str) -> str:
    """A commit-tree merge of the branch head with a side commit, never reachable from the branch."""
    _git(repo, "checkout", "-q", "-b", "side", "HEAD~1")
    side = _commit(repo, "side")
    _git(repo, "checkout", "-q", "landing")
    tree = _git(repo, "rev-parse", f"{side}^{{tree}}")
    merge = _git(repo, "commit-tree", tree, "-p", head, "-p", side, "-m", "off-tree merge")
    _git(repo, "branch", "-D", "side")
    return merge


def _delegate(rnd, repo: Path, monkeypatch, source_ref):
    cc = rnd._commit_clone_module()
    monkeypatch.setattr(rnd, "_REPO_ROOT", repo)
    monkeypatch.setattr(rnd, "_bootstrap_engine", lambda: None)
    materialised: list[str] = []
    ran: list[list[str]] = []
    monkeypatch.setattr(
        cc, "materialise_commit_clone", lambda root, sha, cache: materialised.append(sha) or (repo / "clone")
    )
    monkeypatch.setattr(cc, "run_entry_from_clone", lambda clone, entry, a: ran.append(a) or 0)
    rc = rnd._delegate_to_commit_clone(["klabauter", "--source-ref", source_ref], source_ref, "round", "klabauter", None)
    return rc, materialised, ran


def test_an_off_branch_ref_refuses_naming_branch_and_fix_and_materialises_nothing(rnd, tmp_path, monkeypatch, capsys):
    repo, _, head = _repo(tmp_path / "agent-klabauter")
    merge = _off_branch_merge(repo, head)
    rc, materialised, ran = _delegate(rnd, repo, monkeypatch, merge)

    err = capsys.readouterr().err
    assert rc == rnd._EXIT_FAIL
    assert "percolate-round: refused, nothing staged:" in err
    assert merge in err and "'landing'" in err
    assert "merge the mirror head into the landing branch first" in err
    assert materialised == [] and ran == []


def test_an_ancestor_ref_proceeds_to_the_commit_clone(rnd, tmp_path, monkeypatch):
    repo, first, _ = _repo(tmp_path / "agent-klabauter")
    rc, materialised, ran = _delegate(rnd, repo, monkeypatch, first)

    assert rc == 0
    assert materialised == [first]
    assert len(ran) == 1


def test_a_ref_equal_to_the_branch_head_proceeds(rnd, tmp_path, monkeypatch):
    repo, _, head = _repo(tmp_path / "agent-klabauter")
    rc, materialised, _ = _delegate(rnd, repo, monkeypatch, head)

    assert rc == 0
    assert materialised == [head]


def test_a_detached_head_refuses_naming_that_no_branch_is_checked_out(rnd, tmp_path, monkeypatch, capsys):
    repo, first, head = _repo(tmp_path / "agent-klabauter")
    _git(repo, "checkout", "-q", "--detach", head)
    rc, materialised, _ = _delegate(rnd, repo, monkeypatch, first)

    err = capsys.readouterr().err
    assert rc == rnd._EXIT_FAIL
    assert "no branch is checked out" in err
    assert materialised == []


def test_no_source_ref_is_unchanged(rnd, tmp_path, monkeypatch):
    repo, _, head = _repo(tmp_path / "agent-klabauter")
    _git(repo, "checkout", "-q", "--detach", head)
    cc = rnd._commit_clone_module()
    monkeypatch.setattr(rnd, "_REPO_ROOT", repo)
    monkeypatch.setattr(cc, "materialise_commit_clone", lambda root, sha, cache: repo / "clone")
    monkeypatch.setattr(cc, "run_entry_from_clone", lambda clone, entry, a: 0)

    assert rnd._delegate_to_commit_clone(["klabauter"], None, "round", "klabauter", None) == 0


def test_a_target_source_repo_off_branch_ref_refuses(rnd, tmp_path, monkeypatch, capsys):
    repo, _, _ = _repo(tmp_path / "agent-klabauter")
    source_dir, _, src_head = _repo(tmp_path / "target")
    merge = _off_branch_merge(source_dir, src_head)
    monkeypatch.setattr(rnd, "_resolve_percolate_root", lambda override: "root")
    monkeypatch.setattr(rnd, "_branch0_gate", lambda target, root: str(source_dir))
    rc, materialised, _ = _delegate(rnd, repo, monkeypatch, merge)

    assert rc == rnd._EXIT_FAIL
    assert "merge the mirror head into the landing branch first" in capsys.readouterr().err
    assert materialised == []
