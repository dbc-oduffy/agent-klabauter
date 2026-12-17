"""dispatch.land_run: a land whose own delta HEAD already holds is a no-op success, not an error."""

from __future__ import annotations

from coordinator_core.ops.dispatch_emit.tests.test_land_run_product import (  # noqa: F401 -- repo is a fixture
    _author,
    _declare,
    _git,
    _land,
    _record_dir,
    repo,
)


def test_a_land_whose_own_delta_head_already_holds_is_already_landed_and_commits_nothing(repo) -> None:
    _author(repo, "src/a.py", "a = 1\n")
    _declare(repo, "src/a.py")
    _record_dir(repo)
    _git(["add", "src/a.py", "state"], repo)
    _git(["commit", "-q", "-m", "own delta already on HEAD"], repo)
    head = _git(["rev-parse", "HEAD"], repo).strip()

    out = _land(repo)

    assert out.get("already_landed") is True, out
    assert out.get("committed") is False, out
    assert not out.get("error") and not out.get("refused"), out
    assert _git(["rev-parse", "HEAD"], repo).strip() == head


def test_a_land_with_an_uncommitted_own_delta_still_commits(repo) -> None:
    _author(repo, "src/a.py", "a = 1\n")
    _declare(repo, "src/a.py")
    _record_dir(repo)
    head = _git(["rev-parse", "HEAD"], repo).strip()

    out = _land(repo)

    assert out["committed"] is True and not out.get("already_landed"), out
    assert _git(["rev-parse", "HEAD~1"], repo).strip() == head
