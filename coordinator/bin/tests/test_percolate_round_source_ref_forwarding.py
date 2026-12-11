"""The clone's round receives the caller's --source-ref when only the target's source repo holds it,
and the clone sha when the checkout itself holds it."""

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
    spec = importlib.util.spec_from_file_location("_pr_source_ref_forwarding", _BIN / "percolate-round.py")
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


def _repo_with_commit(path: Path, text: str) -> tuple[Path, str]:
    (path / "coordinator" / "bin").mkdir(parents=True)
    _git(path, "init", "-q")
    (path / "coordinator" / "bin" / "percolate-round.py").write_text(f"# {text}\n", encoding="utf-8")
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", text)
    return path, _git(path, "rev-parse", "HEAD")


def _delegate(rnd, repo: Path, source_dir: Path, monkeypatch, source_ref, argv):
    cc = rnd._commit_clone_module()
    monkeypatch.setattr(rnd, "_REPO_ROOT", repo)
    monkeypatch.setattr(rnd, "_bootstrap_engine", lambda: None)
    monkeypatch.setattr(rnd, "_resolve_percolate_root", lambda override: "root")
    monkeypatch.setattr(rnd, "_branch0_gate", lambda target, root: str(source_dir))
    ran: list[tuple[Path, list[str]]] = []
    monkeypatch.setattr(cc, "run_entry_from_clone", lambda clone, entry, a: ran.append((clone, a)) or 0)
    rc = rnd._delegate_to_commit_clone(argv, source_ref, "agent-coordinator", "agent-coordinator", None)
    return rc, ran


def _forwarded_refs(argv: list[str]) -> list[str]:
    return [argv[i + 1] for i, a in enumerate(argv) if a == "--source-ref"]


def test_a_ref_held_only_by_the_target_source_repo_is_forwarded_unchanged(rnd, tmp_path, monkeypatch):
    repo, head = _repo_with_commit(tmp_path / "agent-klabauter", "agent-klabauter")
    source_dir, target_sha = _repo_with_commit(tmp_path / "target", "target")
    argv = ["agent-coordinator", "--source-ref", target_sha]
    rc, ran = _delegate(rnd, repo, source_dir, monkeypatch, target_sha, argv)

    assert rc == 0
    [(clone, forwarded)] = ran
    assert clone.name == head
    assert _forwarded_refs(forwarded)[-1] == target_sha
    assert head not in forwarded


def test_a_ref_held_by_the_checkout_is_forwarded_as_the_clone_sha(rnd, tmp_path, monkeypatch):
    repo, shipped = _repo_with_commit(tmp_path / "agent-klabauter", "agent-klabauter")
    (repo / "coordinator" / "bin" / "percolate-round.py").write_text("# later\n", encoding="utf-8")
    _git(repo, "commit", "-q", "-am", "later")
    source_dir, _ = _repo_with_commit(tmp_path / "target", "target")
    short = shipped[:10]
    rc, ran = _delegate(rnd, repo, source_dir, monkeypatch, short, ["agent-coordinator", "--source-ref", short])

    assert rc == 0
    [(clone, forwarded)] = ran
    assert clone.name == shipped
    assert _forwarded_refs(forwarded)[-1] == shipped
