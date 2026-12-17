"""A halt-record commit's tree diff carries record paths only: checkpointed product paths kept post-checkpoint
and an unrelated product file already staged in the index never ride into it."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import halted_record_commit as hrc
from coordinator_core.ops.dispatch_emit.tests.test_terminal_commit_halted_record import (  # noqa: F401
    RUN,
    _call,
    _git,
    _write_record,
    repo,
)
from coordinator_core.session import scope

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

SESSION = "11111111-2222-3333-4444-555555555555"
OWN_PRODUCT = ("extra.py", "docs/guide.md")


def _tree_diff(root, sha: str) -> list:
    """Every path the commit changes against its parent: the commit's own tree diff, not the requested pathspec."""
    out = _git(["diff-tree", "--no-commit-id", "--name-only", "-r", "--root", sha], root)
    return [line for line in out.splitlines() if line]


def test_the_commit_tree_diff_is_record_paths_only_with_kept_post_checkpoint_and_a_staged_product_file(repo, monkeypatch):
    _write_record(repo, RUN)
    monkeypatch.setattr(scope, "own_path_claims_in_process", lambda sid, cwd=None: list(OWN_PRODUCT))
    (repo / "extra.py").write_text("y = 1\n", encoding="utf-8")
    (repo / "docs" / "guide.md").write_text("edited by the run\n", encoding="utf-8")
    # An unrelated product file, dirty and already staged by another session.
    (repo / "product.py").write_text("x = 2000\n", encoding="utf-8")
    _git(["add", "product.py"], repo)
    head = _git(["rev-parse", "HEAD"], repo).strip()

    out = _call(repo, session_id=SESSION, doc_paths=list(OWN_PRODUCT))

    assert out["committed"] is True, out
    shas = [out["sha"]] + ([out["process_sha"]] if out.get("process_sha") else [])
    for sha in shas:
        changed = _tree_diff(repo, sha)
        assert changed and all(hrc.is_halt_record_path(p) for p in changed), (sha, changed)
        assert "product.py" not in changed
    assert _git(["rev-parse", f"{shas[-1]}~{len(shas)}"], repo).strip() == head
    # The staged file is still staged, still not committed.
    assert "product.py" in _git(["diff", "--cached", "--name-only"], repo)
    assert _git(["show", "HEAD:product.py"], repo) == "x = 1\n"


def test_a_commit_that_carries_a_product_path_beyond_the_pathspec_is_undone_and_refused_by_name(repo, monkeypatch):
    _write_record(repo, RUN)
    head = _git(["rev-parse", "HEAD"], repo).strip()
    real = hrc._commit_v2_unchecked

    def leaking(worktree_root, repo_root, commit_params):
        reply = real(worktree_root, repo_root, commit_params)
        (worktree_root / "leaked.py").write_text("leaked = 1\n", encoding="utf-8")
        _git(["add", "leaked.py"], worktree_root)
        _git(["commit", "-q", "--amend", "--no-edit"], worktree_root)
        return {**reply, "sha": _git(["rev-parse", "HEAD"], worktree_root).strip()}

    monkeypatch.setattr(hrc, "_commit_v2_unchecked", leaking)

    out = _call(repo, session_id=SESSION)

    assert out["committed"] is False and out["refused"] == hrc.LEAKED_PRODUCT_REFUSAL, out
    assert out["leaked_paths"] == ["leaked.py"] and out["rolled_back"] is True
    assert _git(["rev-parse", "HEAD"], repo).strip() == head


def test_a_clean_record_commit_is_not_refused_by_the_invariant(repo):
    _write_record(repo, RUN)

    out = _call(repo, session_id=SESSION)

    assert out["committed"] is True and "leaked_paths" not in out, out
