"""select_tests finds a mirror-tree, package-qualified test (tests/ops/test_corpus_docs_row_audit.py for ops/corpus/docs_row_audit.py), tracked or untracked."""
from __future__ import annotations

import subprocess

import pytest

from coordinator_core.ops import reverify_scope
from coordinator_core.testing import git_setup
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process]

SRC = "ops/corpus/docs_row_audit.py"
TEST = "tests/ops/test_corpus_docs_row_audit.py"
OTHER_TEST = "tests/ops/test_unrelated_thing.py"


def _git(root, *args):
    return git_setup.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True, capture_output=True, text=True, **no_console_creationflags(),
    ).stdout.strip()


def _put(root, rel, text):
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8", newline="\n")


def _repo(tmp_path, *, test_tracked, test_on_disk=True, test_text="def test_it():\n    assert True\n"):
    """Base commit holds the source (and the test when tracked); head edits the source."""
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "core.autocrlf", "false")
    _put(root, "pyproject.toml", '[tool.pytest.ini_options]\ntestpaths = ["tests"]\n')
    _put(root, SRC, "VALUE = 1\n")
    _put(root, OTHER_TEST, "def test_other():\n    assert True\n")
    if test_on_disk and test_tracked:
        _put(root, TEST, test_text)
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    base = _git(root, "rev-parse", "HEAD")
    _put(root, SRC, "VALUE = 2\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "edit source")
    if test_on_disk and not test_tracked:
        _put(root, TEST, test_text)
    return root, base


def test_a_tracked_mirror_tree_test_named_pkg_stem_is_selected(tmp_path):
    root, base = _repo(tmp_path, test_tracked=True)

    out = reverify_scope.select_tests(root, base)

    assert out["tests"] == [TEST]
    assert out["fully_mapped"] is True


def test_an_untracked_mirror_tree_test_named_pkg_stem_is_selected(tmp_path):
    root, base = _repo(tmp_path, test_tracked=False)

    out = reverify_scope.select_tests(root, base)

    assert out["tests"] == [TEST]
    assert out["fully_mapped"] is True


def test_a_tracked_mirror_tree_test_importing_the_source_is_selected_whatever_its_name(tmp_path):
    root, base = _repo(tmp_path, test_tracked=False, test_on_disk=False)
    _put(root, "tests/ops/test_audit_behaviour.py", "from ops.corpus import docs_row_audit\n\n\ndef test_it():\n    assert docs_row_audit\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "importer")
    base = _git(root, "rev-parse", "HEAD")
    _put(root, SRC, "VALUE = 3\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "edit source again")

    out = reverify_scope.select_tests(root, base)

    assert out["tests"] == ["tests/ops/test_audit_behaviour.py"]


def test_no_candidate_on_disk_selects_nothing_and_is_not_fully_mapped(tmp_path):
    root, base = _repo(tmp_path, test_tracked=False, test_on_disk=False)

    out = reverify_scope.select_tests(root, base)

    assert out["tests"] == []
    assert out["fully_mapped"] is False


def test_a_test_naming_only_the_stem_of_another_package_is_not_selected(tmp_path):
    root, base = _repo(tmp_path, test_tracked=False, test_on_disk=False)
    _put(root, "tests/ops/test_other_docs_row_audit.py", "def test_x():\n    assert True\n")

    out = reverify_scope.select_tests(root, base)

    assert out["tests"] == []
    assert out["fully_mapped"] is False


def test_qualified_stems_are_every_dir_suffix_joined_to_the_stem():
    assert reverify_scope._qualified_stems(SRC) == ["ops_corpus_docs_row_audit", "corpus_docs_row_audit"]
    assert reverify_scope._qualified_stems("top.py") == []
