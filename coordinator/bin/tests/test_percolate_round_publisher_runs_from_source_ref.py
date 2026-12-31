"""A round given --source-ref reads its publisher from that commit, never the checkout HEAD or the
working tree, and refuses (naming both shas) when the checkout does not hold the ref. The pin is
real: a tmp_path repo whose publish.py differs between HEAD and the source ref."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from coordinator_core.git.git_state import format_publish_trailers, parse_publish_trailers
from coordinator_core.testing import git_setup

pytestmark = [pytest.mark.spawns_process, pytest.mark.complete]

_BIN = Path(__file__).resolve().parent.parent
_PUBLISH = "coordinator/bin/publish.py"
_LOADER = "coordinator/bin/lib/pinned_source.py"


@pytest.fixture()
def rnd(monkeypatch):
    monkeypatch.delitem(sys.modules, "pinned_source", raising=False)
    spec = importlib.util.spec_from_file_location("_pr_publisher_from_source_ref", _BIN / "percolate-round.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    yield module
    sys.modules.pop("pinned_source", None)


@pytest.fixture(autouse=True)
def _managed_temp_under_tmp_path(tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "tmp"))
    (tmp_path / "tmp").mkdir()


def _git(repo: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t", "-c", "core.autocrlf=false", *args],
        check=True, capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.strip()


@pytest.fixture()
def checkout(tmp_path):
    """(repo, shipped_sha, head_sha): publish.py reads SHIPPED at the source ref, HEAD-PUBLISHER at HEAD,
    and DIRTY in the working tree."""
    repo = tmp_path / "checkout"
    (repo / "coordinator" / "bin" / "lib").mkdir(parents=True)
    _git(repo, "init", "-q")
    (repo / "coordinator" / "bin" / "percolate-round.py").write_text("# entry\n", encoding="utf-8")
    (repo / _LOADER).write_bytes((_BIN.parents[1] / _LOADER).read_bytes())
    (repo / _PUBLISH).write_text("PUBLISHER = 'SHIPPED'\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "shipped")
    shipped = _git(repo, "rev-parse", "HEAD")
    (repo / _PUBLISH).write_text("PUBLISHER = 'HEAD-PUBLISHER'\n", encoding="utf-8")
    _git(repo, "commit", "-q", "-am", "head")
    head = _git(repo, "rev-parse", "HEAD")
    (repo / _PUBLISH).write_text("PUBLISHER = 'DIRTY'\n", encoding="utf-8")
    return repo, shipped, head


def _delegate(rnd, repo: Path, monkeypatch, source_ref, target=None):
    """Drive `_delegate_to_pinned_source` under a real pin, with the entry run captured: each run
    records (pinned sha, publish.py as read then, the publisher head the round would stamp)."""
    monkeypatch.setattr(rnd, "_REPO_ROOT", repo)
    loader = rnd._load_pinned_source(repo, "HEAD")
    ran: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        loader, "run_entry",
        lambda root, sha, entry, argv: ran.append((sha, (repo / _PUBLISH).read_text(), rnd._publisher_head())) or 0,
    )
    label = target or "mirror"
    return rnd._delegate_to_pinned_source([label], source_ref, label, target, None), ran


def test_publisher_runs_from_the_source_ref_not_head_or_the_working_tree(rnd, checkout, monkeypatch):
    repo, shipped, head = checkout
    rc, ran = _delegate(rnd, repo, monkeypatch, shipped)

    assert rc == 0
    assert ran == [(shipped, "PUBLISHER = 'SHIPPED'\n", shipped)] and shipped != head
    assert (repo / _PUBLISH).read_text() == "PUBLISHER = 'DIRTY'\n"
    assert not (Path(tempfile.gettempdir()) / "agent-klabauter-commit-clone").exists()


def test_publish_trailer_names_the_commit_the_publisher_ran_from(rnd, checkout, monkeypatch):
    repo, shipped, _head = checkout
    _rc, ran = _delegate(rnd, repo, monkeypatch, shipped)

    message = "subject" + format_publish_trailers(
        round_id="r1", source_head=shipped, signature=None, publisher_head=ran[0][2]
    )
    assert parse_publish_trailers(message).publisher_head == shipped


def test_a_live_tree_run_names_no_publisher_head(rnd, checkout, monkeypatch):
    repo, _shipped, _head = checkout
    monkeypatch.setattr(rnd, "_REPO_ROOT", repo)
    assert rnd._publisher_head() == ""


def test_a_source_ref_the_checkout_lacks_refuses_naming_both_shas(rnd, checkout, monkeypatch, capsys):
    repo, _shipped, head = checkout
    missing = "d" * 40
    rc, ran = _delegate(rnd, repo, monkeypatch, missing)

    err = capsys.readouterr().err
    assert rc == rnd._EXIT_FAIL
    assert not ran
    assert missing in err and head in err


def test_no_source_ref_still_runs_from_head(rnd, checkout, monkeypatch):
    repo, _shipped, head = checkout
    _rc, ran = _delegate(rnd, repo, monkeypatch, None)
    assert ran == [(head, "PUBLISHER = 'HEAD-PUBLISHER'\n", head)]


def test_engine_stamp_pins_the_shipped_ref_not_the_checkout_head(tmp_path, monkeypatch):
    """Source-head != shipped-head: the stamp names the last engine commit at the shipped ref."""
    from types import SimpleNamespace

    spec = importlib.util.spec_from_file_location("_pr_publish_stamp_pin", _BIN / "publish.py")
    publish = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = publish
    spec.loader.exec_module(publish)

    repo = tmp_path / "percolate-root"
    (repo / "coordinator_core").mkdir(parents=True)
    _git(repo, "init", "-q")
    (repo / "coordinator_core" / "a.py").write_text("one\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "engine at shipped ref")
    shipped = _git(repo, "rev-parse", "HEAD")
    (repo / "coordinator_core" / "a.py").write_text("two\n", encoding="utf-8")
    _git(repo, "commit", "-q", "-am", "later engine commit")
    head = _git(repo, "rev-parse", "HEAD")
    assert head != shipped

    toplevel = str(Path(_git(repo, "rev-parse", "--show-toplevel")))
    engine = SimpleNamespace(source_dir=repo)

    monkeypatch.setattr(publish, "_SOURCE_REF_PINS", {toplevel: shipped})
    assert publish._round_engine_stamp(engine, {}) == f"sha:{shipped}"

    monkeypatch.setattr(publish, "_SOURCE_REF_PINS", {})
    assert publish._round_engine_stamp(engine, {}) == f"sha:{head}"


@pytest.fixture()
def target_repo(tmp_path):
    """(repo, sha): a second repo whose one commit the checkout does not hold."""
    repo = tmp_path / "target-source"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "f.txt").write_text("target\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "target only")
    return repo, _git(repo, "rev-parse", "HEAD")


def _delegate_target(rnd, repo: Path, source_dir, monkeypatch, source_ref):
    monkeypatch.setattr(rnd, "_bootstrap_engine", lambda: None)
    monkeypatch.setattr(rnd, "_resolve_percolate_root", lambda override: "root")
    monkeypatch.setattr(rnd, "_branch0_gate", lambda target, root, source_ref=None: str(source_dir))
    return _delegate(rnd, repo, monkeypatch, source_ref, "agent-coordinator")


def test_a_ref_held_only_by_the_target_source_repo_runs_the_code_from_checkout_head(
    rnd, checkout, target_repo, monkeypatch
):
    repo, _shipped, head = checkout
    source_dir, target_sha = target_repo
    rc, ran = _delegate_target(rnd, repo, source_dir, monkeypatch, target_sha)

    assert rc == 0
    assert [sha for sha, _, _ in ran] == [head] and head != target_sha


def test_a_ref_absent_from_checkout_and_target_source_repo_refuses_naming_that_repo(
    rnd, checkout, target_repo, monkeypatch, capsys
):
    repo, _shipped, _head = checkout
    source_dir, _target_sha = target_repo
    missing = "d" * 40
    rc, ran = _delegate_target(rnd, repo, source_dir, monkeypatch, missing)

    err = capsys.readouterr().err
    assert rc == rnd._EXIT_FAIL
    assert not ran
    assert missing in err and str(source_dir) in err


def test_a_ref_the_checkout_lacks_still_refuses_when_the_target_source_repo_is_the_checkout(
    rnd, checkout, monkeypatch, capsys
):
    repo, _shipped, _head = checkout
    rc, ran = _delegate_target(rnd, repo, repo, monkeypatch, "d" * 40)

    assert rc == rnd._EXIT_FAIL
    assert not ran
    assert "is not a commit in this checkout" in capsys.readouterr().err
