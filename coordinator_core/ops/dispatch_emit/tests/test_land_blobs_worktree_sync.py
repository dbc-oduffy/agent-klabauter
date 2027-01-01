"""`dispatch.land_blobs` finishes a landing by syncing each landed path into the worktree: a path ends equal to
HEAD or carrying only dirt rebased on HEAD, and a path that cannot be reconciled is reported and left byte-intact.

A peer edit lands in the window between the landing's file read and the sync, so each case writes the worktree
from a wrapper around `land_blobs._publish`, after the real ref move."""

from __future__ import annotations


import pytest

from coordinator_core.ops.dispatch_emit import land_blobs_worktree_sync as wsync
from coordinator_core.testing import git_setup


X = "pkg/shared.py"
RUN = "ask-20261114T100000-aaaaaa"
LINES = 120
OWN = "x_115 = 'OWN'"


def test_sync_plan_pairs_the_head_entry_with_the_staged_entry_and_a_deletion_with_none():
    spine = {"pkg": {"a.py": (0o100644, "a" * 40), "gone.py": (0o100644, "g" * 40)}}
    trees = {"pkg": {"a.py": (0o100644, "b" * 40)}, "": {}}

    plan = wsync.sync_plan(spine, trees, ["pkg/a.py"], ["pkg/gone.py"])

    assert plan == {"pkg/a.py": ((0o100644, "a" * 40), (0o100644, "b" * 40)),
                    "pkg/gone.py": ((0o100644, "g" * 40), None)}


def _draft_repo(tmp_path, status):
    import json
    import subprocess

    from coordinator_core.ops.dispatch_emit.kept_work import blob_sha

    def git(*args, data=None):
        return git_setup.run(["git", *args], cwd=root, input=data, capture_output=True, check=True,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout.decode().strip()

    root = tmp_path / "repo"
    root.mkdir()
    git("init", "-q")
    base, draft, landed = b"x = 0\n", b"x = 1  # draft\n", b"x = 2\n"
    (root / "p.py").write_bytes(draft)
    run_dir = root / "state" / "warp" / "run-a"
    run_dir.mkdir(parents=True)
    (run_dir / "touched-blobs.json").write_text(
        json.dumps({"p.py": {"base": blob_sha(base), "run": blob_sha(draft)}}), encoding="utf-8")
    if status:
        (run_dir / "halted.json").write_text(json.dumps({"status": status}), encoding="utf-8")
    plan = {"p.py": ((0o100644, blob_sha(base)), (0o100644, git("hash-object", "-w", "--stdin", data=landed)))}
    return root, run_dir, plan, draft, landed


@pytest.mark.spawns_process
def test_an_ended_runs_draft_is_replaced_by_the_landed_blob_and_named_in_the_reply(tmp_path):
    root, run_dir, plan, draft, landed = _draft_repo(tmp_path, "superseded")

    reply = wsync.sync(root, plan)

    assert reply["superseded_draft_reclaimed"] == ["p.py"]
    assert "worktree_sync_refused" not in reply
    assert (root / "p.py").read_bytes() == landed
    assert (run_dir / "superseded-drafts" / "p.py").read_bytes() == draft


@pytest.mark.spawns_process
@pytest.mark.parametrize("status", [None, "resumed"])
def test_a_live_or_resumed_runs_draft_is_not_reclaimed(tmp_path, status):
    root, run_dir, plan, draft, _landed = _draft_repo(tmp_path, status)

    reply = wsync.sync(root, plan)

    assert "superseded_draft_reclaimed" not in reply
    assert not (run_dir / "superseded-drafts").exists()
