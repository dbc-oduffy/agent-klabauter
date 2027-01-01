"""The overlay check's missing-module lookup reads the git index per name, never the working tree, and says when it must."""
from __future__ import annotations

import os
import subprocess
import types

import pytest

from coordinator_core.git.run import GitResult
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


def _git(root, *args):
    git_setup.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True, capture_output=True, **no_console_creationflags(),
    )


@pytest.fixture()
def repo(tmp_path):
    root = tmp_path / "repo"
    (root / "deep" / "pkg_dir").mkdir(parents=True)
    (root / "deep" / "pkg_dir" / "x.txt").write_text("", encoding="utf-8")
    (root / "top_mod.py").write_text("", encoding="utf-8")
    (root / "a" / "b").mkdir(parents=True)
    (root / "a" / "b" / "nested_mod.py").write_text("", encoding="utf-8")
    root.joinpath(".gitignore").write_text("ignored_mod.py\n", encoding="utf-8")
    git_setup.run(["git", "init", "-q", str(root)], check=True, **no_console_creationflags())
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "init")
    cov._WHOLE_TREE_READS.clear()
    return root


def _spy(monkeypatch):
    calls: list = []
    real = cov.run_git

    def spy(args, **kw):
        calls.append(list(args))
        return real(args, **kw)

    monkeypatch.setattr(cov, "run_git", spy)
    # trap: not on `os` itself, the clean-up of the test's own folders walks before this is undone.
    fake = types.SimpleNamespace(**{**vars(os), "walk": lambda *a, **k: pytest.fail("os.walk reached by a name lookup")})
    monkeypatch.setattr(cov, "os", fake)
    return calls


def test_a_tracked_name_reads_only_the_index_with_a_pathspec_per_name(repo, monkeypatch):
    calls = _spy(monkeypatch)
    assert cov._carried_names(repo, ["top_mod", "nested_mod", "pkg_dir", "absent_x"]) == {"top_mod", "nested_mod", "pkg_dir"}
    assert len(calls) == 1 and "--cached" in calls[0] and "--others" not in calls[0]
    for name in ("top_mod", "nested_mod", "pkg_dir", "absent_x"):
        assert any(name in spec for spec in calls[0] if spec.startswith(":(glob)"))
    assert cov._WHOLE_TREE_READS == []


def test_an_untracked_name_runs_the_untracked_lookup_and_names_it(repo, monkeypatch):
    (repo / "fresh_mod.py").write_text("", encoding="utf-8")
    calls = _spy(monkeypatch)
    assert cov._carried_names(repo, ["fresh_mod"]) == {"fresh_mod"}
    assert [("--cached" in c, "--others" in c) for c in calls] == [(True, False), (False, True)]
    assert cov._WHOLE_TREE_READS == ["untracked lookup of fresh_mod"]


def test_a_name_in_no_listing_is_missing_and_an_ignored_file_does_not_carry_it(repo):
    (repo / "ignored_mod.py").write_text("", encoding="utf-8")
    out = "ModuleNotFoundError: No module named 'ignored_mod'\n"
    assert cov._missing_dependencies("ERROR t.py - " + out, repo) == ["ignored_mod"]
    assert cov._missing_dependencies("ERROR t.py - ModuleNotFoundError: No module named 'top_mod'\n", repo) == []


@pytest.mark.parametrize("failure", ["raise", "nonzero", "timeout"])
def test_a_git_failure_carries_every_name_so_nothing_is_reported_missing(repo, monkeypatch, failure):
    def fail(args, **kw):
        if failure == "raise":
            raise OSError("no git")
        return GitResult(1 if failure == "nonzero" else -1, "", "", failure == "timeout")

    monkeypatch.setattr(cov, "run_git", fail)
    assert cov._carried_names(repo, ["absent_x", "other_y"]) == {"absent_x", "other_y"}
    assert cov._missing_dependencies("ERROR t.py - ModuleNotFoundError: No module named 'absent_x'\n", repo) == []
