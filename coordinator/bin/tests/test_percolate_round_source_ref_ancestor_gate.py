"""A --source-ref the checkout's branch lacks proceeds to the pinned run when a remote branch holds it
and refuses, naming the push command, when none does; an ancestor of, or equal to, HEAD proceeds, on a
detached HEAD too. Nothing is activated on a refusal. `source_preflight` judges the ref again."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.percolate import source_preflight
from coordinator_core.testing import git_setup

pytestmark = [pytest.mark.spawns_process, pytest.mark.complete]

_BIN = Path(__file__).resolve().parent.parent

REAL_SOURCE_PREFLIGHT = True


@pytest.fixture()
def rnd():
    spec = importlib.util.spec_from_file_location("_pr_source_ref_ancestor_gate", _BIN / "percolate-round.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _git(repo: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t", *args],
        check=True, capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.strip()


def _commit(repo: Path, text: str) -> str:
    (repo / "f.txt").write_text(f"{text}\n", encoding="utf-8")
    _git(repo, "add", "f.txt")
    _git(repo, "commit", "-q", "-m", text)
    return _git(repo, "rev-parse", "HEAD")


def _repo(path: Path) -> tuple[Path, str, str]:
    """A repo on branch `landing` with two commits and a bare `origin`; returns (repo, first sha, head sha)."""
    path.mkdir(parents=True)
    _git(path, "init", "-q", "-b", "landing")
    first = _commit(path, "first")
    head = _commit(path, "second")
    origin = path.parent / f"{path.name}-origin.git"
    _git(path.parent, "init", "-q", "--bare", str(origin))
    _git(path, "remote", "add", "origin", str(origin))
    _git(path, "push", "-q", "origin", "landing")
    return path, first, head


def _off_branch(repo: Path, head: str) -> str:
    """A commit on top of `head`'s parent that the checked-out branch never reaches."""
    tree = _git(repo, "rev-parse", f"{head}^{{tree}}")
    return _git(repo, "commit-tree", tree, "-p", f"{head}~1", "-m", "off branch")


def _push(repo: Path, sha: str) -> None:
    _git(repo, "push", "-q", "origin", f"{sha}:refs/heads/release")


def _delegate(rnd, repo: Path, monkeypatch, source_ref):
    ran: list[list[str]] = []
    loader = SimpleNamespace(
        PinnedSourceError=RuntimeError,
        activate=lambda root, sha: None,
        deactivate=lambda: None,
        run_entry=lambda root, sha, entry, argv: ran.append(argv) or 0,
    )
    activated: list[str] = []
    monkeypatch.setattr(rnd, "_REPO_ROOT", repo)
    monkeypatch.setattr(rnd, "_bootstrap_engine", lambda: None)
    monkeypatch.setattr(rnd, "_pinned_source_for", lambda root, sha: activated.append(sha) or (loader, sha))
    argv = ["klabauter"] + (["--source-ref", source_ref] if source_ref else [])
    rc = rnd._delegate_to_pinned_source(argv, source_ref, "round", "klabauter", None)
    return rc, activated, ran


def test_an_unpushed_off_branch_ref_refuses_with_the_push_command_and_activates_nothing(
    rnd, tmp_path, monkeypatch, capsys
):
    repo, _, head = _repo(tmp_path / "agent-klabauter")
    off = _off_branch(repo, head)
    rc, activated, ran = _delegate(rnd, repo, monkeypatch, off)

    err = capsys.readouterr().err
    assert rc == rnd._EXIT_FAIL
    assert "percolate-round: refused, nothing staged:" in err
    assert f"push origin {off}:refs/heads/candidate-source" in err
    assert activated == [] and ran == []


def test_a_pushed_off_branch_ref_proceeds(rnd, tmp_path, monkeypatch):
    repo, _, head = _repo(tmp_path / "agent-klabauter")
    off = _off_branch(repo, head)
    _push(repo, off)
    rc, activated, ran = _delegate(rnd, repo, monkeypatch, off)

    assert rc == 0 and activated == [off] and len(ran) == 1


def test_an_ancestor_ref_proceeds(rnd, tmp_path, monkeypatch):
    repo, first, _ = _repo(tmp_path / "agent-klabauter")
    rc, activated, ran = _delegate(rnd, repo, monkeypatch, first)

    assert rc == 0 and activated == [first] and len(ran) == 1


def test_a_detached_head_proceeds_for_a_pushed_commit_and_for_an_ancestor(rnd, tmp_path, monkeypatch):
    repo, first, head = _repo(tmp_path / "agent-klabauter")
    off = _off_branch(repo, head)
    _push(repo, off)
    _git(repo, "checkout", "-q", "--detach", head)

    rc, activated, _ = _delegate(rnd, repo, monkeypatch, off)
    assert rc == 0 and activated == [off]

    rc, activated, _ = _delegate(rnd, repo, monkeypatch, first)
    assert rc == 0 and activated == [first]


def test_a_detached_head_still_refuses_an_unpushed_commit(rnd, tmp_path, monkeypatch, capsys):
    repo, _, head = _repo(tmp_path / "agent-klabauter")
    off = _off_branch(repo, head)
    _git(repo, "checkout", "-q", "--detach", head)
    rc, activated, _ = _delegate(rnd, repo, monkeypatch, off)

    assert rc == rnd._EXIT_FAIL
    assert f"push origin {off}:refs/heads/candidate-source" in capsys.readouterr().err
    assert activated == []


def test_no_source_ref_is_pinned_at_head(rnd, tmp_path, monkeypatch):
    repo, _, head = _repo(tmp_path / "agent-klabauter")
    rc, activated, ran = _delegate(rnd, repo, monkeypatch, None)

    assert rc == 0 and activated == [head] and ran == [["percolate-round.py", "klabauter"]]


def test_a_target_source_repo_unpushed_ref_refuses_with_the_push_command(rnd, tmp_path, monkeypatch, capsys):
    repo, _, _ = _repo(tmp_path / "agent-klabauter")
    source_dir, _, src_head = _repo(tmp_path / "target")
    off = _off_branch(source_dir, src_head)
    monkeypatch.setattr(rnd, "_resolve_percolate_root", lambda override: "root")
    monkeypatch.setattr(rnd, "_branch0_gate", lambda target, root, source_ref=None: str(source_dir))
    rc, activated, _ = _delegate(rnd, repo, monkeypatch, off)

    assert rc == rnd._EXIT_FAIL
    err = capsys.readouterr().err
    assert f"push origin {off}:refs/heads/candidate-source" in err
    assert str(source_dir) in err
    assert activated == []


def test_a_target_source_repo_pushed_ref_proceeds_from_the_checkout_head(rnd, tmp_path, monkeypatch):
    repo, _, agent_klabauter_head = _repo(tmp_path / "agent-klabauter")
    source_dir, _, src_head = _repo(tmp_path / "target")
    off = _off_branch(source_dir, src_head)
    _push(source_dir, off)
    seen: list[object] = []
    monkeypatch.setattr(rnd, "_resolve_percolate_root", lambda override: "root")
    monkeypatch.setattr(
        rnd, "_branch0_gate", lambda target, root, source_ref=None: seen.append(source_ref) or str(source_dir)
    )
    rc, activated, ran = _delegate(rnd, repo, monkeypatch, off)

    assert rc == 0 and activated == [agent_klabauter_head]
    assert seen == [off]
    assert ran[0][-2:] == ["--source-ref", off]


def test_source_preflight_refuses_a_commit_on_no_remote_branch_and_admits_it_once_pushed(tmp_path):
    repo, _, head = _repo(tmp_path / "agent-klabauter")
    mirror, _, _ = _repo(tmp_path / "mirror")
    off = _off_branch(repo, head)

    refusal = source_preflight.check_source_published(repo, mirror, allow_rollback=True, source_ref=off)
    assert refusal and off[:7] in refusal

    _git(repo, "push", "-q", "origin", f"{off}:refs/heads/elsewhere")
    assert source_preflight.check_source_published(repo, mirror, allow_rollback=True, source_ref=off) is None
