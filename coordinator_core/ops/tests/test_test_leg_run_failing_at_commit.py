"""`failing_at_commit`: a red is measured at a commit's bytes over the live worktree, and answers None when it cannot be."""
from __future__ import annotations

import pytest

from coordinator_core.ops import test_leg_run as tlr
from coordinator_core.ops.tests.test_test_leg_run_peer_edit_green import CALLS_DEP, TEST, _git, repo  # noqa: F401

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

NODE = f"{TEST}::test_a"


def _at_head(root, **kwargs):
    return tlr.failing_at_commit(root, [NODE], "HEAD", 60.0, **kwargs)


def _commit_green(root) -> None:
    (root / "dep.py").write_text("value = 1\n", encoding="utf-8")
    _git(root, "commit", "-qam", "green")


def test_a_red_that_needs_a_peers_edit_is_not_red_at_the_commit(repo):  # noqa: F811
    _commit_green(repo)
    (repo / "dep.py").write_text("value = 2\n", encoding="utf-8")
    assert _at_head(repo) == frozenset()
    assert (repo / "dep.py").read_text(encoding="utf-8") == "value = 2\n"


def test_a_red_of_the_commit_itself_stays_red_under_a_peers_green_edit(repo):  # noqa: F811
    (repo / "dep.py").write_text("value = 1\n", encoding="utf-8")
    assert _at_head(repo) == {NODE}


def test_a_test_file_the_commit_does_not_hold_is_not_red_there(repo):  # noqa: F811
    (repo / "test_new.py").write_text("def test_n():\n    assert False\n", encoding="utf-8")
    assert tlr.failing_at_commit(repo, ["test_new.py"], "HEAD", 60.0) == frozenset()


def test_a_commit_that_leaves_out_the_runs_own_edit_answers_nothing(repo):  # noqa: F811
    _commit_green(repo)
    (repo / "dep.py").write_text("value = 2\n", encoding="utf-8")
    assert _at_head(repo, own=["dep.py"]) is None


def test_a_test_that_starts_python_answers_nothing(repo):  # noqa: F811
    _commit_green(repo)
    (repo / TEST).write_text("import subprocess\nimport sys\n\n" + CALLS_DEP
                             + "    subprocess.run([sys.executable, '-c', 'pass'], check=True)\n", encoding="utf-8")
    _git(repo, "commit", "-qam", "child")
    (repo / "dep.py").write_text("value = 2\n", encoding="utf-8")
    assert _at_head(repo) is None


def test_a_file_that_does_not_collect_at_the_commit_answers_nothing(repo):  # noqa: F811
    (repo / "dep.py").write_text("other = 1\n", encoding="utf-8")
    _git(repo, "commit", "-qam", "no value")
    (repo / "dep.py").write_text("value = 1\n", encoding="utf-8")
    assert _at_head(repo) is None
