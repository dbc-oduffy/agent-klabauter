"""
coordinator_core.ops.ceremony.tests.test_post_commit_tail

Tests for `coordinator_core/ops/ceremony/post_commit_tail.py`: `run()`'s
origin-stub-close leg (handler injection, soft-fail, skip rendering, unioned
follow-up commit, `delivery_proof` threading), the one "origin_stub_close"
timing span, and the no-`ceremony_lock` invariant. Fakes/monkeypatch stand in
for the git-touching legs except where a real-git fixture is used.

Coverage:
  (d) run_origin_close_failure_does_not_propagate — an injected handler
      exception is soft-failed into the returned `origin_stub_result`, never
      raised past `run()`.
  (e) run_records_origin_stub_close_timing_span_when_timing_supplied.
  (f) run_is_noop_safe_without_timing           — `timing=None` records
      nothing and does not raise.
  (k) module_does_not_import_ceremony_lock       — repo-wide AC9
      reintroduction guard (docs/plans/2026-08-07-excise-the-ceremony-lock.md
      § C7), re-pointed here by C7 from the retired DEC-3 per-module scope:
      no module under `coordinator_core/` or `coordinator/bin/` may import,
      dynamically import, or define/call anything named exactly
      `ceremony_lock` (see `_ceremony_lock_guard.py` for exactly what is and
      is not covered). Not scoped to `post_commit_tail` specifically.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Optional

import pytest

from coordinator_core import ipc
from coordinator_core.testing import git_setup
from coordinator_core.ops.ceremony import post_commit_tail as m
from coordinator_core.ops.ceremony.push import PUSH_MODE_NONE, PUSH_MODE_SYNC, PushOutcome
from ._ceremony_lock_guard import assert_no_ceremony_lock_reintroduction
from .fixtures.push_repo import init_push_repo
from .fixtures.real_git import make_diverged_path, real_git_repo

# Spawns a real external process; runs at cadence gates, not per-commit.
# Spawn ratchet: coordinator_core/tests/test_no_new_spawning_tests.py
pytestmark = [
    pytest.mark.spawns_process,
    pytest.mark.cadence,
]


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


def _committed_content_at_head(repo: Path, rel: str) -> str:
    import subprocess

    from coordinator_core.win_portability import no_console_creationflags

    result = subprocess.run(
        ["git", "show", f"HEAD:{rel}"],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=True,
        **no_console_creationflags(),
    )
    return result.stdout


# ---------------------------------------------------------------------------
# (a) registration
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# (b)-(f) run() composition/sequencing/timing
# ---------------------------------------------------------------------------


class _FakeTiming:
    """Minimal stand-in for `wsc_tail._TailTiming` — records (name, order)
    pairs without any real wall-clock measurement."""

    def __init__(self) -> None:
        self.entered: list[str] = []
        self.exited: list[str] = []

    def measure(self, name: str):
        entered, exited = self.entered, self.exited

        class _Ctx:
            def __enter__(self_inner):
                entered.append(name)
                return None

            def __exit__(self_inner, exc_type, exc, tb):
                exited.append(name)
                return False  # never swallow

        return _Ctx()


def test_run_origin_close_failure_does_not_propagate(monkeypatch, tmp_path):
    async def _boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("simulated handoff.close_origin_stub crash")

    outcome = _run(
        m.run(
            tmp_path,
            tmp_path,
            "sid-1",
            "deadbeef",
            governing_plan_slug="my-plan",
            initial_consumed=[],
            close_origin_stub_handler=_boom,
        )
    )

    assert outcome.origin_stub_result["acted"] == []
    assert any(
        "simulated handoff.close_origin_stub crash" in f
        for f in outcome.origin_stub_result["failed"]
    )


def test_run_origin_close_surfaces_message_when_no_error_key(monkeypatch, tmp_path):
    """`handoff.close_origin_stub`'s own docstring documents TWO non-zero
    reply shapes: a usage error carries `error`, the loud zero-join no-op
    carries `message` only. `_run_origin_stub_close` must prefer `error`,
    fall back to `message`, and only then to a literal "unknown error" —
    reading only `error` silently discarded the op's explanation and
    surfaced a bare "unknown error" for every message-only reply."""

    async def _fake_close_origin_stub(params: dict, repo_root: Path) -> dict:
        return {
            "exit_code": 1,
            "closed": [],
            "skipped": [],
            "pairs_resolved": 0,
            "message": "no (roadmap_id,stub_id) resolvable from state/handoffs/x.md",
        }

    outcome = _run(
        m.run(
            tmp_path,
            tmp_path,
            "sid-1",
            "deadbeef",
            governing_plan_slug="my-plan",
            initial_consumed=[("state/handoffs/x.md", {})],
            close_origin_stub_handler=_fake_close_origin_stub,
        )
    )

    assert outcome.origin_stub_result["acted"] == []
    failed = outcome.origin_stub_result["failed"]
    assert any(
        "no (roadmap_id,stub_id) resolvable from state/handoffs/x.md" in f
        for f in failed
    ), failed
    assert not any("unknown error" in f for f in failed), failed


def test_run_skip_rendering_distinguishes_live_children_from_indeterminate(
    monkeypatch, tmp_path
):
    """`_render_skip_entry` must surface `blocking_children`/`guard_error`
    into the rendered skip string, capped at `_MAX_RENDERED_BLOCKING_CHILDREN`
    with a `(+N more)` suffix — and a skip entry carrying neither new field
    (`no-match`) must render exactly as the bare `roadmap:stub:reason` prefix,
    unchanged."""

    async def _fake_close_origin_stub(params: dict, repo_root: Path) -> dict:
        return {
            "exit_code": 0,
            "closed": [],
            "skipped": [
                {
                    "roadmap_id": "r1",
                    "stub_id": "s1",
                    "reason": "guard-declined-live-children",
                    "blocking_children": [
                        "state/handoffs/a.md",
                        "state/handoffs/b.md",
                        "state/handoffs/c.md",
                        "state/handoffs/d.md",
                    ],
                    "guard_error": None,
                },
                {
                    "roadmap_id": "r2",
                    "stub_id": "s2",
                    "reason": "guard-declined-indeterminate",
                    "blocking_children": [],
                    "guard_error": "unscannable subtree: boom",
                },
                {
                    "roadmap_id": "r3",
                    "stub_id": "s3",
                    "reason": "no-match",
                },
            ],
            "pairs_resolved": 3,
            "message": "closed 0 origin stub(s); skipped 3 of 3 resolved pair(s)",
        }

    outcome = _run(
        m.run(
            tmp_path,
            tmp_path,
            "sid-1",
            "deadbeef",
            governing_plan_slug="my-plan",
            initial_consumed=[("state/handoffs/x.md", {})],
            close_origin_stub_handler=_fake_close_origin_stub,
        )
    )

    skipped = outcome.origin_stub_result["skipped"]
    assert len(skipped) == 3

    live_children_line = skipped[0]
    assert live_children_line.startswith("r1:s1:guard-declined-live-children")
    assert "blocking: state/handoffs/a.md, state/handoffs/b.md, state/handoffs/c.md" in live_children_line
    assert "(+1 more)" in live_children_line
    assert "guard_error" not in live_children_line

    indeterminate_line = skipped[1]
    assert indeterminate_line == "r2:s2:guard-declined-indeterminate guard_error: unscannable subtree: boom"

    no_match_line = skipped[2]
    assert no_match_line == "r3:s3:no-match"


def test_render_skip_entry_exact_boundary_suppresses_suffix_at_cap():
    """exact-boundary case (exactly
    `_MAX_RENDERED_BLOCKING_CHILDREN` == 3 children, cap not exceeded): the
    `if remaining > 0` guard in `_render_skip_entry` must suppress the
    `(+N more)` suffix entirely, not just at `remaining == 1`."""
    entry = {
        "roadmap_id": "r1",
        "stub_id": "s1",
        "reason": "guard-declined-live-children",
        "blocking_children": [
            "state/handoffs/a.md",
            "state/handoffs/b.md",
            "state/handoffs/c.md",
        ],
        "guard_error": None,
    }
    line = m._render_skip_entry(entry)
    assert line == (
        "r1:s1:guard-declined-live-children "
        "blocking: state/handoffs/a.md, state/handoffs/b.md, state/handoffs/c.md"
    )
    assert "more)" not in line


def test_render_skip_entry_large_fan_out_remaining_is_len_minus_cap():
    """Large fan-out (10 children) confirms
    `remaining` is `len(children) - _MAX_RENDERED_BLOCKING_CHILDREN`, not
    off-by-one."""
    children = [f"state/handoffs/{i}.md" for i in range(10)]
    entry = {
        "roadmap_id": "r1",
        "stub_id": "s1",
        "reason": "guard-declined-live-children",
        "blocking_children": children,
        "guard_error": None,
    }
    line = m._render_skip_entry(entry)
    assert "(+7 more)" in line
    shown = ", ".join(children[: m._MAX_RENDERED_BLOCKING_CHILDREN])
    assert (
        line
        == f"r1:s1:guard-declined-live-children blocking: {shown} (+7 more)"
    )


def test_run_multi_baton_two_distinct_origin_stubs_close_in_one_follow_up_commit(
    monkeypatch, tmp_path
):
    """DEC-5 (docs/plans/2026-07-24-multibaton-pickup-and-args-prose.md § C3):
    a session owning two consumed handoffs deriving from two distinct origin
    stubs must close BOTH stubs, but issue exactly ONE follow-up
    `_to_thread_commit_and_push` call over the unioned `closed_paths` — never
    one follow-up commit per handoff, and never silently truncating to the
    first consumed handoff (the pre-DEC-5 `initial_consumed[0]` defect)."""

    handoff_paths_seen: list[str] = []

    async def _fake_close_origin_stub(params: dict, repo_root: Path) -> dict:
        handoff_path = params["handoff_path"]
        handoff_paths_seen.append(handoff_path)
        if handoff_path == "state/handoffs/baton-a.md":
            return {
                "exit_code": 0,
                "closed": [{"stub_path": "state/roadmap-stubs/stub-a.md", "roadmap_id": "r-a", "stub_id": "s-a"}],
                "skipped": [],
            }
        if handoff_path == "state/handoffs/baton-b.md":
            return {
                "exit_code": 0,
                "closed": [{"stub_path": "state/roadmap-stubs/stub-b.md", "roadmap_id": "r-b", "stub_id": "s-b"}],
                "skipped": [],
            }
        raise AssertionError(f"unexpected handoff_path {handoff_path!r}")

    follow_up_calls: list[tuple[Path, list[str], str, str]] = []

    async def _fake_to_thread_commit_and_push(
        worktree_root: Path,
        closed_paths: list[str],
        committed_sha: str,
        push_mode: str,
        sid: Optional[str] = None,
    ) -> tuple[Optional[str], Optional[bool], str, Optional[str]]:
        follow_up_calls.append((worktree_root, list(closed_paths), committed_sha, push_mode))
        return ("followupsha", True, m.PUSH_STATUS_PUSHED, None)

    monkeypatch.setattr(m, "_to_thread_commit_and_push", _fake_to_thread_commit_and_push)

    outcome = _run(
        m.run(
            tmp_path,
            tmp_path,
            "sid-1",
            "deadbeef",
            governing_plan_slug="",
            initial_consumed=[
                ("state/handoffs/baton-a.md", {}),
                ("state/handoffs/baton-b.md", {}),
            ],
            close_origin_stub_handler=_fake_close_origin_stub,
            push_mode="deferred",
        )
    )

    assert handoff_paths_seen == ["state/handoffs/baton-a.md", "state/handoffs/baton-b.md"]
    assert len(follow_up_calls) == 1, "must be exactly one unioned follow-up commit, not one per handoff"
    _worktree_root, closed_paths, committed_sha, push_mode = follow_up_calls[0]
    assert set(closed_paths) == {
        "state/roadmap-stubs/stub-a.md",
        "state/roadmap-stubs/stub-b.md",
    }
    assert committed_sha == "deadbeef"
    assert push_mode == "deferred"
    assert set(outcome.origin_stub_result["acted"]) == {
        "state/roadmap-stubs/stub-a.md",
        "state/roadmap-stubs/stub-b.md",
    }
    assert outcome.origin_stub_result["failed"] == []


def test_run_records_origin_stub_close_timing_span_when_timing_supplied(monkeypatch, tmp_path):
    async def _fake_close_origin_stub(params: dict, repo_root: Path) -> dict:
        return {"exit_code": 0, "closed": [], "skipped": []}

    timing = _FakeTiming()
    _run(
        m.run(
            tmp_path,
            tmp_path,
            "sid-1",
            "deadbeef",
            governing_plan_slug="",
            initial_consumed=[],
            close_origin_stub_handler=_fake_close_origin_stub,
            timing=timing,
        )
    )

    assert timing.entered == ["origin_stub_close"]
    assert timing.exited == ["origin_stub_close"]


def test_run_is_noop_safe_without_timing(monkeypatch, tmp_path):
    async def _fake_close_origin_stub(params: dict, repo_root: Path) -> dict:
        return {"exit_code": 0, "closed": [], "skipped": []}

    # Must not raise with timing=None (the standalone/registry-dispatch shape).
    outcome = _run(
        m.run(
            tmp_path,
            tmp_path,
            "sid-1",
            "deadbeef",
            governing_plan_slug="",
            initial_consumed=[],
            close_origin_stub_handler=_fake_close_origin_stub,
            timing=None,
        )
    )
    assert outcome.origin_stub_result["failed"] == []


# ---------------------------------------------------------------------------
# (g)-(j) standalone JSON-RPC _handler
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# (k) DEC-3 HARD CONSTRAINT — never acquires ceremony_lock
# ---------------------------------------------------------------------------


def test_module_does_not_import_ceremony_lock():
    """Repo-wide AC9 reintroduction guard (re-pointed by C7,
    docs/plans/2026-08-07-excise-the-ceremony-lock.md).

    `ceremony_lock.py` was deleted outright by C7 -- the mutex it implemented
    was killed by PM ruling (repeated shared-worktree wedges) and its
    restoration is separately sized, explicitly out of scope for this plan.
    This is the only executable enforcement of the plan's Anti-scope "do NOT
    reimplement a mutex" -- but it enforces exactly one identifier
    (`ceremony_lock`), not the Anti-scope's full "any file, any name" text; a
    mutex reintroduced under a different name is NOT caught here and needs
    plan review to catch. See `_ceremony_lock_guard.py`'s module docstring
    for exactly what is and is not covered, and why."""
    assert not hasattr(m, "CeremonyLockTimeout")
    assert not hasattr(m, "DEFAULT_LOCK_TIMEOUT_SECS")

    repo_root = Path(__file__).resolve().parents[4]
    assert_no_ceremony_lock_reintroduction(repo_root)


# ---------------------------------------------------------------------------
# (l) origin-stub-close follow-up commit routes through commit_paths — a
# peer's deliberately-staged partial-hunk content on a path in the closed
# set survives verbatim (the agent-klabauter 506748a0 incident shape,
# closed). Real git required (fixtures.real_git) -- divergence cannot be
# exhibited by a mocked git.
# ---------------------------------------------------------------------------


def test_origin_stub_close_follow_up_commit_preserves_peer_staged_divergence(tmp_path):
    repo = real_git_repo(tmp_path)
    make_diverged_path(
        repo, "docs/plans/some-stub.md", staged_content="STAGED\n", worktree_content="WORKTREE\n"
    )

    follow_up_sha, pushed, push_status, error = m._commit_and_push_origin_stub_close(
        repo, ["docs/plans/some-stub.md"], "deadbeef", push_mode=PUSH_MODE_NONE
    )

    assert error is None, error
    assert follow_up_sha is not None
    assert pushed is None  # push_mode="none" -- no attempt, not a failure
    assert push_status == m.PUSH_STATUS_NOT_ATTEMPTED
    assert _committed_content_at_head(repo, "docs/plans/some-stub.md") == "STAGED\n"
    # Worktree content is untouched -- commit_paths never re-derives the
    # diverged path's content from the worktree.
    assert (repo / "docs/plans/some-stub.md").read_text(encoding="utf-8") == "WORKTREE\n"


def _git_run(repo: Path, *args: str) -> None:
    import subprocess

    from coordinator_core.win_portability import no_console_creationflags

    git_setup.run(
        ["git", *args], cwd=str(repo), check=True, capture_output=True, **no_console_creationflags()
    )


def test_origin_stub_close_commit_leaves_index_agreeing_with_head(tmp_path):
    from .test_commit_leaves_index_agreeing_with_head import (
        assert_commit_leaves_index_agreeing_with_head,
    )

    repo = real_git_repo(tmp_path)
    rel = "docs/plans/some-stub.md"
    (repo / rel).parent.mkdir(parents=True, exist_ok=True)
    (repo / rel).write_text("BASE\n", encoding="utf-8")
    _git_run(repo, "add", "--", rel)
    _git_run(repo, "commit", "-q", "-m", "add stub")
    (repo / rel).write_text("CLOSED\n", encoding="utf-8")

    def _commit() -> None:
        _sha, _pushed, _status, error = m._commit_and_push_origin_stub_close(
            repo, [rel], "deadbeef", push_mode=PUSH_MODE_NONE
        )
        assert error is None, error

    assert_commit_leaves_index_agreeing_with_head(
        repo, _commit, [rel], peer_path="peer-unrelated.txt"
    )


# ---------------------------------------------------------------------------
# state/bug-backlog/2026-08-10-no-test-exercises-push-with-retry-s-reba-
# cc84495b2bb1.yaml -- no test drove push_with_retry's reject -> fetch ->
# rebase --onto -> re-push branch at this follow-up call site, so a
# regression reverting the post-push sha re-read (Review: code-reviewer,
# Finding 1, sidecar state/subagent-share/0bbf5710-eb91-434d-b8b3-
# ed14ceb9893d/coordinatorcode-reviewer-e01429e3.md) would show green. Real
# bare remote plus a concurrent peer push -- no git call is mocked -- forces
# the reject for real, exercising the actual rebase.
# ---------------------------------------------------------------------------


def test_origin_stub_close_survives_merge_retry_and_keeps_the_follow_up_sha(
    tmp_path, monkeypatch
):
    """`push_with_retry` recovers a rejected push by MERGING the fetched
    upstream, never by rewriting local commits. A concurrent peer push lands
    on the shared branch first, forcing a genuine non-fast-forward reject;
    the returned sha must stay the follow-up commit `commit_paths` minted
    (the merge tip's first parent, and on the remote), not the merge commit."""
    import subprocess

    from coordinator_core.win_portability import no_console_creationflags

    repo = init_push_repo(tmp_path, branch="work/rebase-retry")
    origin = tmp_path / "origin.git"

    peer = tmp_path / "peer"
    subprocess.run(
        ["git", "clone", "-q", "--branch", "work/rebase-retry", str(origin), str(peer)],
        capture_output=True, text=True, check=True, **no_console_creationflags(),
    )
    git_setup.run(
        ["git", "config", "user.email", "peer@t.example"],
        cwd=str(peer), capture_output=True, text=True, check=True, **no_console_creationflags(),
    )
    git_setup.run(
        ["git", "config", "user.name", "peer"],
        cwd=str(peer), capture_output=True, text=True, check=True, **no_console_creationflags(),
    )
    (peer / "peer.txt").write_text("peer\n", encoding="utf-8")
    git_setup.run(
        ["git", "add", "-A"],
        cwd=str(peer), capture_output=True, text=True, check=True, **no_console_creationflags(),
    )
    git_setup.run(
        ["git", "commit", "-q", "-m", "peer commit"],
        cwd=str(peer), capture_output=True, text=True, check=True, **no_console_creationflags(),
    )
    subprocess.run(
        ["git", "push", "-q", "origin", "work/rebase-retry"],
        cwd=str(peer), capture_output=True, text=True, check=True, **no_console_creationflags(),
    )

    (repo / "docs" / "plans").mkdir(parents=True, exist_ok=True)
    (repo / "docs" / "plans" / "some-stub.md").write_text("ours\n", encoding="utf-8")

    captured_pre_push_sha: dict = {}
    real_resolve_post_push_sha = m.resolve_post_push_sha

    def _spy_resolve_post_push_sha(worktree_root, pre_push_sha):
        captured_pre_push_sha["sha"] = pre_push_sha
        return real_resolve_post_push_sha(worktree_root, pre_push_sha)

    monkeypatch.setattr(m, "resolve_post_push_sha", _spy_resolve_post_push_sha)
    # The reject -> merge -> re-push ladder needs two real pushes; under a
    # parallel test run the production 1.2s ladder fits only one. This test
    # pins the kept sha, not the budget.
    from coordinator_core.ops.ceremony import push as push_mod

    monkeypatch.setattr(push_mod, "CEREMONY_PUSH_BUDGET_SECS", 30.0)
    monkeypatch.setattr(push_mod, "CEREMONY_BUDGET_SECS", 30.8)

    follow_up_sha, pushed, push_status, error = m._commit_and_push_origin_stub_close(
        repo, ["docs/plans/some-stub.md"], "deadbeef", push_mode=PUSH_MODE_SYNC
    )

    assert error is None, error
    assert pushed is True
    assert push_status == m.PUSH_STATUS_PUSHED
    assert captured_pre_push_sha["sha"] is not None
    # Merge recovery rewrites nothing, so the follow-up sha survives the retry.
    assert follow_up_sha == captured_pre_push_sha["sha"]

    def _git(*args, git_dir=None):
        base = ["git", "--git-dir", str(git_dir)] if git_dir else ["git"]
        return subprocess.run(
            base + list(args),
            cwd=str(repo), capture_output=True, text=True, check=True, **no_console_creationflags(),
        ).stdout.strip()

    # The reject genuinely fired and was merged: HEAD is a merge commit whose
    # first parent is the follow-up commit and whose second is the peer's.
    parents = _git("rev-list", "--parents", "-n", "1", "HEAD").split()[1:]
    assert len(parents) == 2
    assert parents[0] == follow_up_sha
    remote_shas = _git("log", "--format=%H", "work/rebase-retry", git_dir=origin).split()
    assert follow_up_sha in remote_shas
    assert _git("rev-parse", "HEAD") in remote_shas


# ---------------------------------------------------------------------------
# (n) C6d — `_commit_and_push_origin_stub_close`'s push-status vocabulary: a
# policy decline is reported distinctly from a genuine push failure, and
# distinctly from `push_mode="none"`'s own no-attempt shape.
# docs/plans/2026-08-08-the-push-leg-that-never-asked-which-branch.md § C6d.
# ---------------------------------------------------------------------------


def test_origin_stub_close_push_decline_is_not_routed_through_error_channel(tmp_path, monkeypatch):
    repo = real_git_repo(tmp_path)
    (repo / "docs/plans").mkdir(parents=True, exist_ok=True)
    (repo / "docs/plans/some-stub.md").write_text("content\n", encoding="utf-8")

    declined_outcome = PushOutcome(
        exit_code=0, skipped=["push:branch-policy"], message="declined: not a work/* branch"
    )
    monkeypatch.setattr(m, "push_with_retry", lambda worktree_root, **_kw: declined_outcome)

    follow_up_sha, pushed, push_status, error = m._commit_and_push_origin_stub_close(
        repo, ["docs/plans/some-stub.md"], "deadbeef", push_mode=m.PUSH_MODE_SYNC
    )

    assert follow_up_sha is not None
    assert error is None, "a policy decline must not surface through the error channel"
    assert pushed is None
    assert push_status == m.PUSH_STATUS_DECLINED


def test_origin_stub_close_genuine_push_failure_still_routes_through_error_channel(tmp_path, monkeypatch):
    repo = real_git_repo(tmp_path)
    (repo / "docs/plans").mkdir(parents=True, exist_ok=True)
    (repo / "docs/plans/some-stub.md").write_text("content\n", encoding="utf-8")

    failed_outcome = PushOutcome(
        exit_code=1, failed=["push:rejected"]
    )
    monkeypatch.setattr(m, "push_with_retry", lambda worktree_root, **_kw: failed_outcome)

    follow_up_sha, pushed, push_status, error = m._commit_and_push_origin_stub_close(
        repo, ["docs/plans/some-stub.md"], "deadbeef", push_mode=m.PUSH_MODE_SYNC
    )

    assert follow_up_sha is not None
    assert pushed is False
    assert push_status == m.PUSH_STATUS_FAILED
    assert error is not None
    assert "git push failed" in error


def test_origin_stub_close_push_mode_none_keeps_distinct_not_attempted_shape(tmp_path, monkeypatch):
    """`push_mode="none"` (no attempt at all) and a `"sync"` attempt that
    `push_with_retry` itself declined are two different reasons for "no push
    happened" -- see module docstring. Both carry `push_status` values, but
    `push_mode="none"` never calls `push_with_retry` at all."""
    repo = real_git_repo(tmp_path)
    (repo / "docs/plans").mkdir(parents=True, exist_ok=True)
    (repo / "docs/plans/some-stub.md").write_text("content\n", encoding="utf-8")

    called = False

    def _boom(worktree_root, **_kw):
        nonlocal called
        called = True
        raise AssertionError("push_with_retry must not be called under push_mode='none'")

    monkeypatch.setattr(m, "push_with_retry", _boom)

    follow_up_sha, pushed, push_status, error = m._commit_and_push_origin_stub_close(
        repo, ["docs/plans/some-stub.md"], "deadbeef", push_mode=PUSH_MODE_NONE
    )

    assert called is False
    assert follow_up_sha is not None
    assert pushed is None
    assert push_status == m.PUSH_STATUS_NOT_ATTEMPTED
    assert error is None


# ---------------------------------------------------------------------------
# (l) delivery_proof threading -- close_out_and_stamp's own delivery proof
# forwarded verbatim through run()/_run_origin_stub_close into every
# close_origin_stub_handler call. See `_run_origin_stub_close`'s own
# "delivery_proof" docstring section.
# ---------------------------------------------------------------------------


def test_run_forwards_delivery_proof_into_close_origin_stub_handler_calls(
    monkeypatch, tmp_path
):
    seen_params: list[dict] = []

    async def _fake_close_origin_stub(params: dict, repo_root: Path) -> dict:
        seen_params.append(params)
        return {"exit_code": 0, "closed": [], "skipped": []}

    proof = {
        "deliverable_id": "dlv-alpha",
        "join_provenance": "joined",
        "missing_chunk_ids": [],
        "status": "implemented",
    }

    _run(
        m.run(
            tmp_path,
            tmp_path,
            "sid-1",
            "deadbeef",
            governing_plan_slug="my-plan",
            initial_consumed=[],
            close_origin_stub_handler=_fake_close_origin_stub,
            push_mode="deferred",
            delivery_proof=proof,
        )
    )

    assert len(seen_params) == 1
    assert seen_params[0]["delivery_proof"] == proof


def test_run_omits_delivery_proof_key_when_none(monkeypatch, tmp_path):
    """`delivery_proof=None` (every `wsc_tail`-invoked call site) must not
    add a `"delivery_proof"` key to the handler's params at all -- absence,
    not an explicit `None` value, preserves `handoff.close_origin_stub`'s
    own `params.get("delivery_proof")` default-None read exactly as it was
    before this threading existed."""
    seen_params: list[dict] = []

    async def _fake_close_origin_stub(params: dict, repo_root: Path) -> dict:
        seen_params.append(params)
        return {"exit_code": 0, "closed": [], "skipped": []}

    _run(
        m.run(
            tmp_path,
            tmp_path,
            "sid-1",
            "deadbeef",
            governing_plan_slug="my-plan",
            initial_consumed=[],
            close_origin_stub_handler=_fake_close_origin_stub,
            push_mode="deferred",
        )
    )

    assert len(seen_params) == 1
    assert "delivery_proof" not in seen_params[0]







@pytest.mark.parametrize("shard", [False, True])
def test_run_origin_close_names_the_located_plan_path(tmp_path, shard):
    slug = "2026-11-20-hnd-x"
    rel = f"docs/plans/2026-11/{slug}.md" if shard else f"docs/plans/{slug}.md"
    (tmp_path / rel).parent.mkdir(parents=True)
    (tmp_path / rel).write_text("---\ntitle: x\n---\n", encoding="utf-8")
    seen: list[dict] = []

    async def _fake(params: dict, repo_root: Path) -> dict:
        seen.append(dict(params))
        return {"exit_code": 0, "closed": [], "skipped": [], "pairs_resolved": 0}

    _run(
        m.run(
            tmp_path, tmp_path, "sid-1", "deadbeef",
            governing_plan_slug=slug, initial_consumed=[], close_origin_stub_handler=_fake,
        )
    )

    assert [p["plan_path"] for p in seen] == [rel]
