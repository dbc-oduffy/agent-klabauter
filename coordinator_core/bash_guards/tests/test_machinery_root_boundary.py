"""Sandbox hints follow the machinery paths of the current session."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.bash_guards import bump_foreign_repo_write
from coordinator_core.bash_guards import bump_outside_repo_write
from coordinator_core.session import machinery_paths

pytestmark = [pytest.mark.cadence]

_SESSION_ID = "sess-c3-boundary"


def _old_sandbox_path(git_root: str, session_id: str) -> str:
    return str(Path(git_root) / "state" / "subagent-share" / session_id)


#: No directory of its own: pytest's temporary folder is itself a sanctioned destination.
_ROOT = "/srv/c3-boundary-repo"


@pytest.mark.parametrize(
    "root, allowed", [(machinery_paths.share_dir(_ROOT, _SESSION_ID), True), (_old_sandbox_path(_ROOT, _SESSION_ID), False)]
)
def test_only_the_machinery_root_is_an_allowed_sandbox(root, allowed):
    target = str(Path(root) / "note.txt")
    assert bump_outside_repo_write._target_is_always_allowed(target, _ROOT, _SESSION_ID, env={}) is allowed


def test_bump_outside_repo_write_sandbox_root_resolves_through_machinery_paths(tmp_path):
    git_root = str(tmp_path)

    sandbox = bump_outside_repo_write._sandbox_root(git_root, _SESSION_ID)

    assert sandbox == machinery_paths.share_dir(git_root, _SESSION_ID)
    assert sandbox != _old_sandbox_path(git_root, _SESSION_ID)


def test_bump_foreign_repo_write_sandbox_hint_resolves_through_machinery_paths(tmp_path):
    git_root = str(tmp_path)

    hint = bump_foreign_repo_write._sandbox_root_hint(git_root, _SESSION_ID)

    assert hint == machinery_paths.share_dir(git_root, _SESSION_ID)
    assert hint != _old_sandbox_path(git_root, _SESSION_ID)


def test_sandbox_hints_empty_on_missing_input():
    assert bump_foreign_repo_write._sandbox_root_hint(None, _SESSION_ID) == ""
    assert bump_foreign_repo_write._sandbox_root_hint("/repo", "") == ""
    assert bump_outside_repo_write._sandbox_root(None, _SESSION_ID) == ""
    assert bump_outside_repo_write._sandbox_root("/repo", "") == ""
