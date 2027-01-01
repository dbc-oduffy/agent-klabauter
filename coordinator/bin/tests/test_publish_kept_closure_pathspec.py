"""coordinator/bin/tests/test_publish_kept_closure_pathspec.py — a subdirectory-rooted row with a
literal allowlist is materialised as its kept closure (tracked inclusions plus version-gate
inputs), never its bare root; an unenumerable allowlist keeps the whole-root entry.

Run: python -m pytest coordinator/bin/tests/test_publish_kept_closure_pathspec.py -q
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.testing.git_template import git_template_session, init_repo_from_template  # noqa: F401
from coordinator_core.testing import git_setup

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

_BIN_DIR = Path(__file__).resolve().parent.parent
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _load_publish_module():
    spec = importlib.util.spec_from_file_location("publish_kept_closure_under_test", _BIN_DIR / "publish.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


publish = _load_publish_module()


@pytest.fixture(autouse=True)
def _clear_caches():
    publish._REQUIRED_PATHSPEC_CACHE.clear()
    publish._MATERIALIZED_REF_CACHE.clear()
    yield
    publish._REQUIRED_PATHSPEC_CACHE.clear()
    publish._MATERIALIZED_REF_CACHE.clear()


def _repo_with_subroot(tmp_path):
    repo = tmp_path / "repo"
    init_repo_from_template(
        repo,
        branch="main",
        config={"user.email": "c1-test@agent-klabauter.test", "user.name": "C1 Test", "commit.gpgsign": "false"},
    )
    files = {
        "pkg/bin/tool.py": "a\n",
        "pkg/docs/readme.md": "b\n",
        "pkg/junk/big.bin": "c\n",
        "pkg/.claude-plugin/marketplace.json": "{}\n",
        "pkg/CHANGELOG.md": "## [1.0.0]\n",
        "pkg/.percolate-ignore": "x\n",
    }
    for rel, body in files.items():
        f = repo / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(body.encode())
    git_setup.run(["git", "-C", str(repo), "add", "-A"], check=True, creationflags=_NO_WINDOW)
    git_setup.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True, creationflags=_NO_WINDOW)
    return repo, publish._git_rev_parse(repo, "HEAD")


def _pathspec(monkeypatch, repo, sha, row):
    publish._bootstrap_engine()
    monkeypatch.setattr(publish, "_REPO_ROOT", repo)
    monkeypatch.setattr(publish, "load_targets", lambda *a, **k: [row])
    monkeypatch.setattr(publish, "_all_inject_srcs_resolved", lambda *a, **k: [])
    return publish._required_pathspec_for_toplevel(repo, sha)


def test_subdirectory_row_names_tracked_inclusions_not_bare_root(tmp_path, monkeypatch):
    repo, sha = _repo_with_subroot(tmp_path)
    row = f"pkg|mirror|{repo / 'pkg'}|{tmp_path / 'dest'}||bin,docs"
    spec = _pathspec(monkeypatch, repo, sha, row)
    assert ":(literal)pkg/bin" in spec
    assert ":(literal)pkg/docs" in spec
    assert ":(literal)pkg" not in spec
    assert ":(literal)pkg/junk" not in spec


def test_version_gate_inputs_and_ignore_file_stay_in_the_closure(tmp_path, monkeypatch):
    repo, sha = _repo_with_subroot(tmp_path)
    row = f"pkg|mirror|{repo / 'pkg'}|{tmp_path / 'dest'}||bin"
    spec = _pathspec(monkeypatch, repo, sha, row)
    assert ":(literal)pkg/.claude-plugin" in spec
    assert ":(literal)pkg/CHANGELOG.md" in spec
    assert ":(literal)pkg/.percolate-ignore" in spec


def test_untracked_inclusion_is_left_out_of_the_closure(tmp_path, monkeypatch):
    repo, sha = _repo_with_subroot(tmp_path)
    row = f"pkg|mirror|{repo / 'pkg'}|{tmp_path / 'dest'}||bin,missing"
    spec = _pathspec(monkeypatch, repo, sha, row)
    assert ":(literal)pkg/bin" in spec
    assert ":(literal)pkg/missing" not in spec


@pytest.mark.parametrize(
    "tail",
    ["", "||*", "||bin|decl=x", "||missing", "||../escape"],
    ids=["no-allowlist", "glob", "source-map", "untracked-only", "escaping"],
)
def test_unenumerable_allowlist_keeps_the_whole_root_entry(tmp_path, monkeypatch, tail):
    repo, sha = _repo_with_subroot(tmp_path)
    row = f"pkg|mirror|{repo / 'pkg'}|{tmp_path / 'dest'}{tail}"
    spec = _pathspec(monkeypatch, repo, sha, row)
    assert ":(literal)pkg" in spec


def test_open_introduced_red_row_dir_stays_in_the_closure(tmp_path, monkeypatch):
    repo, sha = _repo_with_subroot(tmp_path)
    red = repo / "pkg" / publish._INTRODUCED_RED_HOME / "x-introduced-red-abc123.yaml"
    red.parent.mkdir(parents=True)
    red.write_text("introduced_red: true\nstatus: open\n")
    git_setup.run(["git", "-C", str(repo), "add", "-A"], check=True, creationflags=_NO_WINDOW)
    git_setup.run(["git", "-C", str(repo), "commit", "-q", "-m", "red"], check=True, creationflags=_NO_WINDOW)
    sha = publish._git_rev_parse(repo, "HEAD")
    row = f"pkg|mirror|{repo / 'pkg'}|{tmp_path / 'dest'}||bin"
    spec = _pathspec(monkeypatch, repo, sha, row)
    assert f":(literal)pkg/{publish._INTRODUCED_RED_HOME}" in spec
    assert ":(literal)pkg/.claude-plugin" in spec


def test_toplevel_rooted_row_is_not_the_kept_closure_helpers_business(tmp_path):
    publish._bootstrap_engine()
    repo, sha = _repo_with_subroot(tmp_path)
    tracked = publish._tracked_paths_at_sha(repo, sha)
    row = publish.parse_target_row(f"top|mirror|{repo}|{tmp_path / 'dest'}||pkg")
    assert publish._kept_closure_entries(row, repo, repo, tracked) == []


def test_shadow_extracts_only_the_kept_closure(tmp_path, monkeypatch):
    repo, sha = _repo_with_subroot(tmp_path)
    row = f"pkg|mirror|{repo / 'pkg'}|{tmp_path / 'dest'}||bin"
    _pathspec(monkeypatch, repo, sha, row)
    shadow = publish._extract_git_archive(repo, sha)
    try:
        assert (shadow / "pkg/bin/tool.py").is_file()
        assert (shadow / "pkg/.claude-plugin/marketplace.json").is_file()
        assert not (shadow / "pkg/junk").exists()
        assert not (shadow / "pkg/docs").exists()
    finally:
        import shutil

        shutil.rmtree(shadow, ignore_errors=True)


def test_paths_in_pathspec_selects_exact_and_directory_members_only():
    tracked = {"a/b.py", "a/b/c.py", "a/bc.py", "ab/x.py", "top.md", "z/y/w.txt"}
    spec = (":(literal)a/b", ":(literal)top.md", ":(literal)z/")  # a trailing slash is tolerated
    assert publish._paths_in_pathspec(tracked, spec) == ["a/b/c.py", "top.md", "z/y/w.txt"]
    assert publish._paths_in_pathspec(tracked, ()) == sorted(tracked)
