"""Replay of run 89812c's own-edits journal for coordinator/bin/unimatrix-send.py (a long file, 23 hunks):
every hunk attributes as the run's own and the settled blob is the worktree blob."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from coordinator_core.git import git_dir, git_objects
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import hunk_provenance as hp
from coordinator_core.ops.dispatch_emit import own_edit_journal, own_hunk_stage

FIXTURES = Path(__file__).parent / "fixtures" / "run_89812c_unimatrix_send"
RUN = "warp-2026-12-11-unimatrix-send-broadcast-box-89812c-20261211T022244-00662a"
PATH = "coordinator/bin/unimatrix-send.py"


def _git(root, *args):
    git_setup.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


@pytest.fixture
def world(tmp_path):
    for args in (("init", "-q"), ("config", "user.email", "t@example.com"), ("config", "user.name", "t"),
                 ("config", "core.autocrlf", "false")):
        _git(tmp_path, *args)
    head = (FIXTURES / "head-unimatrix-send.py.txt").read_bytes()
    (tmp_path / "coordinator" / "bin").mkdir(parents=True)
    (tmp_path / PATH).write_bytes(head)
    _git(tmp_path, "add", PATH)
    _git(tmp_path, "commit", "-q", "-m", "base")
    rdir = tmp_path / "state" / "warp" / RUN
    rdir.mkdir(parents=True)
    shutil.copy2(FIXTURES / own_edit_journal.JOURNAL_FILE, rdir / own_edit_journal.JOURNAL_FILE)
    image, bad = own_edit_journal.replay_path(PATH, head, own_edit_journal.entries(rdir)[PATH], root=tmp_path)
    assert image is not None and not bad
    (tmp_path / PATH).write_bytes(image)
    return tmp_path, head, image


def test_hunks_of_splits_through_the_shared_hunk_ops(world):
    _root, head, image = world
    head_lines, new_lines = head.splitlines(keepends=True), image.splitlines(keepends=True)

    assert len(own_hunk_stage._hunks_of(PATH, head_lines, new_lines)) == len(own_hunk_stage.hunk_ops(head_lines, new_lines))
    assert len(own_hunk_stage.hunk_ops(head_lines, new_lines)) == 23


def test_all_23_hunks_attribute_as_own_and_the_blob_is_the_worktree_blob(world):
    root, _head, image = world

    got = hp.attribute_run_hunks(root, RUN, PATH)

    assert got is not None and "refused" not in got
    assert len(got["own"].split(", ")) == 23
    assert got["unattributable"] == ""
    blob = git_objects.read_object(git_dir.resolve_git_common_dir(root), got["blob"])
    assert blob[1] == image


def test_a_hunk_outside_the_current_difference_still_refuses(world):
    root, head, _image = world
    from coordinator_core.ops.dispatch_emit import co_declared_settle
    from coordinator_core.ops.dispatch_emit.run_hunk_claims import Hunk

    with pytest.raises(own_hunk_stage.OwnHunkRefused):
        co_declared_settle.settled_blob(root, PATH, head, [Hunk(PATH, 1, 1, 1, 1)])


def test_attribute_run_hunks_surfaces_the_refusal_text_not_none(world, monkeypatch):
    from coordinator_core.ops.dispatch_emit import co_declared_settle

    def refuse(*a, **k):
        raise own_hunk_stage.OwnHunkRefused("src: hunk is not a current difference from HEAD")

    monkeypatch.setattr(co_declared_settle, "settled_blob", refuse)
    root, _head, _image = world

    assert hp.attribute_run_hunks(root, RUN, PATH) == {"refused": "src: hunk is not a current difference from HEAD"}
