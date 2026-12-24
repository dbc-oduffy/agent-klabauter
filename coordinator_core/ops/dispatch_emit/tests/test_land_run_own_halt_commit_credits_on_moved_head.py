"""dispatch.land_run credits a run's own product that its own halt commit already put on HEAD, though HEAD
moved past the run's recorded head by that halt commit plus a disjoint peer commit; a foreign byte stays refused."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import land_run
from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker
from coordinator_core.ops.dispatch_emit.tests.test_land_run_product import (  # noqa: F401 -- repo is a fixture
    PLAN,
    REVIEWED,
    SCRIPT,
    _author,
    _git,
    _land,
    _record_dir,
    _write,
    repo,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

PRODUCT = {"nav/a.py": "a = 1\n", "nav/b.py": "b = 2\n"}


def _declare_rows(root, rows) -> None:
    request = CommitRequest(
        chunks=tuple(ChunkCommit(id=cid, title=f"t {cid}", paths=tuple(ps)) for cid, ps in rows), plan_path=PLAN
    )
    _write(root, SCRIPT, "// emitted\n" + render_marker(request) + "\n")


def _moved_head(root) -> str:
    """Own product + record committed together (the halt commit), then a disjoint peer commit on top."""
    for rel, text in PRODUCT.items():
        _author(root, rel, text)
    _declare_rows(root, [("C1", ["nav/a.py"]), ("C2", ["nav/b.py"])])
    record = _record_dir(root)
    _git(["add", *PRODUCT, *record, SCRIPT], root)
    _git(["commit", "-q", "-m", "halt commit carrying the run's own product"], root)
    _write(root, "peer/other.py", "peer = 1\n")
    _git(["add", "peer/other.py"], root)
    _git(["commit", "-q", "-m", "disjoint peer"], root)
    return _git(["rev-parse", "HEAD"], root).strip()


def test_own_product_in_the_halt_commit_credits_on_a_moved_head(repo) -> None:
    head = _moved_head(repo)

    out = _land(repo)

    assert out.get("refused") != "no-credited-chunk-landed", out
    assert not out.get("error"), out
    assert out.get("already_landed") is True, out
    assert out.get("committed") is False, out
    assert _git(["rev-parse", "HEAD"], repo).strip() == head


def test_a_foreign_uncommitted_edit_over_the_halt_committed_bytes_is_not_landed_as_own(repo) -> None:
    head = _moved_head(repo)
    _write(repo, "nav/a.py", "a = 'foreign'\n")

    out = _land(repo)

    assert "nav/a.py" not in _git(["show", "--name-only", "--format=", "HEAD"], repo).split(), out
    assert _git(["show", "HEAD:nav/a.py"], repo) == "a = 1\n"
    assert out.get("committed") is False, out
    assert out.get("refused") == land_run.NO_RECORD_OF_A_WRITE, out
    assert out.get("unlanded_paths") == ["nav/a.py"], out
    assert "dispatch.restore_evicted" in out["unlanded_remedy"], out
    assert _git(["rev-parse", "HEAD"], repo).strip() == head


def test_a_resume_with_no_review_verdicts_still_credits_product_retained_in_its_own_halt_commit(repo) -> None:
    head = _moved_head(repo)

    out = _land(repo, inline_review={**REVIEWED, "wave_reviews": []})

    assert out.get("refused") is None, out
    assert not out.get("error"), out
    assert out.get("already_landed") is True, out
    assert out.get("committed") is False, out
    assert _git(["rev-parse", "HEAD"], repo).strip() == head


def test_the_zero_verdict_resume_still_refuses_a_foreign_edit_over_the_retained_bytes(repo) -> None:
    head = _moved_head(repo)
    _write(repo, "nav/a.py", "a = 'foreign'\n")

    out = _land(repo, inline_review={**REVIEWED, "wave_reviews": []})

    assert out.get("refused") == land_run.NO_RECORD_OF_A_WRITE, out
    assert out.get("unlanded_paths") == ["nav/a.py"], out
    assert "dispatch.restore_evicted" in out["unlanded_remedy"], out
    assert out.get("committed") is False, out
    assert _git(["rev-parse", "HEAD"], repo).strip() == head
