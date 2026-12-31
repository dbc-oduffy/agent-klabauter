"""publish._main runs the publisher from the round's commit in the checkout, never refusing over
uncommitted publisher code and never running it."""
from __future__ import annotations

import importlib.util
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from coordinator_core import run_scratch
from coordinator_core.testing import git_setup

from ._git_template import copy_repo, template_repo

pytestmark = [pytest.mark.complete, pytest.mark.spawns_process, pytest.mark.cadence]

_PUBLISH = Path(__file__).resolve().parents[1] / "publish.py"
_LOADER = "coordinator/bin/lib/pinned_source.py"
_FILES = (
    "coordinator/bin/publish.py",
    "coordinator/bin/lib/helper.py",
    "coordinator/lib/percolate/targets.py",
    "coordinator_core/percolate/engine.py",
)
_STUB = (
    "import sys\n"
    "print('ran-from=' + __file__, file=sys.stderr)\n"
    "print('argv=' + '|'.join(sys.argv[1:]), file=sys.stderr)\n"
    "sys.exit(7)\n"
)


def _git(repo: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True, capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.strip()


@pytest.fixture()
def pub(monkeypatch):
    monkeypatch.delitem(sys.modules, "pinned_source", raising=False)
    spec = importlib.util.spec_from_file_location("publish_dirty_code_under_test", _PUBLISH)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    yield module
    loaded = sys.modules.pop("pinned_source", None)
    if loaded is not None:
        loaded.deactivate()


def _build(root: Path, *, stub: bool) -> None:
    for rel in _FILES:
        f = root / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("x = 1\n")
    _git(root, "init", "-q")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "init")
    if stub:
        (root / "coordinator/bin/publish.py").write_text(_STUB)
        (root / _LOADER).write_bytes((_PUBLISH.parents[2] / _LOADER).read_bytes())
        _git(root, "add", ".")
        _git(root, "commit", "-qm", "stub")


@pytest.fixture(scope="session")
def base_template(tmp_path_factory):
    return template_repo(tmp_path_factory, "publish-dirty:base", lambda p: _build(p, stub=False))


@pytest.fixture(scope="session")
def stub_template(tmp_path_factory):
    return template_repo(tmp_path_factory, "publish-dirty:stub-pinned", lambda p: _build(p, stub=True))


@pytest.fixture(scope="session")
def stub_sha(stub_template):
    return _git(stub_template, "rev-parse", "HEAD")


@pytest.fixture()
def repo(tmp_path, base_template):
    return copy_repo(base_template, tmp_path / "repo")


@pytest.fixture()
def stub_repo(tmp_path, stub_template):
    return copy_repo(stub_template, tmp_path / "repo")


@pytest.fixture()
def isolated_runtime(tmp_path, monkeypatch):
    """The pinned run's scratch under tmp_path."""
    scratch = tmp_path / "tmp"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    monkeypatch.setenv(run_scratch.SCRATCH_PIN_ENV, str(scratch))
    return scratch


def _prep(pub, repo, monkeypatch):
    monkeypatch.setattr(pub, "_REPO_ROOT", repo)
    monkeypatch.setattr(pub, "_BOOTSTRAP_DONE", False)
    monkeypatch.setattr(pub, "_bootstrap_engine", lambda: pytest.fail("reached bootstrap"))


class _Reached(Exception):
    pass


def _stop() -> None:
    raise _Reached


def _ran_from(err: str) -> Path:
    return Path(next(line for line in err.splitlines() if line.startswith("ran-from="))[len("ran-from="):])


@pytest.mark.parametrize("dirty", [True, False])
def test_the_publisher_runs_pinned_from_the_checkout_whether_dirty_or_clean(
    pub, stub_repo, stub_sha, isolated_runtime, monkeypatch, capsys, dirty
):
    if dirty:
        (stub_repo / "coordinator/bin/publish.py").write_text("raise RuntimeError('dirty executed')\n")
    _prep(pub, stub_repo, monkeypatch)
    assert pub._main(["--dry-run"]) == 7
    err = capsys.readouterr().err
    assert "dirty executed" not in err
    assert f"running from checkout pinned at {stub_sha}" in err
    assert _ran_from(err) == stub_repo / "coordinator" / "bin" / "publish.py"
    assert "argv=--dry-run" in err
    assert not list(isolated_runtime.rglob(stub_sha))


def test_an_explicit_commit_is_pinned_with_its_argv(
    pub, stub_repo, stub_sha, isolated_runtime, monkeypatch, capsys
):
    _prep(pub, stub_repo, monkeypatch)
    assert pub._main(["--commit", stub_sha]) == 7
    err = capsys.readouterr().err
    assert f"argv=--commit|{stub_sha}" in err
    assert "refused" not in err


def test_an_unresolvable_explicit_commit_defers_to_the_target_source_check(
    pub, stub_repo, isolated_runtime, monkeypatch, capsys
):
    # A ref agent-klabauter lacks may name a commit of the target's source repo, so the entry gate must not
    # refuse it; `_resolve_target_source_ref` refuses once rows load (pinned in
    # test_percolate_round_named_source_commit.py).
    _prep(pub, stub_repo, monkeypatch)
    assert pub._main(["--commit", "no-such-ref"]) == 7
    assert "argv=--commit|no-such-ref" in capsys.readouterr().err


def test_a_loader_failure_refuses_and_runs_no_working_tree_code(pub, repo, monkeypatch, capsys):
    (repo / "coordinator/bin/publish.py").write_text("raise RuntimeError('dirty executed')\n")
    _prep(pub, repo, monkeypatch)
    assert pub._main(["--dry-run"]) == 1
    err = capsys.readouterr().err
    assert "publish: refused -- pinned source failed" in err
    assert "dirty executed" not in err


def test_a_pinned_process_is_not_pinned_again(pub, stub_repo, stub_sha, isolated_runtime, monkeypatch):
    monkeypatch.setattr(pub, "_REPO_ROOT", stub_repo)
    pub._load_pinned_source(stub_repo, stub_sha).activate(stub_repo, stub_sha)
    monkeypatch.setattr(pub, "_BOOTSTRAP_DONE", False)
    monkeypatch.setattr(pub, "_bootstrap_engine", _stop)
    with pytest.raises(_Reached):
        pub._main([])


def test_the_source_repo_is_the_checkout(pub, repo, monkeypatch):
    monkeypatch.setattr(pub, "_REPO_ROOT", repo)
    assert pub._source_repo() == repo
