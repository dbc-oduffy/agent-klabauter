"""percolate-round reads its code and publisher chain from the round's commit, in the checkout.

Driven through `main()` (default arguments) on a tmp_path repo whose publisher-chain file differs
from its HEAD; the entry run is recorded under the real pin.
"""
from __future__ import annotations

import faulthandler
import importlib.util
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from ._git_template import copy_repo, template_repo
from coordinator_core.testing import git_setup

pytestmark = [pytest.mark.complete, pytest.mark.spawns_process, pytest.mark.cadence]

_BIN_DIR = Path(__file__).resolve().parents[1]
_CHAIN_FILES = (
    "coordinator/bin/publish.py",
    "coordinator/bin/percolate-gate.py",
    "coordinator/bin/percolate-push.py",
    "coordinator/bin/percolate-parse-dryrun.py",
    "coordinator/bin/publish-allowlist-generate.py",
)
_ENTRY = "coordinator/bin/percolate-round.py"
_LOADER = "coordinator/bin/lib/pinned_source.py"


def _git(repo: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", "-c", "core.autocrlf=false", *args],
        check=True, capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.strip()


@pytest.fixture()
def rnd(monkeypatch):
    monkeypatch.delitem(sys.modules, "pinned_source", raising=False)
    spec = importlib.util.spec_from_file_location("percolate_round_pinned_chain", _BIN_DIR / "percolate-round.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    yield module
    loaded = sys.modules.pop("pinned_source", None)
    if loaded is not None:
        loaded.deactivate()


@pytest.fixture(autouse=True)
def _managed_temp_under_tmp_path(tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "tmp"))
    (tmp_path / "tmp").mkdir()


def _build(root: Path) -> None:
    for rel in _CHAIN_FILES:
        f = root / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(f"PINNED = {rel!r}\n", encoding="utf-8")
    (root / _ENTRY).write_bytes((_BIN_DIR / "percolate-round.py").read_bytes())
    (root / "README.md").write_text("doc\n")
    _git(root, "init", "-q")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "before the loader")
    for rel in (_LOADER, "coordinator_core/temp_layout.py"):
        f = root / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes((_BIN_DIR.parents[1] / rel).read_bytes())
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "loader")


@pytest.fixture(scope="session")
def chain_template(tmp_path_factory):
    return template_repo(tmp_path_factory, "percolate-chain-pin:pinned-source", _build)


@pytest.fixture(scope="session")
def head_sha(chain_template):
    return _git(chain_template, "rev-parse", "HEAD")


@pytest.fixture()
def repo(tmp_path, chain_template):
    return copy_repo(chain_template, tmp_path / "repo")


@pytest.fixture()
def delegations(rnd, repo, monkeypatch):
    """`main()` rooted at `repo`, with the pinned entry run replaced by a recorder of
    (pinned sha, entry, argv, the chain files as read under the pin)."""
    monkeypatch.setattr(rnd, "_REPO_ROOT", repo)
    loader = rnd._load_pinned_source(repo, "HEAD")
    seen: list = []

    def record(root, sha, entry_rel, argv):
        texts = {rel: (repo / rel).read_text(encoding="utf-8") for rel in _CHAIN_FILES}
        seen.append((sha, entry_rel, list(argv), texts))
        return 7

    monkeypatch.setattr(loader, "run_entry", record)
    return seen


def _main(rnd, argv):
    try:
        return rnd.main(argv)
    finally:
        faulthandler.cancel_dump_traceback_later()


@pytest.mark.parametrize("rel", _CHAIN_FILES)
def test_dirty_chain_file_reads_as_head_and_no_copy_is_written(rnd, repo, head_sha, delegations, rel):
    (repo / rel).write_text("PINNED = 'dirty'\n")
    assert _main(rnd, ["alpha", "--no-publish"]) == 7
    sha, entry_rel, argv, texts = delegations[0]
    assert sha == head_sha
    assert entry_rel == _ENTRY and argv == ["percolate-round.py", "alpha", "--no-publish"]
    assert texts[rel] == f"PINNED = {rel!r}\n"
    assert (repo / rel).read_text() == "PINNED = 'dirty'\n"
    assert not (Path(tempfile.gettempdir()) / "agent-klabauter-commit-clone").exists()


def test_source_ref_names_the_commit_the_round_is_pinned_at(rnd, repo, head_sha, delegations):
    (repo / "README.md").write_text("later\n")
    _git(repo, "commit", "-qam", "later")
    assert _main(rnd, ["alpha", "--source-ref", head_sha]) == 7
    assert delegations[0][0] == head_sha


def test_a_commit_without_the_loader_runs_heads_code_and_keeps_its_ref(rnd, repo, head_sha, delegations, capsys):
    old = _git(repo, "rev-parse", "HEAD~1")
    assert _main(rnd, ["alpha", "--source-ref", old]) == 7
    sha, _entry, argv, _texts = delegations[0]
    assert sha == head_sha
    assert argv[-2:] == ["--source-ref", old]
    assert "publisher code comes from HEAD" in capsys.readouterr().err


def test_a_ref_this_repo_lacks_refuses_rather_than_falling_back_to_head(rnd, repo, delegations, capsys):
    assert _main(rnd, ["alpha", "--source-ref", "no-such-branch"]) == rnd._EXIT_FAIL
    err = capsys.readouterr().err
    assert "is not a commit in this checkout" in err and "nothing staged" in err
    assert delegations == []


def test_a_loader_failure_refuses_before_any_step_and_runs_no_live_tree_code(
    rnd, repo, delegations, monkeypatch, capsys
):
    def boom(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(sys.modules["pinned_source"], "activate", boom)
    monkeypatch.setattr(rnd, "_bootstrap_engine", lambda: pytest.fail("a step ran after a refusal"))
    monkeypatch.setattr(rnd, "_cmd_round", lambda args: pytest.fail("live-tree round ran after a refusal"))
    assert _main(rnd, ["alpha"]) == rnd._EXIT_FAIL
    err = capsys.readouterr().err
    assert "nothing staged" in err and "disk full" in err
    assert delegations == []


def test_a_pinned_run_does_not_delegate_again(rnd, repo, head_sha, delegations, monkeypatch):
    ran: list = []
    monkeypatch.setattr(rnd, "_bootstrap_engine", lambda: ran.append("bootstrap"))
    monkeypatch.setattr(rnd, "_cmd_round", lambda args: ran.append("round") or 0)
    sys.modules["pinned_source"].activate(repo, head_sha)
    assert rnd._live_repo_root() == repo
    assert _main(rnd, ["alpha"]) == 0
    assert ran == ["bootstrap", "round"] and delegations == []


def test_a_pinned_run_refuses_a_source_ref_its_code_does_not_match(rnd, repo, head_sha, delegations, monkeypatch, capsys):
    (repo / "README.md").write_text("later\n")
    _git(repo, "commit", "-qam", "later")
    later = _git(repo, "rev-parse", "HEAD")
    monkeypatch.setattr(rnd, "_cmd_round", lambda args: pytest.fail("round ran on mismatched code"))
    sys.modules["pinned_source"].activate(repo, head_sha)
    assert _main(rnd, ["alpha", "--source-ref", later]) == rnd._EXIT_FAIL
    assert "does not match --source-ref" in capsys.readouterr().err
