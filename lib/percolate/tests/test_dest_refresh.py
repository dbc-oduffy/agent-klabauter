
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from coordinator_core.git.run import GitResult, LOCAL_PLUMBING_BUDGET_SECS  # noqa: E402
from coordinator_core.testing import git_setup
from percolate import dest_refresh  # noqa: E402
from percolate.dest_refresh import (  # noqa: E402
    default_remote_branch,
    fast_forward_consumer,
    fast_forward_dest,
    fetch_dest_upstream,
    reconcile_dest_before_push,
    refresh_dest_from_origin,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_NO_CONSOLE = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}


def _git(root: Path, *args: str) -> str:
    proc = git_setup.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        text=True,
        check=True,
        **_NO_CONSOLE,
    )
    return proc.stdout.strip()


def _commit(root: Path, name: str) -> None:
    (root / name).write_text(name, encoding="utf-8")
    _git(root, "add", name)
    _git(root, "commit", "-m", name)


@pytest.fixture()
def origin_and_clone(tmp_path: Path) -> tuple[Path, Path]:
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-b", "main")
    _git(origin, "config", "user.email", "t@example.invalid")
    _git(origin, "config", "user.name", "t")
    _commit(origin, "seed")
    _git(origin, "checkout", "-b", "candidate")
    _commit(origin, "candidate-seed")

    clone = tmp_path / "clone"
    _git(tmp_path, "clone", "--branch", "candidate", str(origin), str(clone))
    _git(clone, "config", "user.email", "t@example.invalid")
    _git(clone, "config", "user.name", "t")
    _git(clone, "branch", "main", "origin/main")
    _git(origin, "checkout", "-b", "parked")
    return origin, clone


def _capture():
    import io

    return io.StringIO(), io.StringIO()


def test_level_clone_passes_and_reports_level(origin_and_clone) -> None:
    clone = origin_and_clone[1]
    out, err = _capture()
    result = refresh_dest_from_origin(clone, out=out, err=err)
    assert result.ok
    assert result.branch == "candidate"
    assert result.behind == 0
    assert result.fast_forwarded is False
    assert "already level" in out.getvalue()


@pytest.mark.parametrize("timeouts", [0, 1, 2], ids=["missing-ref", "transient", "persistent"])
def test_landing_tip_retries_a_timeout_once(origin_and_clone, monkeypatch, timeouts) -> None:
    _, clone = origin_and_clone
    head = _git(clone, "rev-parse", "HEAD")
    real_git = dest_refresh._git
    attempts = 0

    def timeout_revision(repo_root, args, *, remote=False):
        nonlocal attempts
        if args == ["rev-parse", "--verify", "--quiet", "HEAD^{commit}"]:
            attempts += 1
            if timeouts == 0:
                return GitResult(1, "", "", False)
            if attempts <= timeouts:
                return GitResult(-1, "", "", True)
        return real_git(repo_root, args, remote=remote)

    monkeypatch.setattr(dest_refresh, "_git", timeout_revision)
    out, err = _capture()
    result = refresh_dest_from_origin(clone, out=out, err=err)

    assert attempts == (2 if timeouts else 1)
    if timeouts == 0:
        assert not result.ok
        assert "could not resolve" in result.reason
        assert "timed out" not in result.reason
    elif timeouts == 1:
        assert result.ok, result.reason
        assert result.landing_tip == result.refresh_head == head
    else:
        assert not result.ok
        assert "landing tip HEAD timed out" in result.reason
        assert f"{LOCAL_PLUMBING_BUDGET_SECS:g}s" in result.reason


def test_behind_clone_is_fast_forwarded_to_the_landing_branch(origin_and_clone) -> None:
    origin, clone = origin_and_clone
    _git(origin, "checkout", "candidate")
    _commit(origin, "peer-landed")
    _git(origin, "checkout", "parked")

    before = _git(clone, "rev-parse", "HEAD")
    out, err = _capture()
    result = refresh_dest_from_origin(clone, out=out, err=err)

    assert result.ok
    assert result.fast_forwarded is True
    assert result.behind == 1
    assert _git(clone, "rev-parse", "HEAD") != before
    assert (clone / "peer-landed").exists()


def test_main_is_fast_forwarded_even_though_candidate_is_checked_out(origin_and_clone) -> None:
    origin, clone = origin_and_clone
    _git(origin, "checkout", "main")
    _commit(origin, "main-moved")
    _git(origin, "checkout", "parked")

    out, err = _capture()
    result = refresh_dest_from_origin(clone, out=out, err=err)

    assert result.ok
    assert result.warnings == ()
    assert _git(clone, "rev-parse", "main") == _git(clone, "rev-parse", "origin/main")


def test_diverged_landing_branch_is_refused_not_reconciled(origin_and_clone) -> None:
    origin, clone = origin_and_clone
    _git(origin, "checkout", "candidate")
    _commit(origin, "peer-landed")
    _git(origin, "checkout", "parked")
    _commit(clone, "local-only")

    before = _git(clone, "rev-parse", "HEAD")
    out, err = _capture()
    result = refresh_dest_from_origin(clone, out=out, err=err)

    assert not result.ok
    assert "diverged" in result.reason
    assert _git(clone, "rev-parse", "HEAD") == before
    assert (clone / "local-only").exists()


def _source_with(tmp_path: Path, merged: bool) -> "tuple[Path, str]":
    """A source repo holding a peer's commit; `merged` puts it in HEAD's history."""
    src = tmp_path / "source"
    src.mkdir()
    _git(src, "init", "-b", "main")
    _git(src, "config", "user.email", "t@example.invalid")
    _git(src, "config", "user.name", "t")
    _commit(src, "base")
    _git(src, "checkout", "-b", "peer")
    _commit(src, "peer-work")
    peer = _git(src, "rev-parse", "HEAD")
    _git(src, "checkout", "main")
    if merged:
        _git(src, "merge", "--no-edit", "peer")
    return src, peer


def _publish_message(peer: str, *, shipped_head: "Optional[str]" = None) -> str:
    """A round-written peer publish: subject stamp plus round and source-head trailers."""
    from coordinator_core.git.git_state import format_publish_trailers

    return "percolate publish [source-head {0}]".format(peer[:12]) + format_publish_trailers(
        round_id="r1", source_head=peer, signature=None, shipped_head=shipped_head
    )


def _diverge_by_peer_publish(origin: Path, clone: Path, subject: str) -> None:
    _git(origin, "checkout", "candidate")
    (origin / "published").write_text("peer bytes", encoding="utf-8")
    _git(origin, "add", "published")
    _git(origin, "commit", "-m", subject)
    _git(origin, "checkout", "parked")
    (clone / "published").write_text("our bytes", encoding="utf-8")
    _git(clone, "add", "published")
    _git(clone, "commit", "-m", "our publish")


def test_divergence_by_a_subsumed_peer_publish_is_reconciled(origin_and_clone, tmp_path: Path) -> None:
    origin, clone = origin_and_clone
    src, peer = _source_with(tmp_path, merged=True)
    _diverge_by_peer_publish(origin, clone, _publish_message(peer))

    out, err = _capture()
    result = refresh_dest_from_origin(clone, out=out, err=err, source_root=src)

    assert result.ok
    assert _git(clone, "rev-list", "--count", "HEAD..origin/candidate") == "0"
    assert (clone / "published").read_text(encoding="utf-8") == "our bytes"


def test_divergence_by_a_peer_publish_the_source_lacks_is_refused(origin_and_clone, tmp_path: Path) -> None:
    origin, clone = origin_and_clone
    src, peer = _source_with(tmp_path, merged=False)
    _diverge_by_peer_publish(origin, clone, _publish_message(peer))

    before = _git(clone, "rev-parse", "HEAD")
    out, err = _capture()
    result = refresh_dest_from_origin(clone, out=out, err=err, source_root=src)

    assert not result.ok
    assert "diverged" in result.reason
    assert _git(clone, "rev-parse", "HEAD") == before


def test_subsumption_is_judged_against_the_pinned_source_ref_not_head(origin_and_clone, tmp_path: Path) -> None:
    origin, clone = origin_and_clone
    src, peer = _source_with(tmp_path, merged=False)
    _git(src, "checkout", "-b", "pin")
    _git(src, "merge", "--no-edit", "peer")
    pin = _git(src, "rev-parse", "HEAD")
    _git(src, "checkout", "main")
    _diverge_by_peer_publish(origin, clone, _publish_message(peer))

    out, err = _capture()
    assert not refresh_dest_from_origin(clone, out=out, err=err, source_root=src).ok
    result = refresh_dest_from_origin(clone, out=out, err=err, source_root=src, source_ref=pin)

    assert result.ok
    assert _git(clone, "rev-list", "--count", "HEAD..origin/candidate") == "0"


def test_divergence_by_an_unstamped_commit_is_refused(origin_and_clone, tmp_path: Path) -> None:
    origin, clone = origin_and_clone
    src, _ = _source_with(tmp_path, merged=True)
    _diverge_by_peer_publish(origin, clone, "hand edit")

    out, err = _capture()
    result = refresh_dest_from_origin(clone, out=out, err=err, source_root=src)

    assert not result.ok
    assert "diverged" in result.reason


def _peer_publish_on_origin(origin: Path, subject: str) -> None:
    _git(origin, "checkout", "candidate")
    (origin / "published").write_text("peer bytes", encoding="utf-8")
    _git(origin, "add", "published")
    _git(origin, "commit", "-m", subject)
    _git(origin, "checkout", "parked")


def test_fast_forward_over_a_peer_publish_the_source_lacks_is_refused(origin_and_clone, tmp_path: Path) -> None:
    # Live 2026-10-10: two boxes each fast-forwarded over the other's publish and reverted it.
    origin, clone = origin_and_clone
    src, peer = _source_with(tmp_path, merged=False)
    _peer_publish_on_origin(origin, _publish_message(peer))

    before = _git(clone, "rev-parse", "HEAD")
    out, err = _capture()
    result = refresh_dest_from_origin(clone, out=out, err=err, source_root=src)

    assert not result.ok
    assert peer[:12] in result.reason
    assert _git(clone, "rev-parse", "HEAD") == before


def test_fast_forward_contains_check_probes_the_source_ref_not_head(origin_and_clone, tmp_path: Path) -> None:
    origin, clone = origin_and_clone
    src, peer = _source_with(tmp_path, merged=False)
    _git(src, "checkout", "-b", "pin")
    _git(src, "merge", "--no-edit", "peer")
    pin = _git(src, "rev-parse", "HEAD")
    _git(src, "checkout", "main")
    _peer_publish_on_origin(origin, _publish_message(peer))

    out, err = _capture()
    refused = refresh_dest_from_origin(clone, out=out, err=err, source_root=src)
    assert not refused.ok
    assert "HEAD" in refused.reason and "--source-ref" in refused.reason

    refused_ref = refresh_dest_from_origin(
        clone, out=out, err=err, source_root=src, source_ref="main"
    )
    assert not refused_ref.ok
    assert "main" in refused_ref.reason

    result = refresh_dest_from_origin(clone, out=out, err=err, source_root=src, source_ref=pin)
    assert result.ok
    assert _git(clone, "rev-list", "--count", "HEAD..origin/candidate") == "0"


def test_fast_forward_over_a_peer_publish_the_source_contains_proceeds(origin_and_clone, tmp_path: Path) -> None:
    origin, clone = origin_and_clone
    src, peer = _source_with(tmp_path, merged=True)
    _peer_publish_on_origin(origin, _publish_message(peer))

    out, err = _capture()
    result = refresh_dest_from_origin(clone, out=out, err=err, source_root=src)

    assert result.ok and result.fast_forwarded


def test_fast_forward_judges_the_shipped_head_not_the_lagging_carried_head(origin_and_clone, tmp_path: Path) -> None:
    origin, clone = origin_and_clone
    src, peer = _source_with(tmp_path, merged=False)
    base = _git(src, "rev-parse", "main")
    _peer_publish_on_origin(origin, _publish_message(base, shipped_head=peer))

    out, err = _capture()
    result = refresh_dest_from_origin(clone, out=out, err=err, source_root=src)

    assert not result.ok
    assert peer[:12] in result.reason


def test_divergence_by_a_subject_only_stamp_is_not_subsumed(origin_and_clone, tmp_path: Path) -> None:
    origin, clone = origin_and_clone
    src, peer = _source_with(tmp_path, merged=True)
    _diverge_by_peer_publish(origin, clone, "percolate publish [source-head {0}]".format(peer[:12]))

    out, err = _capture()
    result = refresh_dest_from_origin(clone, out=out, err=err, source_root=src)

    assert not result.ok
    assert "diverged" in result.reason


def test_ahead_only_clone_passes(origin_and_clone) -> None:
    clone = origin_and_clone[1]
    _commit(clone, "unpushed-round")

    out, err = _capture()
    result = refresh_dest_from_origin(clone, out=out, err=err)

    assert result.ok
    assert result.ahead == 1
    assert result.behind == 0


def test_untracked_landing_branch_is_measured_against_the_remote_default(origin_and_clone) -> None:
    """A fresh branch with no upstream PROCEEDS, measured against origin's
    default branch.

    This asserts the reversal of an earlier refusal, deliberately: a fresh clone
    on a new local branch is the ordinary cloud shape, and refusing it made the
    normal case the broken one. Nothing this module protects is given up -- the
    branch is still measured against the tip a peer would have landed on, it is
    still fast-forwarded when behind, and it is still refused when it has
    diverged (below).
    """
    clone = origin_and_clone[1]
    _git(clone, "checkout", "-b", "no-upstream")

    out, err = _capture()
    result = refresh_dest_from_origin(clone, out=out, err=err)

    assert result.ok
    assert result.branch == "no-upstream"
    assert result.upstream in ("origin/main", "origin/candidate")
    assert "no upstream; measuring against" in out.getvalue()


def test_untracked_branch_behind_the_default_is_fast_forwarded(origin_and_clone) -> None:
    origin, clone = origin_and_clone
    _git(clone, "checkout", "-b", "no-upstream")
    base = default_remote_branch(clone)
    assert base is not None
    _git(origin, "checkout", base.split("/", 1)[1])
    _commit(origin, "peer-on-default")
    _git(origin, "checkout", "parked")

    out, err = _capture()
    result = refresh_dest_from_origin(clone, out=out, err=err)

    assert result.ok, result.reason
    assert result.fast_forwarded is True
    assert (clone / "peer-on-default").exists()


def test_untracked_branch_with_no_remote_branch_at_all_is_refused_with_the_fix(tmp_path: Path) -> None:
    solo = tmp_path / "solo"
    solo.mkdir()
    _git(solo, "init", "-b", "work")
    _git(solo, "config", "user.email", "t@example.invalid")
    _git(solo, "config", "user.name", "t")
    _commit(solo, "seed")

    out, err = _capture()
    result = refresh_dest_from_origin(solo, out=out, err=err)

    assert not result.ok
    assert "no remote default branch" in result.reason
    assert "remote set-head origin --auto" in result.reason


def test_detached_head_is_refused_with_its_own_reason(origin_and_clone) -> None:
    clone = origin_and_clone[1]
    _git(clone, "checkout", "--detach", "HEAD")

    out, err = _capture()
    result = refresh_dest_from_origin(clone, out=out, err=err)

    assert not result.ok
    assert "detached HEAD" in result.reason


def test_unreachable_origin_is_refused_rather_than_skipped(origin_and_clone, tmp_path: Path) -> None:
    clone = origin_and_clone[1]
    _git(clone, "remote", "set-url", "origin", str(tmp_path / "does-not-exist"))

    out, err = _capture()
    result = refresh_dest_from_origin(clone, out=out, err=err)

    assert not result.ok
    assert "could not fetch origin" in result.reason


def test_diverged_local_main_warns_but_does_not_block(origin_and_clone) -> None:
    origin, clone = origin_and_clone
    _git(origin, "checkout", "main")
    _commit(origin, "main-moved")
    _git(origin, "checkout", "parked")

    _git(clone, "checkout", "main")
    _commit(clone, "local-main-only")
    _git(clone, "checkout", "candidate")

    out, err = _capture()
    result = refresh_dest_from_origin(clone, out=out, err=err)

    assert result.ok
    assert len(result.warnings) == 1
    assert "could not be fast-forwarded to origin/main" in result.warnings[0]
    assert "WARNING" in err.getvalue()


def _worktree_state(clone: Path) -> "tuple[str, str, str]":
    return (
        _git(clone, "rev-parse", "HEAD"),
        _git(clone, "rev-parse", "main"),
        _git(clone, "status", "--porcelain"),
    )


def test_fetch_when_behind_writes_nothing_and_records_the_upstream_tip_as_landing_tip(origin_and_clone) -> None:
    origin, clone = origin_and_clone
    _git(origin, "checkout", "candidate")
    _commit(origin, "peer-landed")
    _git(origin, "checkout", "main")
    _commit(origin, "main-moved")
    _git(origin, "checkout", "parked")
    before = _worktree_state(clone)

    out, err = _capture()
    fetched = fetch_dest_upstream(clone, out=out, err=err)

    assert fetched.ok and fetched.behind == 1 and fetched.fast_forwarded is False
    assert fetched.landing_tip == _git(clone, "rev-parse", "origin/candidate")
    assert _worktree_state(clone) == before
    assert not (clone / "peer-landed").exists()

    done = fast_forward_dest(fetched, out=out, err=err)
    assert done.ok and done.fast_forwarded is True
    assert _git(clone, "rev-parse", "HEAD") == fetched.landing_tip
    assert _git(clone, "rev-parse", "main") == _git(clone, "rev-parse", "origin/main")


def test_fetch_level_and_ahead_land_on_the_current_head(origin_and_clone) -> None:
    _origin, clone = origin_and_clone
    out, err = _capture()
    level = fetch_dest_upstream(clone, out=out, err=err)
    assert level.ok and level.landing_tip == _git(clone, "rev-parse", "HEAD")

    _commit(clone, "local-only")
    ahead = fetch_dest_upstream(clone, out=out, err=err)
    assert ahead.ok and ahead.ahead == 1
    assert ahead.landing_tip == _git(clone, "rev-parse", "HEAD")


def test_fetch_refuses_divergence_and_unreachable_origin_without_writing(origin_and_clone, tmp_path: Path) -> None:
    origin, clone = origin_and_clone
    _git(origin, "checkout", "candidate")
    _commit(origin, "peer-landed")
    _git(origin, "checkout", "parked")
    _commit(clone, "local-only")
    before = _worktree_state(clone)

    out, err = _capture()
    diverged = fetch_dest_upstream(clone, out=out, err=err)
    assert not diverged.ok and "diverged" in diverged.reason
    assert fast_forward_dest(diverged, out=out, err=err) is diverged
    assert _worktree_state(clone) == before

    _git(clone, "remote", "set-url", "origin", str(tmp_path / "nowhere"))
    unreachable = fetch_dest_upstream(clone, out=out, err=err)
    assert not unreachable.ok and "could not fetch origin" in unreachable.reason
    assert _worktree_state(clone) == before


def test_fetch_subsumed_divergence_defers_the_merge_to_fast_forward_dest(origin_and_clone, tmp_path: Path) -> None:
    origin, clone = origin_and_clone
    src, peer = _source_with(tmp_path, merged=True)
    _diverge_by_peer_publish(origin, clone, _publish_message(peer))
    before = _git(clone, "rev-parse", "HEAD")

    out, err = _capture()
    fetched = fetch_dest_upstream(clone, out=out, err=err, source_root=src)

    assert fetched.ok and fetched.landing_tip == before
    assert _git(clone, "rev-parse", "HEAD") == before
    assert _git(clone, "rev-list", "--count", "HEAD..origin/candidate") == "1"

    done = fast_forward_dest(fetched, out=out, err=err)
    assert done.ok and done.fast_forwarded is True
    assert _git(clone, "rev-list", "--count", "HEAD..origin/candidate") == "0"
    assert _git(clone, "rev-parse", "HEAD") != before


def test_fetch_defers_the_abort_of_an_own_interrupted_peer_merge(origin_and_clone) -> None:
    from percolate.interrupted_op import PEER_MERGE_MARKER

    origin, clone = origin_and_clone
    _git(origin, "checkout", "candidate")
    _commit(origin, "peer-landed")
    _git(origin, "checkout", "parked")
    _git(clone, "fetch", "--no-tags", "origin")
    _git(clone, "merge", "--no-ff", "--no-commit", "-m",
         PEER_MERGE_MARKER + " Merge origin/candidate into candidate", "origin/candidate")
    merge_head = clone / ".git" / "MERGE_HEAD"
    assert merge_head.is_file()

    out, err = _capture()
    fetched = fetch_dest_upstream(clone, out=out, err=err)
    assert fetched.ok and fetched.pending_abort
    assert merge_head.is_file()
    assert "aborted" not in out.getvalue()

    done = fast_forward_dest(fetched, out=out, err=err)
    assert done.ok and not merge_head.exists()
    assert "aborted an interrupted peer-merge" in out.getvalue()


def test_refresh_dest_from_origin_is_fetch_then_fast_forward(origin_and_clone) -> None:
    origin, clone = origin_and_clone
    _git(origin, "checkout", "candidate")
    _commit(origin, "peer-landed")
    _git(origin, "checkout", "parked")

    out, err = _capture()
    composed = refresh_dest_from_origin(clone, out=out, err=err)
    assert composed.ok and composed.fast_forwarded and composed.behind == 1
    assert composed.landing_tip == _git(clone, "rev-parse", "HEAD")


def _peer_lands(origin: Path, name: str) -> None:
    _git(origin, "checkout", "candidate")
    _commit(origin, name)
    _git(origin, "checkout", "parked")


def test_consumer_behind_clean_is_fast_forwarded_and_reports_behind_zero(origin_and_clone) -> None:
    origin, clone = origin_and_clone
    _peer_lands(origin, "peer")
    result = fast_forward_consumer(clone)
    assert result.ok and result.fast_forwarded and result.behind == 0 and not result.dirty
    assert (clone / "peer").exists()


def test_consumer_level_is_a_noop(origin_and_clone) -> None:
    clone = origin_and_clone[1]
    before = _git(clone, "rev-parse", "HEAD")
    result = fast_forward_consumer(clone)
    assert result.ok and not result.fast_forwarded and result.behind == 0
    assert _git(clone, "rev-parse", "HEAD") == before


def test_consumer_dirty_tracked_file_is_never_merged_but_behind_is_reported(origin_and_clone) -> None:
    origin, clone = origin_and_clone
    _peer_lands(origin, "peer")
    (clone / "candidate-seed").write_text("local patch", encoding="utf-8")
    before = _git(clone, "rev-parse", "HEAD")
    result = fast_forward_consumer(clone)
    assert not result.ok and result.dirty and not result.fast_forwarded
    assert result.behind == 1
    assert _git(clone, "rev-parse", "HEAD") == before


def test_consumer_ignored_dirt_alone_is_restored_and_fast_forwarded(origin_and_clone) -> None:
    origin, clone = origin_and_clone
    _peer_lands(origin, "peer")
    (clone / "candidate-seed").write_text("local patch", encoding="utf-8")
    result = fast_forward_consumer(clone, ignore_dirty=("candidate-seed",))
    assert result.ok and result.fast_forwarded and not result.dirty
    assert (clone / "candidate-seed").read_text(encoding="utf-8") == "candidate-seed"


def test_consumer_ignored_dirt_beside_other_dirt_still_refuses(origin_and_clone) -> None:
    origin, clone = origin_and_clone
    _peer_lands(origin, "peer")
    (clone / "candidate-seed").write_text("local patch", encoding="utf-8")
    (clone / "seed").write_text("other patch", encoding="utf-8")
    result = fast_forward_consumer(clone, ignore_dirty=("candidate-seed",))
    assert not result.ok and result.dirty and not result.fast_forwarded
    assert (clone / "candidate-seed").read_text(encoding="utf-8") == "local patch"


def test_consumer_ignored_dirt_level_is_left_alone(origin_and_clone) -> None:
    clone = origin_and_clone[1]
    (clone / "candidate-seed").write_text("local patch", encoding="utf-8")
    result = fast_forward_consumer(clone, ignore_dirty=("candidate-seed",))
    assert result.ok and not result.fast_forwarded
    assert (clone / "candidate-seed").read_text(encoding="utf-8") == "local patch"


def test_consumer_held_handover_leaves_ignored_dirt_untouched(origin_and_clone, monkeypatch: pytest.MonkeyPatch) -> None:
    origin, clone = origin_and_clone
    _peer_lands(origin, "peer")
    (clone / "candidate-seed").write_text("local patch", encoding="utf-8")
    monkeypatch.setattr(dest_refresh, "_handover_held", lambda root: True)
    result = fast_forward_consumer(clone, ignore_dirty=("candidate-seed",))
    assert not result.ok and not result.fast_forwarded and "not merged" in result.reason
    assert (clone / "candidate-seed").read_bytes() == b"local patch"


def test_consumer_failed_ff_after_restore_puts_the_ignored_bytes_back(origin_and_clone, monkeypatch: pytest.MonkeyPatch) -> None:
    origin, clone = origin_and_clone
    _peer_lands(origin, "peer")
    (clone / "candidate-seed").write_text("local patch", encoding="utf-8")
    real = dest_refresh._git

    def failing_merge(repo_root, args, **kw) -> GitResult:
        if args[:1] == ["merge"]:
            return GitResult(1, "", "boom", False)
        return real(repo_root, args, **kw)

    monkeypatch.setattr(dest_refresh, "_handover_held", lambda root: False)
    monkeypatch.setattr(dest_refresh, "_git", failing_merge)
    result = fast_forward_consumer(clone, ignore_dirty=("candidate-seed",))
    assert not result.ok and not result.fast_forwarded
    assert (clone / "candidate-seed").read_bytes() == b"local patch"


def test_consumer_diverged_refuses_and_does_not_move_head(origin_and_clone) -> None:
    origin, clone = origin_and_clone
    _peer_lands(origin, "peer")
    _commit(clone, "local-only")
    before = _git(clone, "rev-parse", "HEAD")
    result = fast_forward_consumer(clone)
    assert not result.ok and result.ahead == 1 and result.behind == 1
    assert "diverged" in result.reason
    assert _git(clone, "rev-parse", "HEAD") == before


def test_consumer_ahead_only_is_ok_and_unmoved(origin_and_clone) -> None:
    clone = origin_and_clone[1]
    _commit(clone, "local-only")
    before = _git(clone, "rev-parse", "HEAD")
    result = fast_forward_consumer(clone)
    assert result.ok and result.ahead == 1 and result.behind == 0 and not result.fast_forwarded
    assert _git(clone, "rev-parse", "HEAD") == before


def test_consumer_detached_head_refuses(origin_and_clone) -> None:
    clone = origin_and_clone[1]
    _git(clone, "checkout", "--detach", "HEAD")
    result = fast_forward_consumer(clone)
    assert not result.ok and "detached HEAD" in result.reason


def test_consumer_unreachable_origin_reports_stale_tracking_counts(origin_and_clone, tmp_path: Path) -> None:
    origin, clone = origin_and_clone
    _commit(clone, "local-only")
    _git(clone, "remote", "set-url", "origin", str(tmp_path / "does-not-exist"))
    result = fast_forward_consumer(clone)
    assert not result.ok and "could not fetch origin" in result.reason
    assert result.ahead == 1 and result.behind == 0


_ORIGIN_URL = "git@example.invalid:team/dest.git"
_AGENT_STDERR = (
    'sign_and_send_pubkey: signing failed for ED25519 "k" from agent: agent refused operation\n'
    "git@example.invalid: Permission denied (publickey).\n"
    "fatal: Could not read from remote repository.\n"
)
_PLAIN_STDERR = "fatal: unable to access 'https://example.invalid/x.git/': Could not resolve host\n"


def _fail_fetches(monkeypatch, stderr: str, *, local_ref: bool = False) -> None:
    real_git = dest_refresh._git

    def _git_double(repo_root, args, *, remote: bool = False) -> GitResult:
        is_origin_fetch = args[:1] == ["fetch"] and "origin" in args and "." not in args
        is_local_fetch = args[:1] == ["fetch"] and "." in args
        if is_local_fetch if local_ref else is_origin_fetch:
            return GitResult(128, "", stderr, False)
        return real_git(repo_root, args, remote=remote)

    monkeypatch.setattr(dest_refresh, "_git", _git_double)


def _origin_fetch_reasons(clone: Path) -> dict:
    out, err = _capture()
    return {
        "fetch_dest_upstream": fetch_dest_upstream(clone, out=out, err=err).reason,
        "fast_forward_consumer": fast_forward_consumer(clone).reason,
        "reconcile_dest_before_push": reconcile_dest_before_push(clone, out=out, err=err).reason,
    }


def test_every_origin_fetch_site_names_stderr_line_url_and_unlock_first_remediation(
    origin_and_clone, monkeypatch: pytest.MonkeyPatch
) -> None:
    clone = origin_and_clone[1]
    _git(clone, "remote", "set-url", "origin", _ORIGIN_URL)
    _fail_fetches(monkeypatch, _AGENT_STDERR)

    for site, reason in _origin_fetch_reasons(clone).items():
        assert "could not fetch origin" in reason, site
        assert "fatal: Could not read from remote repository." in reason, site
        assert _ORIGIN_URL in reason, site
        assert "Unlock or approve your SSH agent" in reason, site
        assert reason.index("Unlock or approve") < reason.index("IdentityFile"), site
        assert "IdentityAgent none" not in reason, site


def test_every_origin_fetch_site_for_a_non_ssh_failure_has_line_and_url_but_no_ssh_remediation(
    origin_and_clone, monkeypatch: pytest.MonkeyPatch
) -> None:
    clone = origin_and_clone[1]
    _git(clone, "remote", "set-url", "origin", _ORIGIN_URL)
    _fail_fetches(monkeypatch, _PLAIN_STDERR)

    for site, reason in _origin_fetch_reasons(clone).items():
        assert "Could not resolve host" in reason, site
        assert _ORIGIN_URL in reason, site
        assert "SSH agent" not in reason, site


def test_local_main_fast_forward_failure_names_stderr_line_and_the_local_remote(
    origin_and_clone, monkeypatch: pytest.MonkeyPatch
) -> None:
    origin, clone = origin_and_clone
    _git(origin, "checkout", "main")
    _commit(origin, "main-moved")
    _git(origin, "checkout", "parked")
    _fail_fetches(monkeypatch, _PLAIN_STDERR, local_ref=True)

    out, err = _capture()
    result = refresh_dest_from_origin(clone, out=out, err=err)

    warning = " ".join(result.warnings)
    assert "could not be fast-forwarded to origin/main" in warning
    assert "Could not resolve host" in warning
    assert "(remote: .)" in warning
    assert "SSH agent" not in warning


@pytest.fixture()
def live_engine(origin_and_clone, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    from coordinator_core.warm import engine_root as er

    origin, clone = origin_and_clone
    stamp = clone / "coordinator_core" / er.ENGINE_STAMP_FILENAME
    stamp.parent.mkdir(parents=True)
    stamp.write_text("sha:abc\n", encoding="utf-8")
    monkeypatch.setenv("COORDINATOR_WARM_RUNTIME_BASE", str(tmp_path / "rt"))
    monkeypatch.setattr(er, "current_engine_clone", lambda: clone)
    return origin, clone


@pytest.fixture()
def roll_hold(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from coordinator_core.warm import engine_roll

    hold = tmp_path / "engine-roll-hold.json"
    monkeypatch.setattr(engine_roll, "hold_path", lambda: hold)
    hold.write_text('{"reason": "waits for the index rebuild"}', encoding="utf-8")
    return hold


@pytest.fixture()
def idle_engine(live_engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """An engine checkout no engine runs from: no breadcrumb, and this interpreter runs elsewhere."""
    from coordinator_core.warm import engine_root as er

    monkeypatch.setattr(er, "current_engine_clone", lambda: tmp_path / "elsewhere")
    return live_engine


def test_a_set_roll_hold_keeps_an_idle_engine_checkout_where_it_is(idle_engine, roll_hold: Path) -> None:
    origin, clone = idle_engine
    _peer_lands(origin, "peer")
    before = _git(clone, "rev-parse", "HEAD")
    held = fast_forward_consumer(clone)
    assert not held.ok and not held.fast_forwarded and not held.deferred_to_roll and held.behind == 1
    assert "hold set: waits for the index rebuild" in held.reason
    assert _git(clone, "rev-parse", "HEAD") == before and not (clone / "peer").exists()
    roll_hold.unlink()
    moved = fast_forward_consumer(clone)
    assert moved.ok and moved.fast_forwarded and (clone / "peer").exists()


def test_a_set_roll_hold_wins_over_a_publish_handover(live_engine, roll_hold: Path) -> None:
    from coordinator_core.warm import breadcrumb

    origin, clone = live_engine
    _peer_lands(origin, "peer")
    with breadcrumb.hold_publish_marker(clone, holder="test"):
        result = fast_forward_consumer(clone, own_hold=True)
    assert not result.ok and "hold set" in result.reason and not (clone / "peer").exists()


def test_an_unreadable_roll_hold_reads_as_set(idle_engine, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.warm import engine_roll

    def unreadable():
        raise RuntimeError("no settings home")

    monkeypatch.setattr(engine_roll, "hold_path", unreadable)
    origin, clone = idle_engine
    _peer_lands(origin, "peer")
    result = fast_forward_consumer(clone)
    assert not result.ok and "no settings home" in result.reason and not (clone / "peer").exists()


def test_a_set_roll_hold_leaves_other_checkouts_free(origin_and_clone, roll_hold: Path) -> None:
    origin, clone = origin_and_clone
    _peer_lands(origin, "peer")
    assert fast_forward_consumer(clone).fast_forwarded


def test_the_publish_refresh_does_not_ask_for_the_roll_hold(idle_engine, roll_hold: Path) -> None:
    origin, clone = idle_engine
    _peer_lands(origin, "peer")
    out, err = _capture()
    moved = fast_forward_dest(fetch_dest_upstream(clone, out=out, err=err), out=out, err=err)
    assert moved.ok and moved.fast_forwarded and (clone / "peer").exists()


def test_live_engine_root_is_not_fast_forwarded(live_engine) -> None:
    origin, clone = live_engine
    _peer_lands(origin, "peer")
    before = _git(clone, "rev-parse", "HEAD")
    result = fast_forward_consumer(clone)
    assert not result.ok and not result.fast_forwarded and result.deferred_to_roll
    assert dest_refresh.DEFERRED_TO_ROLL in result.reason
    assert _git(clone, "rev-parse", "HEAD") == before
    assert not (clone / "peer").exists()


def test_live_engine_root_refusal_precedes_the_ignored_dirt_restore(live_engine) -> None:
    origin, clone = live_engine
    _peer_lands(origin, "peer")
    (clone / "candidate-seed").write_text("local patch", encoding="utf-8")
    result = fast_forward_consumer(clone, ignore_dirty=("candidate-seed",))
    assert not result.ok and dest_refresh.DEFERRED_TO_ROLL in result.reason
    assert (clone / "candidate-seed").read_bytes() == b"local patch"


def test_live_engine_root_moves_inside_the_publish_hold(live_engine) -> None:
    from coordinator_core.warm import breadcrumb

    origin, clone = live_engine
    _peer_lands(origin, "peer")
    with breadcrumb.hold_publish_marker(clone, holder="test"):
        assert dest_refresh.live_engine_refusal(clone) is None
        result = fast_forward_consumer(clone)
    assert result.ok and result.fast_forwarded
    assert (clone / "peer").exists()
    _peer_lands(origin, "peer-2")
    assert dest_refresh.live_engine_refusal(clone) is not None


def test_fast_forward_dest_refuses_a_live_engine_root_without_the_hold(live_engine) -> None:
    from coordinator_core.warm import breadcrumb

    origin, clone = live_engine
    _peer_lands(origin, "peer")
    before = _git(clone, "rev-parse", "HEAD")
    out, err = _capture()
    fetched = fetch_dest_upstream(clone, out=out, err=err)
    refused = fast_forward_dest(fetched, out=out, err=err)
    assert not refused.ok and dest_refresh.DEFERRED_TO_ROLL in refused.reason
    assert _git(clone, "rev-parse", "HEAD") == before
    with breadcrumb.hold_publish_marker(clone, holder="test"):
        moved = fast_forward_dest(fetched, out=out, err=err)
    assert moved.ok and moved.fast_forwarded
    assert (clone / "peer").exists()


def test_a_level_live_engine_root_is_not_refused(live_engine) -> None:
    _, clone = live_engine
    out, err = _capture()
    result = refresh_dest_from_origin(clone, out=out, err=err)
    assert result.ok and not result.fast_forwarded


def test_a_breadcrumb_marks_an_engine_root_live_and_an_unreadable_hold_does_not_lift_it(
    live_engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.warm import breadcrumb, engine_root as er

    _, clone = live_engine
    monkeypatch.setattr(er, "current_engine_clone", lambda: clone / "elsewhere")
    assert dest_refresh.live_engine_refusal(clone) is None
    crumb = breadcrumb.breadcrumb_path(clone)
    crumb.parent.mkdir(parents=True)
    crumb.write_text("not json", encoding="utf-8")
    assert dest_refresh.DEFERRED_TO_ROLL in (dest_refresh.live_engine_refusal(clone) or "")
    monkeypatch.setattr(breadcrumb, "publish_marker_held", lambda svc: (_ for _ in ()).throw(OSError("boom")))
    assert dest_refresh.DEFERRED_TO_ROLL in (dest_refresh.live_engine_refusal(clone) or "")


def test_a_non_engine_root_is_never_refused(origin_and_clone) -> None:
    _, clone = origin_and_clone
    assert dest_refresh.live_engine_refusal(clone) is None


def test_an_unimportable_coordinator_core_fails_closed_as_a_live_engine(live_engine, monkeypatch: pytest.MonkeyPatch) -> None:
    import builtins

    _, clone = live_engine
    real = builtins.__import__

    def deny(name, *a, **k):
        if name.startswith("coordinator_core"):
            raise ImportError(name)
        return real(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", deny)
    reason = dest_refresh.live_engine_refusal(clone) or ""
    assert dest_refresh.DEFERRED_TO_ROLL in reason and "unreadable" in reason
    assert dest_refresh._hold_live(clone) is False


import dataclasses


def test_a_live_engine_with_a_pending_peer_merge_is_refused_before_the_abort(live_engine, monkeypatch: pytest.MonkeyPatch) -> None:
    origin, clone = live_engine
    _peer_lands(origin, "peer")
    out, err = _capture()
    fetched = fetch_dest_upstream(clone, out=out, err=err)
    called = []
    monkeypatch.setattr(dest_refresh, "_abort_own_peer_merge", lambda *a, **k: called.append(1))
    refused = fast_forward_dest(dataclasses.replace(fetched, pending_abort=True), out=out, err=err)
    assert not refused.ok and refused.deferred_to_roll and not called
