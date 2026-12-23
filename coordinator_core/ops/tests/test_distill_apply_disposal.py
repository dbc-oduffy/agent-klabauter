"""
coordinator_core.ops.tests.test_distill_apply_disposal

Unit tests for coordinator_core.ops.distill_apply_disposal — the
"distill.apply_disposal" op (C14 — Phase 5 delete tier).

Coverage (each fixture named per the classification.py five-question
affirmation block's bound->test citations, DR-228 § D2a/D2b):
  verify_stamp_and_throttle (gates 2-4):
    - test_verify_stamp_and_throttle_refuses_unstamped
    - test_verify_stamp_and_throttle_refuses_sha_drift
    - test_verify_stamp_and_throttle_refuses_unacknowledged_mass_throttle
    - test_verify_stamp_and_throttle_passes_acknowledged_mass_throttle
    - test_verify_stamp_and_throttle_passes_below_soft_band (E2 hard-cap fix)
    - test_verify_stamp_and_throttle_refuses_above_hard_cap_even_with_ack
      (E2 mass-throttle hard-cap fix — 2026-07-23 distill-guard memo-class
      blind-spots)
  verify_drain_ordering (gate 5, D2b-vii):
    - test_verify_drain_ordering_refuses_non_ancestor_sha (bare-ancestor-of-
      nothing negative fixture, F4)
    - test_verify_drain_ordering_refuses_ancestor_without_containment
    - test_verify_drain_ordering_passes_ancestor_with_log_containment
  compute_apply_plan (D2a-i/ii/iv):
    - test_toctou_reblock_skips_newly_blocked_row (D2a-iv)
    - test_already_deleted_path_is_skipped (D2a-i groundwork)
    - test_order_shuffled_is_commutative (D2a-ii)
  apply_disposal_manifest (full act, git-level):
    - test_apply_disposal_manifest_deletes_tracked_and_appends_log
    - test_apply_disposal_manifest_deletes_untracked_no_commit_for_that_half
    - test_replay_is_idempotent_no_op (D2a-i, full replay fixture)
    - test_apply_disposal_manifest_absent_run_raises (D2a-iii cwd-scope)
    - test_git_add_failure_reverts_log_path_and_replay_has_no_duplicates
      (log-append-failure revert-gap regression — see 2026-07-23 code review
      BLOCK finding on _delete_tracked_and_append_log's git-add-failure branch)
    - test_git_add_failure_and_revert_failure_both_surface_in_reason
      (revert-checkout-return-code regression — 2026-07-23 code review
      non-blocking observation: all three revert branches ignored the
      checkout's own return code)
  write_apply_receipt:
    - test_write_apply_receipt_shape
  handler:
    - test_handler_raises_on_repo_root_none
    - test_handler_raises_on_missing_harvest_sha
    - test_handler_end_to_end_dispatch_message_smoke (assemble -> stamp -> apply)
  lineage denormalization (2026-07-23 cockpit lineage-severing fix — module
  docstring § Lineage denormalization):
    - test_denorm_predecessor_edge_appends_disposed_successor_before_delete
    - test_denorm_origin_handoff_edge_appends_disposed_successor_before_delete
    - test_denorm_skips_when_parent_also_in_disposal_batch
    - test_denorm_idempotent_noop_when_parent_already_has_matching_entry
    - test_denorm_two_disposed_children_of_one_parent_both_get_entries
    - test_denorm_compute_apply_plan_alone_writes_nothing
    - test_denorm_partial_batch_failure_only_succeeded_child_gets_entry
      (gate-on-actual-delete-success regression — 2026-07-23 code review
      finding on commit 5e8f3d38: denorm writes were derived from the
      pre-delete plan, not per-child delete outcomes)
    - test_denorm_untracked_child_unlink_failure_writes_no_denorm_entry
      (same regression, untracked-child leg)

Spec backlink: pln-agent-klabauter-driven-ceremony-redesig-c7fe9a § C14
Governing DR: docs/decisions/DR-228-distill-disposal-substrate-writer-category.md § D2a, D2b, D3, D4
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

from coordinator_core.distill import log_append as _log_append
from coordinator_core.distill import manifest_schema as _schema
from coordinator_core.ops._distill_containment import DistillPathError
from coordinator_core.ops.distill_apply_disposal import (
    MASS_THROTTLE_ACK_MARKER,
    MASS_THROTTLE_HARD_CAP,
    ApplyDisposalError,
    _handler,
    apply_disposal_manifest,
    compute_apply_plan,
    verify_drain_ordering,
    verify_stamp_and_throttle,
    write_apply_receipt,
)
from coordinator_core.ops.fleet._findings_reap import _is_tracked_batch
from coordinator_core.ops.distill_stamp_disposal import (
    DisposalStampError,
    load_disposal_manifest,
    manifest_path_for_run,
)
from coordinator_core.win_portability import no_console_creationflags
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from asyncio.subprocess import Process

# Spawns a real external process; runs at cadence gates, not per-commit.
# Spawn ratchet: coordinator_core/tests/test_no_new_spawning_tests.py
pytestmark = [
    pytest.mark.spawns_process,
    pytest.mark.cadence,
]

_WIKI = "docs" + "/wiki/"
_HAS_RG =shutil.which("rg") is not None
_requires_rg = pytest.mark.skipif(not _HAS_RG, reason="ripgrep (rg) not installed")


def _run(coro):
    return asyncio.run(coro)


def _git(*args: str, cwd: Path) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        **no_console_creationflags(),
    )
    return result.stdout.strip()


def _init_repo_with_commits(tmp_path: Path) -> dict[str, str]:
    """Sets up a repo with:
      commit A (root)   — touches only README.md (no log/wiki containment)
      commit B (harvest) — touches state/distillation-log.md (containment target)
      commit C (HEAD)    — adds the eligible handoff candidate

    Returns {"root": <sha>, "harvest": <sha>, "head": <sha>}.
    """
    _git("init", "-q", cwd=tmp_path)
    _git("config", "user.email", "test@example.com", cwd=tmp_path)
    _git("config", "user.name", "Test", cwd=tmp_path)

    (tmp_path / "README.md").write_text("root\n", encoding="utf-8")
    _git("add", "--", "README.md", cwd=tmp_path)
    _git("commit", "-q", "-m", "root commit", cwd=tmp_path)
    root_sha = _git("rev-parse", "HEAD", cwd=tmp_path)

    log_path = tmp_path / "state" / "distillation-log.md"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text("## Run seed\n- seed -> EPHEMERAL, seed (run: seed)\n", encoding="utf-8")
    _git("add", "--", "state/distillation-log.md", cwd=tmp_path)
    _git("commit", "-q", "-m", "harvest commit", cwd=tmp_path)
    harvest_sha = _git("rev-parse", "HEAD", cwd=tmp_path)

    (tmp_path / "state" / "cross-repo-commitments").mkdir(parents=True, exist_ok=True)
    handoff = tmp_path / "archive" / "handoffs" / "eligible.md"
    handoff.parent.mkdir(parents=True, exist_ok=True)
    handoff.write_text(
        "---\n"
        "shipped_in: 68b27420\n"
        "status: consumed\n"
        "deployment_state: shipped\n"
        "realized_by: inline\n"
        "---\n"
        "body\n",
        encoding="utf-8",
    )
    _git("add", "--", "archive/handoffs/eligible.md", cwd=tmp_path)
    _git("commit", "-q", "-m", "add candidate", cwd=tmp_path)
    head_sha = _git("rev-parse", "HEAD", cwd=tmp_path)

    return {"root": root_sha, "harvest": harvest_sha, "head": head_sha}


def _eligible_row(path: str, artifact_class: str = "handoff") -> dict:
    log_row = _log_append.render_row(path, "EPHEMERAL", f"disposed ({artifact_class})", "run-1")
    return _schema.make_disposal_row(
        path=path,
        artifact_class=artifact_class,
        guards_run=[_schema.make_guard_receipt("shipped_in", "pass", "sha=68b27420")],
        eligible=True,
        log_row=log_row,
    )


def _manifest(rows: list[dict], run_id: str = "2026-07-23-01h00", mass_throttle: bool = False) -> dict:
    total = len(rows)
    eligible = sum(1 for r in rows if r["eligible"])
    return _schema.make_disposal_manifest(
        run_id=run_id,
        rows=rows,
        scan_stats=_schema.make_scan_stats(total, eligible, total - eligible),
        mass_throttle=mass_throttle,
    )


def _stamped(manifest: dict, *, note: str = "approved") -> dict:
    sha = _schema.compute_manifest_sha(manifest)
    return _schema.apply_stamp(manifest, by="pm", at="2026-07-23T10:00:00Z", sha=sha, note=note)


# ---------------------------------------------------------------------------
# _is_tracked_batch — amplification hitlist (2026-08-19): the batched
# callee behind apply_disposal_manifest's and _write_denormalizations'
# partition-time tracked-status probes. Asserts the SAME tri-state contract
# as the per-item `_is_tracked`, from ONE spawn covering a mixed batch.
# ---------------------------------------------------------------------------


@_requires_rg
def test_is_tracked_batch_returns_all_three_states(tmp_path: Path) -> None:
    _init_repo_with_commits(tmp_path)
    tracked_abs = tmp_path / "archive" / "handoffs" / "eligible.md"

    untracked_abs = tmp_path / "archive" / "handoffs" / "never-added.md"
    untracked_abs.write_text("body\n", encoding="utf-8")

    result = _run(_is_tracked_batch(tmp_path, [tracked_abs, untracked_abs]))

    assert result == {tracked_abs: "tracked", untracked_abs: "untracked"}


def test_is_tracked_batch_empty_input_returns_empty_dict_no_spawn(tmp_path: Path) -> None:
    result = _run(_is_tracked_batch(tmp_path, []))
    assert result == {}


@_requires_rg
def test_is_tracked_batch_all_tracked_rc0_branch(tmp_path: Path) -> None:
    """A batch where every path is tracked exercises the rc==0 branch
    (`{p: "tracked" for p in paths}`) in isolation -- the existing mixed
    fixture only reaches rc==0 incidentally via rc==1's stdout parse.
    Pre-fix, this branch was untouched by Finding 1 (it never parses
    stdout), so this test does not regress against the pre-fix code; it
    closes the coverage gap the review named (amp-s8 Finding 3)."""
    _init_repo_with_commits(tmp_path)
    tracked_abs = tmp_path / "archive" / "handoffs" / "eligible.md"

    result = _run(_is_tracked_batch(tmp_path, [tracked_abs]))

    assert result == {tracked_abs: "tracked"}


@_requires_rg
def test_is_tracked_batch_quoted_path_is_classified_tracked(tmp_path: Path) -> None:
    """A tracked path containing a non-ASCII byte is C-quoted by `git
    ls-files` under the default `core.quotePath=true` -- a raw
    `splitlines()` parse of that quoted stdout form never matches the
    unquoted `rel` string, so the pre-fix implementation (rc==1 branch,
    `set(out.decode().splitlines())` membership test) misclassifies this
    TRACKED path as "untracked". `-z` disables quoting, so the fixed
    implementation reports "tracked". This is Finding 1 from the review
    (amp-s8) -- this test fails against the pre-fix splitlines() parse and
    passes against the `-z`/NUL-split fix."""
    _init_repo_with_commits(tmp_path)
    quoted_path = tmp_path / "archive" / "handoffs" / "quötéd.md"
    quoted_path.write_text("body\n", encoding="utf-8")
    _git("add", "--", "archive/handoffs/quötéd.md", cwd=tmp_path)
    _git("commit", "-q", "-m", "add quoted-path candidate", cwd=tmp_path)

    untracked_abs = tmp_path / "archive" / "handoffs" / "never-added.md"
    untracked_abs.write_text("body\n", encoding="utf-8")

    result = _run(_is_tracked_batch(tmp_path, [quoted_path, untracked_abs]))

    assert result == {quoted_path: "tracked", untracked_abs: "untracked"}


def test_is_tracked_batch_nonzero_nonone_rc_is_indeterminate_for_every_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A returncode outside {0, 1} (e.g. a fatal git error) must mark EVERY
    path in the batch indeterminate, never silently downgrade to
    untracked -- the same fail-closed contract as the per-item `_is_tracked`
    (Review: code-reviewer A1), just applied batch-wide rather than
    per-path."""
    _init_repo_with_commits(tmp_path)
    tracked_abs = tmp_path / "archive" / "handoffs" / "eligible.md"
    untracked_abs = tmp_path / "archive" / "handoffs" / "never-added.md"
    untracked_abs.write_text("body\n", encoding="utf-8")

    class _FakeProc:
        returncode = 128

        async def communicate(self):
            return b"", b"fatal: index file corrupt"

    async def _fake_create_subprocess_exec(*args, **kwargs):
        return _FakeProc()

    monkeypatch.setattr(
        asyncio, "create_subprocess_exec", _fake_create_subprocess_exec
    )

    result = _run(_is_tracked_batch(tmp_path, [tracked_abs, untracked_abs]))

    assert result == {tracked_abs: "indeterminate", untracked_abs: "indeterminate"}


# ---------------------------------------------------------------------------
# verify_stamp_and_throttle — gates 2-4
# ---------------------------------------------------------------------------


def test_verify_stamp_and_throttle_refuses_unstamped() -> None:
    manifest = _manifest([_eligible_row("archive/handoffs/eligible.md")])
    with pytest.raises(ApplyDisposalError, match="unstamped"):
        verify_stamp_and_throttle(manifest)


def test_verify_stamp_and_throttle_refuses_sha_drift() -> None:
    manifest = _manifest([_eligible_row("archive/handoffs/eligible.md")])
    stamped = _stamped(manifest)
    # Mutate the body AFTER stamping (simulates a re-assemble or hand-edit).
    drifted = dict(stamped)
    drifted["rows"] = drifted["rows"] + [_eligible_row("archive/handoffs/second.md")]
    with pytest.raises(ApplyDisposalError, match="DRIFTED"):
        verify_stamp_and_throttle(drifted)


def test_verify_stamp_and_throttle_refuses_unacknowledged_mass_throttle() -> None:
    manifest = _manifest([_eligible_row("archive/handoffs/eligible.md")], mass_throttle=True)
    stamped = _stamped(manifest, note="approved, no special mention")
    with pytest.raises(ApplyDisposalError, match="re-assemble it, then stamp"):
        verify_stamp_and_throttle(stamped)


def test_verify_stamp_and_throttle_passes_acknowledged_mass_throttle() -> None:
    manifest = _manifest([_eligible_row("archive/handoffs/eligible.md")], mass_throttle=True)
    stamped = _stamped(manifest, note=f"approved, {MASS_THROTTLE_ACK_MARKER}")
    verify_stamp_and_throttle(stamped)  # must not raise


def test_verify_stamp_and_throttle_passes_below_soft_band() -> None:
    # No mass_throttle flag, no ack needed -- ordinary small run applies.
    manifest = _manifest([_eligible_row("archive/handoffs/eligible.md")])
    stamped = _stamped(manifest, note="approved")
    verify_stamp_and_throttle(stamped)  # must not raise


def test_verify_stamp_and_throttle_refuses_above_hard_cap_even_with_ack() -> None:
    # E2: MASS_THROTTLE_HARD_CAP is an unconditional ceiling -- the soft-band
    # ack (MASS_THROTTLE_ACK_MARKER) authorizes the ratio/absolute -> hard-cap
    # band but cannot lift the hard cap itself.
    rows = [
        _eligible_row(f"archive/handoffs/eligible-{i}.md")
        for i in range(MASS_THROTTLE_HARD_CAP + 1)
    ]
    manifest = _manifest(rows, mass_throttle=True)
    stamped = _stamped(manifest, note=f"approved, {MASS_THROTTLE_ACK_MARKER}")
    with pytest.raises(ApplyDisposalError, match="MASS_THROTTLE_HARD_CAP"):
        verify_stamp_and_throttle(stamped)


# ---------------------------------------------------------------------------
# verify_drain_ordering — gate 5 (D2b-vii)
# ---------------------------------------------------------------------------


def test_verify_drain_ordering_refuses_non_ancestor_sha(tmp_path: Path) -> None:
    shas = _init_repo_with_commits(tmp_path)
    bogus_sha = "0" * 40
    with pytest.raises(ApplyDisposalError, match="not an ancestor"):
        _run(verify_drain_ordering(tmp_path, bogus_sha))
    # Sanity: shas dict is well-formed (root predates harvest predates head).
    assert shas["root"] != shas["harvest"] != shas["head"]


def test_verify_drain_ordering_refuses_ancestor_without_containment(tmp_path: Path) -> None:
    shas = _init_repo_with_commits(tmp_path)
    with pytest.raises(ApplyDisposalError, match="neither"):
        _run(verify_drain_ordering(tmp_path, shas["root"]))


def test_verify_drain_ordering_passes_ancestor_with_log_containment(tmp_path: Path) -> None:
    shas = _init_repo_with_commits(tmp_path)
    _run(verify_drain_ordering(tmp_path, shas["harvest"]))  # must not raise


# ---------------------------------------------------------------------------
# compute_apply_plan — D2a-i/ii/iv
# ---------------------------------------------------------------------------


@_requires_rg
def test_already_deleted_path_is_skipped(tmp_path: Path) -> None:
    _init_repo_with_commits(tmp_path)
    manifest = _manifest([_eligible_row("archive/handoffs/does-not-exist.md")])
    plan = compute_apply_plan(tmp_path, manifest)
    assert plan.survivors == []
    assert plan.already_deleted == [
        {"path": "archive/handoffs/does-not-exist.md", "reason": "already-deleted"}
    ]


@_requires_rg
def test_toctou_reblock_skips_newly_blocked_row(tmp_path: Path) -> None:
    _init_repo_with_commits(tmp_path)
    # Overwrite the candidate AFTER assemble time to strip shipped_in — the
    # manifest still says eligible=True (stale), but a re-check now blocks it.
    handoff = tmp_path / "archive" / "handoffs" / "eligible.md"
    handoff.write_text("---\nstatus: consumed\n---\nbody\n", encoding="utf-8")

    manifest = _manifest([_eligible_row("archive/handoffs/eligible.md")])
    plan = compute_apply_plan(tmp_path, manifest)
    assert plan.survivors == []
    assert len(plan.newly_blocked) == 1
    assert plan.newly_blocked[0]["path"] == "archive/handoffs/eligible.md"
    assert "newly-blocked-at-apply-time" in plan.newly_blocked[0]["reason"]


@_requires_rg
def test_order_shuffled_is_commutative(tmp_path: Path) -> None:
    _init_repo_with_commits(tmp_path)
    second = tmp_path / "archive" / "handoffs" / "aaa-second.md"
    second.write_text(
        "---\nshipped_in: 68b27420\nstatus: consumed\ndeployment_state: shipped\n"
        "realized_by: inline\n---\nbody\n",
        encoding="utf-8",
    )
    _git("add", "--", "archive/handoffs/aaa-second.md", cwd=tmp_path)
    _git("commit", "-q", "-m", "add second candidate", cwd=tmp_path)

    rows = [
        _eligible_row("archive/handoffs/eligible.md"),
        _eligible_row("archive/handoffs/aaa-second.md"),
    ]
    manifest_forward = _manifest(list(rows))
    manifest_reversed = _manifest(list(reversed(rows)))

    plan_forward = compute_apply_plan(tmp_path, manifest_forward)
    plan_reversed = compute_apply_plan(tmp_path, manifest_reversed)

    forward_paths = [r["path"] for r in plan_forward.survivors]
    reversed_paths = [r["path"] for r in plan_reversed.survivors]
    assert forward_paths == reversed_paths == sorted(forward_paths)


# ---------------------------------------------------------------------------
# apply_disposal_manifest — full act (git-level)
# ---------------------------------------------------------------------------


@_requires_rg
def test_apply_disposal_manifest_deletes_tracked_and_appends_log(tmp_path: Path) -> None:
    shas = _init_repo_with_commits(tmp_path)
    manifest = _manifest([_eligible_row("archive/handoffs/eligible.md")])
    stamped = _stamped(manifest)

    result = _run(
        apply_disposal_manifest(tmp_path, stamped, harvest_committed_sha=shas["harvest"])
    )
    assert result.deleted_tracked == ["archive/handoffs/eligible.md"]
    assert result.deleted_untracked == []
    assert result.already_deleted == []
    assert result.newly_blocked == []
    assert result.failed == []

    assert not (tmp_path / "archive" / "handoffs" / "eligible.md").exists()
    log_text = (tmp_path / "state" / "distillation-log.md").read_text(encoding="utf-8")
    assert "archive/handoffs/eligible.md -> EPHEMERAL, disposed (handoff)" in log_text

    # Committed, not merely written to the worktree.
    status = _git("status", "--porcelain", cwd=tmp_path)
    assert status == ""


@_requires_rg
def test_apply_disposal_manifest_deletes_untracked_no_commit_for_that_half(tmp_path: Path) -> None:
    shas = _init_repo_with_commits(tmp_path)
    untracked = tmp_path / "archive" / "handoffs" / "untracked.md"
    untracked.write_text(
        "---\nshipped_in: 68b27420\nstatus: consumed\ndeployment_state: shipped\n"
        "realized_by: inline\ndistill_fate: ephemeral\n---\nbody\n",
        encoding="utf-8",
    )
    # Deliberately NOT git-added — stays untracked. `distill_fate: ephemeral`
    # is required here: check_distill_fate's absent-fate branch fails CLOSED
    # for a candidate with no git history (2026-08-06 safety-hole fix — a
    # zero-history result is indistinguishable from a shallow/pruned clone
    # masking a pre-cutover candidate), so an untracked fixture with no
    # explicit fate would never reach this test's untracked-delete mechanics
    # at all — it would be newly_blocked before compute_apply_plan even gets
    # to partition by tracked-status.

    manifest = _manifest([_eligible_row("archive/handoffs/untracked.md")])
    stamped = _stamped(manifest)

    result = _run(
        apply_disposal_manifest(tmp_path, stamped, harvest_committed_sha=shas["harvest"])
    )
    assert result.deleted_tracked == []
    assert result.deleted_untracked == ["archive/handoffs/untracked.md"]
    assert not untracked.exists()

    log_text = (tmp_path / "state" / "distillation-log.md").read_text(encoding="utf-8")
    assert "archive/handoffs/untracked.md -> EPHEMERAL, disposed (handoff)" in log_text
    # The log file itself IS tracked, so its update is committed.
    status = _git("status", "--porcelain", cwd=tmp_path)
    assert status == ""


@_requires_rg
def test_replay_is_idempotent_no_op(tmp_path: Path) -> None:
    shas = _init_repo_with_commits(tmp_path)
    manifest = _manifest([_eligible_row("archive/handoffs/eligible.md")])
    stamped = _stamped(manifest)

    first = _run(
        apply_disposal_manifest(tmp_path, stamped, harvest_committed_sha=shas["harvest"])
    )
    assert first.deleted_tracked == ["archive/handoffs/eligible.md"]

    log_text_after_first = (tmp_path / "state" / "distillation-log.md").read_text(encoding="utf-8")

    second = _run(
        apply_disposal_manifest(tmp_path, stamped, harvest_committed_sha=shas["harvest"])
    )
    assert second.deleted_tracked == []
    assert second.deleted_untracked == []
    assert second.already_deleted == [
        {"path": "archive/handoffs/eligible.md", "reason": "already-deleted"}
    ]

    log_text_after_second = (tmp_path / "state" / "distillation-log.md").read_text(encoding="utf-8")
    assert log_text_after_second == log_text_after_first
    assert log_text_after_second.count("archive/handoffs/eligible.md ->") == 1


@_requires_rg
def test_git_add_failure_reverts_log_path_and_replay_has_no_duplicates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A `git add` failure on the canonical-log path (simulated via a
    real-git-backed wrapper that fails only that one call) must revert
    log_path's own on-disk mutation, not just the git-rm'd candidates —
    otherwise a retry of the same run_id appends duplicate log rows
    (violates D2a-i idempotent replay)."""
    import coordinator_core.ops.distill_apply_disposal as _mod

    shas = _init_repo_with_commits(tmp_path)
    manifest = _manifest([_eligible_row("archive/handoffs/eligible.md")])
    stamped = _stamped(manifest)

    log_path = tmp_path / "state" / "distillation-log.md"
    pre_content = log_path.read_bytes()

    real_run_git = _mod._run_git

    async def failing_add_run_git(*args: str, cwd: Path, env: dict[str, str]):
        if args and args[0] == "add" and str(log_path) in args:
            return 1, b"", b"simulated git-add failure for log_path"
        return await real_run_git(*args, cwd=cwd, env=env)

    monkeypatch.setattr(_mod, "_run_git", failing_add_run_git)

    first = _run(
        apply_disposal_manifest(tmp_path, stamped, harvest_committed_sha=shas["harvest"])
    )
    assert first.deleted_tracked == []
    assert any("log-stage-failed" in f["reason"] for f in first.failed)

    # Both halves of the failed attempt are reverted: the git-rm'd candidate
    # is back, and the log's on-disk content matches its pre-run state.
    assert (tmp_path / "archive" / "handoffs" / "eligible.md").exists()
    assert log_path.read_bytes() == pre_content
    assert _git("status", "--porcelain", cwd=tmp_path) == ""

    monkeypatch.setattr(_mod, "_run_git", real_run_git)

    second = _run(
        apply_disposal_manifest(tmp_path, stamped, harvest_committed_sha=shas["harvest"])
    )
    assert second.deleted_tracked == ["archive/handoffs/eligible.md"]
    log_text = log_path.read_text(encoding="utf-8")
    assert log_text.count("archive/handoffs/eligible.md ->") == 1


@_requires_rg
def test_git_add_failure_and_revert_failure_both_surface_in_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When the log-stage-failed revert path's own `git checkout HEAD --`
    ALSO fails (disk full, index lock contention, ...), the original
    log-stage failure must remain the primary reported cause — never masked
    by the revert failure — while the revert failure is surfaced as
    additional context naming the un-reverted path, so neither the receipt
    nor the caller silently inherits a working tree left inconsistent with a
    false disposal claim still on disk. Regression for the gap named in the
    2026-07-23 code-review non-blocking observation on
    `_delete_tracked_and_append_log`'s three revert branches: all three
    previously ignored the checkout's own return code."""
    import coordinator_core.ops.distill_apply_disposal as _mod

    shas = _init_repo_with_commits(tmp_path)
    manifest = _manifest([_eligible_row("archive/handoffs/eligible.md")])
    stamped = _stamped(manifest)

    log_path = tmp_path / "state" / "distillation-log.md"
    candidate_path = tmp_path / "archive" / "handoffs" / "eligible.md"

    real_run_git = _mod._run_git

    async def failing_add_and_revert_run_git(*args: str, cwd: Path, env: dict[str, str]):
        if args and args[0] == "add" and str(log_path) in args:
            return 1, b"", b"simulated git-add failure for log_path"
        if args and args[0] == "checkout" and str(candidate_path) in args:
            return 1, b"", b"simulated checkout-revert failure"
        return await real_run_git(*args, cwd=cwd, env=env)

    monkeypatch.setattr(_mod, "_run_git", failing_add_and_revert_run_git)

    result = _run(
        apply_disposal_manifest(tmp_path, stamped, harvest_committed_sha=shas["harvest"])
    )
    monkeypatch.setattr(_mod, "_run_git", real_run_git)

    assert result.deleted_tracked == []
    candidate_failure = next(
        f for f in result.failed if f["path"] == "archive/handoffs/eligible.md"
    )
    # Original cause still primary...
    assert "log-stage-failed" in candidate_failure["reason"]
    # ...with the revert failure surfaced as additional context, not silence.
    assert "revert-also-failed" in candidate_failure["reason"]


def _stage_pending_watermark(root: Path, run_id: str, **fields) -> None:
    from coordinator_core import run_watermark

    run_dir = root / "state" / "scratch" / "artifact-distillation" / run_id
    run_watermark.stage(
        run_dir, run_watermark.Watermark(kind="distill", base_sha=fields.pop("base_sha", "a" * 40), **fields)
    )


@_requires_rg
def test_apply_promotes_pending_watermark_into_the_one_commit(tmp_path: Path) -> None:
    shas = _init_repo_with_commits(tmp_path)
    manifest = _manifest([_eligible_row("archive/handoffs/eligible.md")])
    _stage_pending_watermark(tmp_path, manifest["run_id"], cursor="2026-01-01 x.md")
    commits_before = int(_git("rev-list", "--count", "HEAD", cwd=tmp_path))

    result = _run(
        apply_disposal_manifest(tmp_path, _stamped(manifest), harvest_committed_sha=shas["harvest"])
    )

    assert result.failed == []
    assert int(_git("rev-list", "--count", "HEAD", cwd=tmp_path)) == commits_before + 1
    committed = _git("show", "--name-only", "--format=", "HEAD", cwd=tmp_path).splitlines()
    assert "state/run-watermarks/distill.json" in committed
    assert "archive/handoffs/eligible.md" in committed
    assert _git("status", "--porcelain", "--", "state/run-watermarks", "archive", cwd=tmp_path) == ""
    stored = json.loads((tmp_path / "state" / "run-watermarks" / "distill.json").read_text(encoding="utf-8"))
    assert stored["cursor"] == "2026-01-01 x.md"


def test_apply_without_pending_watermark_leaves_state_absent(tmp_path: Path) -> None:
    shas = _init_repo_with_commits(tmp_path)
    manifest = _manifest([_eligible_row("archive/handoffs/eligible.md")])

    _run(apply_disposal_manifest(tmp_path, _stamped(manifest), harvest_committed_sha=shas["harvest"]))

    assert not (tmp_path / "state" / "run-watermarks" / "distill.json").exists()
    assert "state/run-watermarks" not in _git("show", "--name-only", "--format=", "HEAD", cwd=tmp_path)


def test_failed_commit_restores_the_prior_watermark(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops import distill_apply_disposal as mod

    shas = _init_repo_with_commits(tmp_path)
    prior = tmp_path / "state" / "run-watermarks" / "distill.json"
    prior.parent.mkdir(parents=True)
    prior.write_text('{"base_sha": "old"}\n', encoding="utf-8")
    _git("add", "--", "state/run-watermarks/distill.json", cwd=tmp_path)
    _git("commit", "-q", "-m", "prior watermark", cwd=tmp_path)
    manifest = _manifest([_eligible_row("archive/handoffs/eligible.md")])
    _stage_pending_watermark(tmp_path, manifest["run_id"], cursor="c")

    real_run_git = mod._run_git

    async def failing_commit(*args, **kwargs):
        if "commit" in args:
            return 1, b"", b"boom"
        return await real_run_git(*args, **kwargs)

    monkeypatch.setattr(mod, "_run_git", failing_commit)
    _run(apply_disposal_manifest(tmp_path, _stamped(manifest), harvest_committed_sha=shas["harvest"]))

    assert prior.read_text(encoding="utf-8") == '{"base_sha": "old"}\n'


def test_exception_on_commit_restores_the_prior_watermark(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops import distill_apply_disposal as mod

    shas = _init_repo_with_commits(tmp_path)
    prior = tmp_path / "state" / "run-watermarks" / "distill.json"
    prior.parent.mkdir(parents=True)
    prior.write_text('{"base_sha": "old"}\n', encoding="utf-8")
    _git("add", "--", "state/run-watermarks/distill.json", cwd=tmp_path)
    _git("commit", "-q", "-m", "prior watermark", cwd=tmp_path)
    manifest = _manifest([_eligible_row("archive/handoffs/eligible.md")])
    _stage_pending_watermark(tmp_path, manifest["run_id"], cursor="c")

    real_run_git = mod._run_git

    async def raising_commit(*args, **kwargs) -> tuple[int, bytes, bytes]:
        if "commit" in args:
            raise RuntimeError("boom")
        return await real_run_git(*args, **kwargs)

    monkeypatch.setattr(mod, "_run_git", raising_commit)
    with pytest.raises(RuntimeError):
        _run(apply_disposal_manifest(tmp_path, _stamped(manifest), harvest_committed_sha=shas["harvest"]))

    assert prior.read_text(encoding="utf-8") == '{"base_sha": "old"}\n'


def test_apply_disposal_manifest_absent_run_raises(tmp_path: Path) -> None:
    _init_repo_with_commits(tmp_path)
    with pytest.raises(DisposalStampError, match="not found on disk"):
        load_disposal_manifest(manifest_path_for_run(tmp_path, "no-such-run"))


# ---------------------------------------------------------------------------
# write_apply_receipt
# ---------------------------------------------------------------------------


def test_write_apply_receipt_shape(tmp_path: Path) -> None:
    from coordinator_core.ops.distill_apply_disposal import ApplyDisposalResult

    (tmp_path / ".git").mkdir()
    result = ApplyDisposalResult(
        run_id="2026-07-23-01h00",
        deleted_tracked=["archive/handoffs/eligible.md"],
        deleted_untracked=[],
        already_deleted=[],
        newly_blocked=[],
        failed=[],
    )
    path = write_apply_receipt(tmp_path, result, emitted_at="20260723T100000Z")
    assert path.parent == tmp_path / "state" / "ceremony" / "distill-apply-disposal"
    body = json.loads(path.read_text(encoding="utf-8"))
    assert body["schema_version"] == _schema.SCHEMA_VERSION
    assert body["run_id"] == "2026-07-23-01h00"
    assert body["deleted_tracked"] == ["archive/handoffs/eligible.md"]


# ---------------------------------------------------------------------------
# handler
# ---------------------------------------------------------------------------


def test_handler_raises_on_repo_root_none() -> None:
    with pytest.raises(ValueError, match="repo_root is None"):
        _run(_handler({"run_id": "x", "harvest_committed_sha": "abc"}, repo_root=None))


def test_handler_raises_on_missing_harvest_sha(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    with pytest.raises(ValueError, match="harvest_committed_sha"):
        _run(_handler({"run_id": "x"}, repo_root=tmp_path / ".git"))


@_requires_rg
def test_handler_end_to_end_dispatch_message_smoke(tmp_path: Path) -> None:
    """assemble (C12) -> stamp (C13) -> apply (C14) via the REAL registered
    wiring (ops/__init__.py eager import + _registry_map.py + op_scopes.py +
    the @register_op decorator)."""
    import coordinator_core.ipc as ipc
    import coordinator_core.ops  # noqa: F401 — triggers eager registration

    shas = _init_repo_with_commits(tmp_path)

    assemble_msg = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "distill.assemble_disposal_manifest",
        "params": {
            "run_id": "2026-07-23-02h00",
            "candidates": ["archive/handoffs/eligible.md"],
        },
        "_origin_worktree": str(tmp_path),
    }
    assembled = _run(ipc.dispatch_message(assemble_msg))
    assert "result" in assembled, f"assemble must succeed; got error: {assembled.get('error')}"

    stamp_msg = {
        "jsonrpc": "2.0",
        "id": 2,
        "method": "distill.stamp_disposal",
        "params": {
            "run_id": "2026-07-23-02h00",
            "by": "pm",
            "at": "2026-07-23T10:00:00Z",
            "note": "approved, mass-throttle-ack (single-candidate fixture)",
        },
        "_origin_worktree": str(tmp_path),
    }
    stamped = _run(ipc.dispatch_message(stamp_msg))
    assert "result" in stamped, f"stamp must succeed; got error: {stamped.get('error')}"

    apply_msg = {
        "jsonrpc": "2.0",
        "id": 3,
        "method": "distill.apply_disposal",
        "params": {
            "run_id": "2026-07-23-02h00",
            "harvest_committed_sha": shas["harvest"],
        },
        "_origin_worktree": str(tmp_path),
    }
    applied = _run(ipc.dispatch_message(apply_msg))
    assert "result" in applied, f"apply must succeed; got error: {applied.get('error')}"
    assert applied["result"]["deleted_tracked"] == ["archive/handoffs/eligible.md"]
    assert applied["result"]["receipt_path"].startswith("state/ceremony/distill-apply-disposal/")
    assert not (tmp_path / "archive" / "handoffs" / "eligible.md").exists()

    # Unstamped-manifest refusal: a SECOND run_id, assembled but never stamped.
    assemble_msg2 = dict(assemble_msg)
    assemble_msg2["id"] = 4
    assemble_msg2["params"] = dict(assemble_msg["params"])
    assemble_msg2["params"]["run_id"] = "2026-07-23-03h00"
    assembled2 = _run(ipc.dispatch_message(assemble_msg2))
    assert "result" in assembled2

    apply_msg2 = dict(apply_msg)
    apply_msg2["id"] = 5
    apply_msg2["params"] = dict(apply_msg["params"])
    apply_msg2["params"]["run_id"] = "2026-07-23-03h00"
    unstamped_result = _run(ipc.dispatch_message(apply_msg2))
    assert "error" in unstamped_result
    assert "result" not in unstamped_result


# ---------------------------------------------------------------------------
# Lineage denormalization (2026-07-23 cockpit lineage-severing fix) —
# module docstring § Lineage denormalization.
# ---------------------------------------------------------------------------


def _init_repo_for_denorm(tmp_path: Path) -> dict[str, str]:
    """Same commit shape as `_init_repo_with_commits` (root -> harvest, for
    drain-ordering) but WITHOUT pre-seeding a delete candidate — denorm tests
    author their own parent/child pair on top."""
    _git("init", "-q", cwd=tmp_path)
    _git("config", "user.email", "test@example.com", cwd=tmp_path)
    _git("config", "user.name", "Test", cwd=tmp_path)

    (tmp_path / "README.md").write_text("root\n", encoding="utf-8")
    _git("add", "--", "README.md", cwd=tmp_path)
    _git("commit", "-q", "-m", "root commit", cwd=tmp_path)

    log_path = tmp_path / "state" / "distillation-log.md"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text("## Run seed\n- seed -> EPHEMERAL, seed (run: seed)\n", encoding="utf-8")
    _git("add", "--", "state/distillation-log.md", cwd=tmp_path)
    _git("commit", "-q", "-m", "harvest commit", cwd=tmp_path)
    harvest_sha = _git("rev-parse", "HEAD", cwd=tmp_path)

    (tmp_path / "state" / "cross-repo-commitments").mkdir(parents=True, exist_ok=True)

    return {"harvest": harvest_sha}


def _write_child_handoff(
    path: Path, *, edge_field: str, edge_value: str, handoff_id: str | None = None
) -> None:
    """A delete-guard-eligible archived handoff carrying ONE succession edge
    field (predecessor or origin_handoff) naming its parent.

    `handoff_id`, when given, is what `_successor_ref` (reused from
    migrate_handoff_vocabulary.py) prefers as the `disposed_successors` entry
    value over a bare repo-relative path — tests that pre-seed a parent's
    `disposed_successors` to simulate a PRIOR run use this so the pre-seeded
    value is an opaque id, not the child's own path (a path would make guard
    3's active-reference scan see the child as "still referenced" by its own
    parent and block its delete this run — a real, separate guard
    interaction, not what these fixtures are testing).

    Carries `distill_fate: ephemeral` unconditionally: check_distill_fate's
    absent-fate branch fails CLOSED for a candidate with no git history
    (2026-08-06 safety-hole fix), so an UNTRACKED child fixture with no
    explicit fate would be newly_blocked before ever reaching the
    tracked/untracked delete mechanics these tests target. Harmless for
    TRACKED-child callers too — `ephemeral` is an unconditional PASS
    regardless of tracked status."""
    path.parent.mkdir(parents=True, exist_ok=True)
    id_line = f"handoff_id: {handoff_id}\n" if handoff_id else ""
    path.write_text(
        "---\n"
        "shipped_in: 68b27420\n"
        "status: consumed\n"
        "deployment_state: shipped\n"
        f"{edge_field}: {edge_value}\n"
        f"{id_line}"
        "realized_by: inline\n"
        "distill_fate: ephemeral\n"
        "---\n"
        "body\n",
        encoding="utf-8",
    )


def _write_parent_handoff(path: Path, *, extra_fm: str = "") -> None:
    """A minimal surviving (non-candidate) handoff — enough frontmatter shape
    for split_frontmatter/insert_fm_field to operate on."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"---\ndeployment_state: open\n{extra_fm}---\nparent body\n",
        encoding="utf-8",
    )


@_requires_rg
def test_denorm_predecessor_edge_appends_disposed_successor_before_delete(tmp_path: Path) -> None:
    shas = _init_repo_for_denorm(tmp_path)
    parent = tmp_path / "state" / "handoffs" / "parent.md"
    _write_parent_handoff(parent)
    child = tmp_path / "archive" / "handoffs" / "child.md"
    _write_child_handoff(child, edge_field="predecessor", edge_value="state/handoffs/parent.md")
    _git("add", "--", "state/handoffs/parent.md", "archive/handoffs/child.md", cwd=tmp_path)
    _git("commit", "-q", "-m", "add parent+child", cwd=tmp_path)

    manifest = _manifest([_eligible_row("archive/handoffs/child.md")])
    stamped = _stamped(manifest)

    result = _run(
        apply_disposal_manifest(tmp_path, stamped, harvest_committed_sha=shas["harvest"])
    )
    assert result.deleted_tracked == ["archive/handoffs/child.md"]
    assert not child.exists()

    parent_text = parent.read_text(encoding="utf-8")
    assert "disposed_successors: [archive/handoffs/child.md]" in parent_text
    assert "# distill: archive/handoffs/child.md disposed by /distill on" in parent_text

    assert result.denorm_written == [{
        "parent": "state/handoffs/parent.md",
        "child": "archive/handoffs/child.md",
        "successor_ref": "archive/handoffs/child.md",
        "provenance_comment": result.denorm_written[0]["provenance_comment"],
    }]
    assert _git("status", "--porcelain", cwd=tmp_path) == ""


@_requires_rg
def test_denorm_origin_handoff_edge_appends_disposed_successor_before_delete(tmp_path: Path) -> None:
    shas = _init_repo_for_denorm(tmp_path)
    parent = tmp_path / "state" / "handoffs" / "origin-parent.md"
    _write_parent_handoff(parent)
    child = tmp_path / "archive" / "handoffs" / "spinoff-child.md"
    _write_child_handoff(
        child, edge_field="origin_handoff", edge_value="state/handoffs/origin-parent.md"
    )
    _git(
        "add", "--", "state/handoffs/origin-parent.md", "archive/handoffs/spinoff-child.md",
        cwd=tmp_path,
    )
    _git("commit", "-q", "-m", "add origin parent+spinoff child", cwd=tmp_path)

    manifest = _manifest([_eligible_row("archive/handoffs/spinoff-child.md")])
    stamped = _stamped(manifest)

    result = _run(
        apply_disposal_manifest(tmp_path, stamped, harvest_committed_sha=shas["harvest"])
    )
    assert result.deleted_tracked == ["archive/handoffs/spinoff-child.md"]
    assert not child.exists()

    parent_text = parent.read_text(encoding="utf-8")
    assert "disposed_successors: [archive/handoffs/spinoff-child.md]" in parent_text
    assert result.denorm_written[0]["parent"] == "state/handoffs/origin-parent.md"


@_requires_rg
def test_denorm_skips_when_parent_also_in_disposal_batch(tmp_path: Path) -> None:
    shas = _init_repo_for_denorm(tmp_path)
    parent = tmp_path / "archive" / "handoffs" / "doomed-parent.md"
    _write_child_handoff(parent, edge_field="predecessor", edge_value="none")
    child = tmp_path / "archive" / "handoffs" / "doomed-child.md"
    # Bare-filename predecessor (dag.resolve_target resolves this fine against
    # the child's own handoff_dir) — deliberately NOT the full repo-relative
    # path, so this edge text does not ALSO trip guard 3's active-reference
    # scan against the parent's own candidacy (a full-path predecessor value
    # would make the parent read as "still referenced" and guard-block it
    # outright, which is a different, already-covered guard interaction —
    # this fixture isolates the denorm-specific "parent also in this
    # disposal batch" skip path instead).
    _write_child_handoff(
        child, edge_field="predecessor", edge_value="doomed-parent.md"
    )
    _git(
        "add", "--", "archive/handoffs/doomed-parent.md", "archive/handoffs/doomed-child.md",
        cwd=tmp_path,
    )
    _git("commit", "-q", "-m", "add doomed pair", cwd=tmp_path)

    manifest = _manifest([
        _eligible_row("archive/handoffs/doomed-parent.md"),
        _eligible_row("archive/handoffs/doomed-child.md"),
    ])
    plan = compute_apply_plan(tmp_path, manifest)
    assert plan.denorm_writes == []
    assert any(
        s["parent"] == "archive/handoffs/doomed-parent.md"
        and s["reason"] == "parent-also-in-disposal-batch"
        for s in plan.denorm_skipped
    )

    stamped = _stamped(manifest)
    result = _run(
        apply_disposal_manifest(tmp_path, stamped, harvest_committed_sha=shas["harvest"])
    )
    assert set(result.deleted_tracked) == {
        "archive/handoffs/doomed-parent.md", "archive/handoffs/doomed-child.md",
    }
    assert result.denorm_written == []


@_requires_rg
def test_denorm_idempotent_noop_when_parent_already_has_matching_entry(tmp_path: Path) -> None:
    shas = _init_repo_for_denorm(tmp_path)
    parent = tmp_path / "state" / "handoffs" / "already-denormed-parent.md"
    _write_parent_handoff(
        parent,
        extra_fm=(
            "disposed_successors: [hnd-already-denormed-child]\n"
            "# distill: hnd-already-denormed-child disposed by /distill on "
            "2026-07-20 (run prior-run) — survives only in git history from here on\n"
        ),
    )
    child = tmp_path / "archive" / "handoffs" / "already-denormed-child.md"
    _write_child_handoff(
        child, edge_field="predecessor",
        edge_value="state/handoffs/already-denormed-parent.md",
        handoff_id="hnd-already-denormed-child",
    )
    _git(
        "add", "--",
        "state/handoffs/already-denormed-parent.md",
        "archive/handoffs/already-denormed-child.md",
        cwd=tmp_path,
    )
    _git("commit", "-q", "-m", "add pre-denormed pair", cwd=tmp_path)
    pre_parent_text = parent.read_text(encoding="utf-8")

    manifest = _manifest([_eligible_row("archive/handoffs/already-denormed-child.md")])
    plan = compute_apply_plan(tmp_path, manifest)
    assert plan.denorm_writes == []
    assert plan.denorm_skipped == []

    stamped = _stamped(manifest)
    result = _run(
        apply_disposal_manifest(tmp_path, stamped, harvest_committed_sha=shas["harvest"])
    )
    assert result.deleted_tracked == ["archive/handoffs/already-denormed-child.md"]
    assert result.denorm_written == []
    assert parent.read_text(encoding="utf-8") == pre_parent_text
    assert parent.read_text(encoding="utf-8").count("disposed_successors:") == 1


@_requires_rg
def test_denorm_two_disposed_children_of_one_parent_both_get_entries(tmp_path: Path) -> None:
    """The case the single-valued continued_into design silently dropped: a
    parent with TWO children disposed in the SAME batch must end up with
    BOTH successor_refs in disposed_successors, not just the first."""
    shas = _init_repo_for_denorm(tmp_path)
    parent = tmp_path / "state" / "handoffs" / "shared-parent.md"
    _write_parent_handoff(parent)
    child_a = tmp_path / "archive" / "handoffs" / "child-a.md"
    _write_child_handoff(
        child_a, edge_field="predecessor", edge_value="state/handoffs/shared-parent.md"
    )
    child_b = tmp_path / "archive" / "handoffs" / "child-b.md"
    _write_child_handoff(
        child_b, edge_field="origin_handoff", edge_value="state/handoffs/shared-parent.md"
    )
    _git(
        "add", "--", "state/handoffs/shared-parent.md",
        "archive/handoffs/child-a.md", "archive/handoffs/child-b.md",
        cwd=tmp_path,
    )
    _git("commit", "-q", "-m", "add shared parent + two children", cwd=tmp_path)

    manifest = _manifest([
        _eligible_row("archive/handoffs/child-a.md"),
        _eligible_row("archive/handoffs/child-b.md"),
    ])
    plan = compute_apply_plan(tmp_path, manifest)
    assert {w["successor_ref"] for w in plan.denorm_writes} == {
        "archive/handoffs/child-a.md", "archive/handoffs/child-b.md",
    }
    assert all(w["parent"] == "state/handoffs/shared-parent.md" for w in plan.denorm_writes)

    stamped = _stamped(manifest)
    result = _run(
        apply_disposal_manifest(tmp_path, stamped, harvest_committed_sha=shas["harvest"])
    )
    assert set(result.deleted_tracked) == {
        "archive/handoffs/child-a.md", "archive/handoffs/child-b.md",
    }
    assert {e["successor_ref"] for e in result.denorm_written} == {
        "archive/handoffs/child-a.md", "archive/handoffs/child-b.md",
    }

    parent_text = parent.read_text(encoding="utf-8")
    assert "disposed_successors: [archive/handoffs/child-a.md, archive/handoffs/child-b.md]" in parent_text
    assert "# distill: archive/handoffs/child-a.md disposed by /distill on" in parent_text
    assert "# distill: archive/handoffs/child-b.md disposed by /distill on" in parent_text
    assert _git("status", "--porcelain", cwd=tmp_path) == ""


@_requires_rg
def test_denorm_partial_batch_failure_only_succeeded_child_gets_entry(tmp_path: Path) -> None:
    """Two children of one parent, tracked; one child's git rm fails (it
    carries an uncommitted local edit, so plain `git rm` — never `git rm -f`,
    per module docstring — correctly refuses to remove it) while the other
    succeeds. The parent's disposed_successors must contain ONLY the
    succeeded child's entry — the failed child must never be recorded as
    disposed while it is still present and tracked on disk (2026-07-23 code
    review finding: denorm writes were previously derived from the
    pre-delete plan, not actual per-child delete outcomes)."""
    shas = _init_repo_for_denorm(tmp_path)
    parent = tmp_path / "state" / "handoffs" / "shared-parent.md"
    _write_parent_handoff(parent)
    child_a = tmp_path / "archive" / "handoffs" / "child-a.md"
    _write_child_handoff(
        child_a, edge_field="predecessor", edge_value="state/handoffs/shared-parent.md"
    )
    child_b = tmp_path / "archive" / "handoffs" / "child-b.md"
    _write_child_handoff(
        child_b, edge_field="origin_handoff", edge_value="state/handoffs/shared-parent.md"
    )
    _git(
        "add", "--", "state/handoffs/shared-parent.md",
        "archive/handoffs/child-a.md", "archive/handoffs/child-b.md",
        cwd=tmp_path,
    )
    _git("commit", "-q", "-m", "add shared parent + two children", cwd=tmp_path)

    # child_a now carries an uncommitted local edit — the real-world failure
    # mode named in the finding.
    with child_a.open("a", encoding="utf-8") as f:
        f.write("uncommitted local edit\n")

    manifest = _manifest([
        _eligible_row("archive/handoffs/child-a.md"),
        _eligible_row("archive/handoffs/child-b.md"),
    ])
    stamped = _stamped(manifest)

    result = _run(
        apply_disposal_manifest(tmp_path, stamped, harvest_committed_sha=shas["harvest"])
    )

    assert result.deleted_tracked == ["archive/handoffs/child-b.md"]
    assert child_a.exists()
    assert not child_b.exists()
    assert any(f["path"] == "archive/handoffs/child-a.md" for f in result.failed)

    parent_text = parent.read_text(encoding="utf-8")
    assert "disposed_successors: [archive/handoffs/child-b.md]" in parent_text
    assert "archive/handoffs/child-a.md" not in parent_text

    assert result.denorm_written == [{
        "parent": "state/handoffs/shared-parent.md",
        "child": "archive/handoffs/child-b.md",
        "successor_ref": "archive/handoffs/child-b.md",
        "provenance_comment": result.denorm_written[0]["provenance_comment"],
    }]


@_requires_rg
def test_denorm_untracked_child_unlink_failure_writes_no_denorm_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An untracked child whose `unlink()` raises must produce NO denorm
    entry on its parent — the write is a direct synchronous
    `Path.write_text` with no commit gate, so writing it BEFORE the unlink
    outcome is known leaves a false "survives only in git history" claim on
    disk with no revert path (2026-07-23 code review finding)."""
    shas = _init_repo_for_denorm(tmp_path)
    parent = tmp_path / "state" / "handoffs" / "untracked-parent.md"
    _write_parent_handoff(parent)
    _git("add", "--", "state/handoffs/untracked-parent.md", cwd=tmp_path)
    _git("commit", "-q", "-m", "add parent", cwd=tmp_path)
    pre_parent_text = parent.read_text(encoding="utf-8")

    child = tmp_path / "archive" / "handoffs" / "untracked-child.md"
    _write_child_handoff(
        child, edge_field="predecessor", edge_value="state/handoffs/untracked-parent.md"
    )
    # Deliberately NOT git-added — stays untracked.

    real_unlink = Path.unlink

    def failing_unlink(self, *args, **kwargs):
        if self == child:
            raise OSError("simulated unlink failure")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", failing_unlink)

    manifest = _manifest([_eligible_row("archive/handoffs/untracked-child.md")])
    stamped = _stamped(manifest)

    result = _run(
        apply_disposal_manifest(tmp_path, stamped, harvest_committed_sha=shas["harvest"])
    )

    assert result.deleted_untracked == []
    assert child.exists()
    assert any(
        f["path"] == "archive/handoffs/untracked-child.md" and "unlink-failed" in f["reason"]
        for f in result.failed
    )
    assert result.denorm_written == []
    assert parent.read_text(encoding="utf-8") == pre_parent_text


@_requires_rg
def test_denorm_compute_apply_plan_alone_writes_nothing(tmp_path: Path) -> None:
    """Dry-run must stay write-free: compute_apply_plan (never
    apply_disposal_manifest) must not touch the parent or child files on
    disk, even though it computes a non-empty denorm_writes plan."""
    _init_repo_for_denorm(tmp_path)
    parent = tmp_path / "state" / "handoffs" / "untouched-parent.md"
    _write_parent_handoff(parent)
    child = tmp_path / "archive" / "handoffs" / "untouched-child.md"
    _write_child_handoff(
        child, edge_field="predecessor", edge_value="state/handoffs/untouched-parent.md"
    )
    _git(
        "add", "--", "state/handoffs/untouched-parent.md", "archive/handoffs/untouched-child.md",
        cwd=tmp_path,
    )
    _git("commit", "-q", "-m", "add untouched pair", cwd=tmp_path)
    pre_parent_text = parent.read_text(encoding="utf-8")
    pre_child_text = child.read_text(encoding="utf-8")

    manifest = _manifest([_eligible_row("archive/handoffs/untouched-child.md")])
    plan = compute_apply_plan(tmp_path, manifest)

    assert len(plan.denorm_writes) == 1
    assert plan.denorm_writes[0]["parent"] == "state/handoffs/untouched-parent.md"
    assert parent.read_text(encoding="utf-8") == pre_parent_text
    assert child.read_text(encoding="utf-8") == pre_child_text
    assert _git("status", "--porcelain", cwd=tmp_path) == ""


# ---------------------------------------------------------------------------
# Main-index resync: acquisition count + lock-retry (AC-7 / AC-8,
# docs/plans/2026-08-13-commit-seams-inherit-lock-reap-and-retry.md C6)
#
# Every OTHER git call `apply_disposal_manifest`/`_delete_tracked_and_
# append_log` makes (read-tree, rm, add-for-denorm, add-for-log, commit)
# runs against a PRIVATE `GIT_INDEX_FILE`, so none of them ever takes the
# shared `.git/index.lock` -- the main-index resync below is the ONLY step
# in this whole module that ever touches it, and the two tests here pin
# both halves of C6's fix at that single site.
# ---------------------------------------------------------------------------


@_requires_rg
def test_main_index_resync_collapses_to_one_call_not_per_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """AC-7 — counted demonstration: the main-index resync after a
    multi-survivor tracked delete must cost ONE `git update-index`
    subprocess call, not one per reaped/denorm/log path."""
    shas = _init_repo_with_commits(tmp_path)
    for name in ("second", "third"):
        candidate = tmp_path / "archive" / "handoffs" / f"{name}.md"
        candidate.write_text(
            "---\nshipped_in: 68b27420\nstatus: consumed\ndeployment_state: shipped\n"
            "realized_by: inline\n---\nbody\n",
            encoding="utf-8",
        )
        _git("add", "--", f"archive/handoffs/{name}.md", cwd=tmp_path)
    _git("commit", "-q", "-m", "add two more candidates", cwd=tmp_path)

    manifest = _manifest(
        [
            _eligible_row("archive/handoffs/eligible.md"),
            _eligible_row("archive/handoffs/second.md"),
            _eligible_row("archive/handoffs/third.md"),
        ]
    )
    stamped = _stamped(manifest)

    real_exec = asyncio.create_subprocess_exec
    update_index_calls: list[tuple] = []

    async def _counting_exec(*args, **kwargs) -> Process:
        if "update-index" in args:
            update_index_calls.append(args)
        return await real_exec(*args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _counting_exec)

    result = _run(
        apply_disposal_manifest(tmp_path, stamped, harvest_committed_sha=shas["harvest"])
    )

    assert sorted(result.deleted_tracked) == sorted(
        [
            "archive/handoffs/eligible.md",
            "archive/handoffs/second.md",
            "archive/handoffs/third.md",
        ]
    )
    assert result.failed == []
    assert len(update_index_calls) == 1, (
        f"expected ONE batched `git update-index`, got {len(update_index_calls)}: "
        f"{update_index_calls}"
    )
    for name in ("eligible.md", "second.md", "third.md"):
        assert any(name in str(arg) for arg in update_index_calls[0])


@_requires_rg
def test_main_index_resync_retries_through_lock_contention(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """AC-8 — retry composed locally via
    `coordinator_core.ops.fleet._common._update_index_with_retry` (see this
    module's in-code note, above the resync call site, for the rejected
    `git_native` route): a transient `.git/index.lock` collision on the
    main-index resync is retried and actually SUCCEEDS, rather than
    burning its only attempt and leaving the main index stale."""
    shas = _init_repo_with_commits(tmp_path)
    manifest = _manifest([_eligible_row("archive/handoffs/eligible.md")])
    stamped = _stamped(manifest)

    real_exec = asyncio.create_subprocess_exec
    attempts = {"update-index": 0}

    class _FakeLockedProc:
        returncode = 128

        async def communicate(self):
            return b"", b"fatal: Unable to create '.../.git/index.lock': File exists."

    async def _flaky_exec(*args, **kwargs):
        if "update-index" in args:
            attempts["update-index"] += 1
            if attempts["update-index"] < 3:
                return _FakeLockedProc()
        return await real_exec(*args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _flaky_exec)

    result = _run(
        apply_disposal_manifest(tmp_path, stamped, harvest_committed_sha=shas["harvest"])
    )

    assert result.deleted_tracked == ["archive/handoffs/eligible.md"]
    assert result.failed == []
    assert attempts["update-index"] == 3, (
        "expected exactly 2 lock-contention retries before success"
    )
    # Main index actually converged -- a clean status proves the resync
    # eventually SUCCEEDED, not merely that its non-fatal failure was
    # swallowed.
    assert _git("status", "--porcelain", cwd=tmp_path) == ""


@_requires_rg
def test_main_index_resync_persistent_failure_log_is_honest_about_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """On a persistent (retry-
    exhausted) resync failure, the error log must NOT claim every batched
    path is confirmed affected (git update-index applies positionally and
    can partially succeed before failing on a later path). The message must
    (a) frame the path list as the attempted batch, not a confirmed-dirty
    list, and (b) surface git's own stderr."""
    import logging

    shas = _init_repo_with_commits(tmp_path)
    manifest = _manifest([_eligible_row("archive/handoffs/eligible.md")])
    stamped = _stamped(manifest)

    real_exec = asyncio.create_subprocess_exec

    class _FakeLockedProc:
        returncode = 128

        async def communicate(self):
            return (
                b"",
                b"fatal: Unable to create '.../.git/index.lock': File exists.",
            )

    async def _always_locked_exec(*args, **kwargs):
        if "update-index" in args:
            return _FakeLockedProc()
        return await real_exec(*args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _always_locked_exec)

    with caplog.at_level(logging.ERROR, logger="coordinator_core.ops.distill_apply_disposal"):
        result = _run(
            apply_disposal_manifest(tmp_path, stamped, harvest_committed_sha=shas["harvest"])
        )

    # The tracked delete + commit itself is unaffected -- the resync failure
    # is non-fatal by design (mirrors rm_and_commit's posture).
    assert result.deleted_tracked == ["archive/handoffs/eligible.md"]

    resync_records = [
        r for r in caplog.records if "main-index resync FAILED" in r.getMessage()
    ]
    assert len(resync_records) == 1
    message = resync_records[0].getMessage()
    # Honest framing: the path list is the attempted batch, not confirmed-dirty.
    assert "not all necessarily affected" in message
    assert "positionally" in message
    # git's own stderr is surfaced, not swallowed.
    assert "index.lock" in message


@_requires_rg
def test_tracked_rm_process_count_does_not_grow_with_the_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`_delete_tracked_and_append_log`'s tracked-delete loop must issue ONE
    `git rm` spawn for the whole tracked_paths batch, not one per path
    (amplification hitlist, 2026-08-19 — `git rm` natively accepts N
    pathspecs). Pins PROCESS COUNT DOES NOT GROW WITH N: a 3-candidate batch
    must cost the SAME number of `git rm` spawns as a 1-candidate batch."""
    real_exec = asyncio.create_subprocess_exec
    rm_spawns: list[list[str]] = []

    async def _counting_exec(*args, **kwargs) -> Process:
        if len(args) >= 2 and args[0] == "git" and args[1] == "rm":
            rm_spawns.append(list(args))
        return await real_exec(*args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _counting_exec)

    shas = _init_repo_with_commits(tmp_path)
    manifest = _manifest([_eligible_row("archive/handoffs/eligible.md")])
    stamped = _stamped(manifest)
    first = _run(
        apply_disposal_manifest(tmp_path, stamped, harvest_committed_sha=shas["harvest"])
    )
    assert first.deleted_tracked == ["archive/handoffs/eligible.md"]
    rm_spawns_for_one = len(rm_spawns)
    assert rm_spawns_for_one == 1

    rm_spawns.clear()
    _git("reset", "--hard", shas["head"], cwd=tmp_path)
    for i in range(3):
        candidate = tmp_path / "archive" / "handoffs" / f"eligible-{i}.md"
        candidate.write_text(
            "---\nshipped_in: 68b27420\nstatus: consumed\n"
            "deployment_state: shipped\nrealized_by: inline\n---\nbody\n",
            encoding="utf-8",
        )
        _git("add", "--", f"archive/handoffs/eligible-{i}.md", cwd=tmp_path)
    _git("commit", "-q", "-m", "add three more candidates", cwd=tmp_path)
    head_sha = _git("rev-parse", "HEAD", cwd=tmp_path)

    manifest_three = _manifest(
        [_eligible_row(f"archive/handoffs/eligible-{i}.md") for i in range(3)],
        run_id="2026-07-23-02h00",
    )
    stamped_three = _stamped(manifest_three)
    second = _run(
        apply_disposal_manifest(tmp_path, stamped_three, harvest_committed_sha=shas["harvest"])
    )
    assert sorted(second.deleted_tracked) == [
        "archive/handoffs/eligible-0.md",
        "archive/handoffs/eligible-1.md",
        "archive/handoffs/eligible-2.md",
    ]
    assert len(rm_spawns) == rm_spawns_for_one, (
        f"3-candidate batch cost {len(rm_spawns)} `git rm` spawns against "
        f"{rm_spawns_for_one} for 1: {rm_spawns}"
    )


# ---------------------------------------------------------------------------
# post_run.finish tail (distill): its own scoped commit after the disposal commit.
# ---------------------------------------------------------------------------

_SID = "00000000-0000-4000-8000-000000000000"


def _init_repo_with_wiki_harvest(tmp_path: Path) -> str:
    """Root commit; a harvest commit adding the log plus one wiki page with a wrong H1; the
    candidate commit. Returns the harvest sha."""
    _git("init", "-q", "-b", "main", cwd=tmp_path)
    _git("config", "user.email", "test@example.com", cwd=tmp_path)
    _git("config", "user.name", "Test", cwd=tmp_path)
    (tmp_path / "README.md").write_text("root\n", encoding="utf-8")
    _git("add", "--", "README.md", cwd=tmp_path)
    _git("commit", "-q", "-m", "root commit", cwd=tmp_path)

    log = tmp_path / "state" / "distillation-log.md"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("## Run seed\n- seed -> EPHEMERAL, seed (run: seed)\n", encoding="utf-8")
    page = tmp_path / "docs" / "wiki" / "harvest" / "page.md"
    page.parent.mkdir(parents=True, exist_ok=True)
    page.write_text("---\ntitle: Harvested\n---\n# Wrong\n\nBody.\n", encoding="utf-8")
    _git("add", "--", "state/distillation-log.md", _WIKI + "harvest/page.md", cwd=tmp_path)
    _git("commit", "-q", "-m", "harvest commit", cwd=tmp_path)
    harvest = _git("rev-parse", "HEAD", cwd=tmp_path)

    (tmp_path / "state" / "cross-repo-commitments").mkdir(parents=True, exist_ok=True)
    handoff = tmp_path / "archive" / "handoffs" / "eligible.md"
    handoff.parent.mkdir(parents=True, exist_ok=True)
    handoff.write_text(
        "---\nshipped_in: 68b27420\nstatus: consumed\ndeployment_state: shipped\n"
        "realized_by: inline\n---\nbody\n",
        encoding="utf-8",
    )
    _git("add", "--", "archive/handoffs/eligible.md", cwd=tmp_path)
    _git("commit", "-q", "-m", "add candidate", cwd=tmp_path)
    return harvest


def _dispatch_apply(tmp_path: Path, harvest: str, run_id: str) -> dict:
    import coordinator_core.ipc as ipc
    import coordinator_core.ops  # noqa: F401 — eager registration

    def _msg(i: int, method: str, params: dict) -> dict:
        return {"jsonrpc": "2.0", "id": i, "method": method, "params": params,
                "_origin_worktree": str(tmp_path)}

    for i, (method, params) in enumerate(
        [
            ("distill.assemble_disposal_manifest",
             {"run_id": run_id, "candidates": ["archive/handoffs/eligible.md"]}),
            ("distill.stamp_disposal",
             {"run_id": run_id, "by": "pm", "at": "2026-07-23T10:00:00Z",
              "note": "approved, mass-throttle-ack (single-candidate fixture)"}),
        ],
        start=1,
    ):
        assert "result" in _run(ipc.dispatch_message(_msg(i, method, params)))
    return _run(ipc.dispatch_message(
        _msg(3, "distill.apply_disposal", {"run_id": run_id, "harvest_committed_sha": harvest})
    ))


@_requires_rg
def test_default_param_apply_ends_in_post_run_finish_as_its_own_commit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", _SID)
    harvest = _init_repo_with_wiki_harvest(tmp_path)
    before = _git("rev-list", "--count", "HEAD", cwd=tmp_path)

    applied = _dispatch_apply(tmp_path, harvest, "2026-07-23-04h00")

    assert "result" in applied, applied.get("error")
    result = applied["result"]
    assert result["deleted_tracked"] == ["archive/handoffs/eligible.md"]
    tail = result["post_run"]
    assert tail["pipeline"] == "distill" and tail["exit_code"] == 0, tail
    assert tail["commit"]["committed"] is True
    page = (tmp_path / _WIKI / "harvest/page.md").read_text(encoding="utf-8")
    assert page.startswith("---\ntitle: Harvested\n---\n# Harvested\n")
    assert (tmp_path / _WIKI / "harvest/_index.md").is_file()
    tracked = _git("ls-files", cwd=tmp_path).splitlines()
    assert result["receipt_path"] in tracked
    assert _WIKI + "harvest/_index.md" in tracked
    subjects = _git("log", "--format=%s", f"-{int(_git('rev-list', '--count', 'HEAD', cwd=tmp_path)) - int(before)}",
                    cwd=tmp_path).splitlines()
    assert any(s.startswith("distill: apply disposal for run 2026-07-23-04h00") for s in subjects)
    assert any(s.startswith("distill: post-run finish for 2026-07-23-04h00") for s in subjects)
    porcelain = [
        ln[3:] for ln in _git("status", "--porcelain", "-uall", cwd=tmp_path).splitlines()
        if not ln[3:].startswith((".coordinator-local/", "state/scratch/"))
    ]
    assert porcelain == []


def _write_run_result(tmp_path: Path, run_id: str, promoted: list[str]) -> None:
    run_dir = tmp_path / "state" / "scratch" / "artifact-distillation" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "run-result.json").write_text(
        json.dumps({"run_id": run_id, "promoted_files": promoted, "distillation_log_rows": []}),
        encoding="utf-8",
    )


def _seed_run_result_after_manifest(tmp_path: Path, monkeypatch, run_id: str, promoted: list[str]) -> None:
    import coordinator_core.ops.distill_apply_disposal as dad

    real = dad.write_apply_receipt

    def _receipt(root, result, **kw) -> Path:
        _write_run_result(tmp_path, run_id, promoted)
        return real(root, result, **kw)

    monkeypatch.setattr(dad, "write_apply_receipt", _receipt)


@_requires_rg
def test_p5_audit_fails_the_tail_on_an_unexplained_tree_change(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", _SID)
    harvest = _init_repo_with_wiki_harvest(tmp_path)
    (tmp_path / "stray.txt").write_text("x\n", encoding="utf-8")
    _seed_run_result_after_manifest(tmp_path, monkeypatch, "2026-07-23-07h00", [_WIKI + "harvest/page.md"])
    head = _git("rev-parse", "HEAD", cwd=tmp_path)

    tail = _dispatch_apply(tmp_path, harvest, "2026-07-23-07h00")["result"]["post_run"]

    assert tail["exit_code"] == 1 and tail["unexplained"] == ["stray.txt"] and tail["commit"] is None
    assert _git("log", "--format=%s", "-1", cwd=tmp_path).startswith("distill: apply disposal")
    assert _git("rev-parse", "HEAD", cwd=tmp_path) != head


@_requires_rg
def test_p5_audit_passes_when_every_change_is_explained(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", _SID)
    harvest = _init_repo_with_wiki_harvest(tmp_path)
    _seed_run_result_after_manifest(tmp_path, monkeypatch, "2026-07-23-08h00", [_WIKI + "harvest/page.md"])

    tail = _dispatch_apply(tmp_path, harvest, "2026-07-23-08h00")["result"]["post_run"]

    assert tail["exit_code"] == 0, tail
    assert tail["commit"]["committed"] is True


@_requires_rg
def test_a_refused_apply_skips_the_tail(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops import post_run_finish

    calls: list[dict] = []
    monkeypatch.setattr(post_run_finish, "_handler", lambda params, repo_root=None: calls.append(params) or {})
    harvest = _init_repo_with_wiki_harvest(tmp_path)

    with pytest.raises(ValueError):
        _run(_handler({"run_id": "2026-07-23-05h00", "harvest_committed_sha": harvest},
                      repo_root=tmp_path / ".git"))

    assert calls == []


def test_verify_drain_ordering_returns_the_harvest_commit_paths(tmp_path: Path) -> None:
    shas = _init_repo_with_commits(tmp_path)

    assert _run(verify_drain_ordering(tmp_path, shas["harvest"])) == ["state/distillation-log.md"]


def test_missing_run_id_error_names_the_producing_op(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    with pytest.raises(ValueError, match="distill.assemble_disposal_manifest"):
        _run(_handler({"harvest_committed_sha": "abc"}, repo_root=tmp_path / ".git"))
    assert not (tmp_path / "state").exists()


def test_absent_manifest_error_names_assemble_not_stamp_as_producer(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    with pytest.raises(ValueError, match="run distill.assemble_disposal_manifest"):
        _run(_handler({"run_id": "r1", "harvest_committed_sha": "abc"}, repo_root=tmp_path / ".git"))


def _init_repo_with_warp_runs(tmp_path: Path) -> str:
    """Harvest commit tracks the log (DISTILLED row for run `ask-consumed` only) and two terminal
    warp runs; then the candidate commit. Returns the harvest sha."""
    _git("init", "-q", "-b", "main", cwd=tmp_path)
    _git("config", "user.email", "test@example.com", cwd=tmp_path)
    _git("config", "user.name", "Test", cwd=tmp_path)
    (tmp_path / "README.md").write_text("root\n", encoding="utf-8")
    _git("add", "--", "README.md", cwd=tmp_path)
    _git("commit", "-q", "-m", "root commit", cwd=tmp_path)
    edit = {"path": "README.md", "kind": "write", "old": "", "new": "root\n"}
    for name in ("ask-consumed", "ask-unlogged"):
        run = tmp_path / "state" / "warp" / name
        run.mkdir(parents=True)
        (run / "own-edits.jsonl").write_text(json.dumps(edit) + "\n", encoding="utf-8")
        (run / "spine.md").write_text("spine\n", encoding="utf-8")
        (run / "run-outcome.json").write_text("{}", encoding="utf-8")
    log = tmp_path / "state" / "distillation-log.md"
    log.write_text("## Run r1\n- state/warp/ask-consumed/spine.md -> DISTILLED, fate (run: r1)\n",
                   encoding="utf-8")
    _git("add", "--", "state/warp", "state/distillation-log.md", cwd=tmp_path)
    _git("commit", "-q", "-m", "harvest commit", cwd=tmp_path)
    harvest = _git("rev-parse", "HEAD", cwd=tmp_path)
    handoff = tmp_path / "archive" / "handoffs" / "eligible.md"
    handoff.parent.mkdir(parents=True, exist_ok=True)
    handoff.write_text(
        "---\nshipped_in: 68b27420\nstatus: consumed\ndeployment_state: shipped\n"
        "realized_by: inline\n---\nbody\n",
        encoding="utf-8",
    )
    _git("add", "--", "archive/handoffs/eligible.md", cwd=tmp_path)
    _git("commit", "-q", "-m", "add candidate", cwd=tmp_path)
    return harvest


@_requires_rg
def test_apply_removes_the_consumed_warp_run_and_keeps_the_unconsumed_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", _SID)
    harvest = _init_repo_with_warp_runs(tmp_path)

    applied = _dispatch_apply(tmp_path, harvest, "2026-07-23-09h00")

    assert "result" in applied, applied.get("error")
    cleanup = applied["result"]["warp_cleanup"]
    assert cleanup["removed_tracked"] == ["ask-consumed"], cleanup
    assert sorted(cleanup["removed_paths"]) == [
        "state/warp/ask-consumed/own-edits.jsonl",
        "state/warp/ask-consumed/run-outcome.json",
        "state/warp/ask-consumed/spine.md",
    ]
    assert {k["run"]: k["reason"] for k in cleanup["kept"]} == {"ask-unlogged": "not-consumed"}
    assert not (tmp_path / "state" / "warp" / "ask-consumed").exists()
    assert (tmp_path / "state" / "warp" / "ask-unlogged" / "spine.md").is_file()
    assert applied["result"]["post_run"]["exit_code"] == 0, applied["result"]["post_run"]
    tracked = _git("ls-files", "state/warp", cwd=tmp_path).splitlines()
    assert all(p.startswith("state/warp/ask-unlogged/") for p in tracked)


@_requires_rg
def test_apply_with_no_consumed_warp_run_changes_no_warp_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", _SID)
    harvest = _init_repo_with_wiki_harvest(tmp_path)

    cleanup = _dispatch_apply(tmp_path, harvest, "2026-07-23-10h00")["result"]["warp_cleanup"]

    assert cleanup["removed_paths"] == [] and cleanup["removed_tracked"] == []


# ---------------------------------------------------------------------------
# Monthly log shards
# ---------------------------------------------------------------------------

_CANDIDATE = "archive/handoffs/eligible.md"
_OLD_LOG = "state/distillation-log.md"


def _shard_rel() -> str:
    return f"state/distillation-log/{datetime.now(timezone.utc):%Y-%m}.md"


def _grow_old_log(root: Path) -> None:
    """Commit the old log at over the state blob limit, so new rows go to a shard."""
    log = root / _OLD_LOG
    log.write_text("## Run big\n" + "- seed -> EPHEMERAL, seed (run: big)\n" * 8000, encoding="utf-8")
    _git("add", "--", _OLD_LOG, cwd=root)
    _git("commit", "-q", "-m", "grow log", cwd=root)


def _fail_commit(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops import distill_apply_disposal as mod

    real_run_git = mod._run_git

    async def failing_commit(*args, **kwargs):
        if "commit" in args:
            return 1, b"", b"boom"
        return await real_run_git(*args, **kwargs)

    monkeypatch.setattr(mod, "_run_git", failing_commit)


def _apply(root: Path, harvest: str):
    stamped = _stamped(_manifest([_eligible_row(_CANDIDATE)]))
    return _run(apply_disposal_manifest(root, stamped, harvest_committed_sha=harvest))


def test_verify_drain_ordering_passes_shard_only_harvest_commit(tmp_path: Path) -> None:
    _init_repo_with_commits(tmp_path)
    shard = tmp_path / _shard_rel()
    shard.parent.mkdir(parents=True)
    shard.write_text("## Run s\n- a -> SKIP, f (run: s)\n", encoding="utf-8")
    _git("add", "--", _shard_rel(), cwd=tmp_path)
    _git("commit", "-q", "-m", "shard harvest", cwd=tmp_path)
    sha = _git("rev-parse", "HEAD", cwd=tmp_path)

    assert _run(verify_drain_ordering(tmp_path, sha)) == [_shard_rel()]


@_requires_rg
def test_apply_writes_a_new_shard_and_commits_it(tmp_path: Path) -> None:
    shas = _init_repo_with_commits(tmp_path)
    _grow_old_log(tmp_path)
    old = (tmp_path / _OLD_LOG).read_bytes()

    result = _apply(tmp_path, shas["harvest"])

    assert result.failed == [] and result.deleted_tracked == [_CANDIDATE]
    assert (tmp_path / _OLD_LOG).read_bytes() == old
    assert f"{_CANDIDATE} -> EPHEMERAL" in (tmp_path / _shard_rel()).read_text(encoding="utf-8")
    assert _shard_rel() in _git("show", "--name-only", "--format=", "HEAD", cwd=tmp_path).splitlines()
    assert _git("status", "--porcelain", cwd=tmp_path) == ""


@_requires_rg
def test_failed_commit_removes_a_new_shard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    shas = _init_repo_with_commits(tmp_path)
    _grow_old_log(tmp_path)
    old = (tmp_path / _OLD_LOG).read_bytes()
    _fail_commit(monkeypatch)

    result = _apply(tmp_path, shas["harvest"])

    assert result.deleted_tracked == []
    assert any("commit-failed" in f["reason"] for f in result.failed)
    assert (tmp_path / _CANDIDATE).exists()
    assert (tmp_path / _OLD_LOG).read_bytes() == old
    assert not (tmp_path / _shard_rel()).exists()
    assert _git("status", "--porcelain", cwd=tmp_path) == ""


@_requires_rg
def test_failed_commit_keeps_uncommitted_shard_rows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    shas = _init_repo_with_commits(tmp_path)
    shard = tmp_path / _shard_rel()
    shard.parent.mkdir(parents=True)
    shard.write_text("## Run s\n- a -> SKIP, f (run: s)\n", encoding="utf-8")
    _git("add", "--", _shard_rel(), cwd=tmp_path)
    _git("commit", "-q", "-m", "shard", cwd=tmp_path)
    shard.write_bytes(shard.read_bytes() + b"- b -> SKIP, f (run: s)\n")
    prior = shard.read_bytes()
    _fail_commit(monkeypatch)

    _apply(tmp_path, shas["harvest"])

    assert shard.read_bytes() == prior
    assert (tmp_path / _CANDIDATE).exists()


@_requires_rg
def test_log_write_failure_after_git_rm_restores_the_candidates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shas = _init_repo_with_commits(tmp_path)

    def failing_write(plan) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(_log_append, "write_append", failing_write)

    result = _apply(tmp_path, shas["harvest"])

    assert result.deleted_tracked == []
    assert any("log-stage-failed: disk full" in f["reason"] for f in result.failed)
    assert (tmp_path / _CANDIDATE).exists()
    assert _git("status", "--porcelain", cwd=tmp_path) == ""


@_requires_rg
def test_log_write_failure_with_only_untracked_rows_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shas = _init_repo_with_commits(tmp_path)
    untracked = tmp_path / "archive" / "handoffs" / "untracked.md"
    untracked.write_text(
        "---\nshipped_in: 68b27420\nstatus: consumed\ndeployment_state: shipped\n"
        "realized_by: inline\ndistill_fate: ephemeral\n---\nbody\n",
        encoding="utf-8",
    )

    def failing_write(plan) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(_log_append, "write_append", failing_write)
    stamped = _stamped(_manifest([_eligible_row("archive/handoffs/untracked.md")]))

    result = _run(apply_disposal_manifest(tmp_path, stamped, harvest_committed_sha=shas["harvest"]))

    assert any("log-stage-failed: disk full" in f["reason"] for f in result.failed)


@_requires_rg
@pytest.mark.parametrize("fault", ["unfittable-row", "undecodable-newest-shard", "undecodable-older-shard"])
def test_a_log_that_cannot_take_the_rows_deletes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    from coordinator_core.ops import state_commit_policy

    shas = _init_repo_with_commits(tmp_path)
    untracked = tmp_path / "archive" / "handoffs" / "untracked.md"
    untracked.write_text(
        "---\nshipped_in: 68b27420\nstatus: consumed\ndeployment_state: shipped\n"
        "realized_by: inline\ndistill_fate: ephemeral\n---\nbody\n",
        encoding="utf-8",
    )
    if fault == "unfittable-row":
        monkeypatch.setattr(state_commit_policy, "STATE_BLOB_MAX_BYTES", 20)
    else:
        name = _shard_rel() if fault == "undecodable-newest-shard" else "state/distillation-log/2000-01.md"
        shard = tmp_path / name
        shard.parent.mkdir(parents=True)
        shard.write_bytes(b"\xff\xfe")
    old = (tmp_path / _OLD_LOG).read_bytes()
    stamped = _stamped(
        _manifest([_eligible_row(_CANDIDATE), _eligible_row("archive/handoffs/untracked.md")])
    )

    with pytest.raises(ApplyDisposalError, match="nothing deleted"):
        _run(apply_disposal_manifest(tmp_path, stamped, harvest_committed_sha=shas["harvest"]))

    assert (tmp_path / _CANDIDATE).exists() and untracked.exists()
    assert (tmp_path / _OLD_LOG).read_bytes() == old


# ---------------------------------------------------------------------------
# Containment: nothing outside the repo is read, written or deleted
# ---------------------------------------------------------------------------

_SIBLING = "archive/handoffs/sibling.md"
_UNTRACKED = "archive/handoffs/untracked.md"
_ELIGIBLE_BODY = (
    "---\nshipped_in: 68b27420\nstatus: consumed\ndeployment_state: shipped\n"
    "realized_by: inline\ndistill_fate: ephemeral\n---\nbody\n"
)


def _hostile_repo(tmp_path: Path) -> tuple[Path, Path, str]:
    """A made-up repo, a directory beside it that must stay untouched, and the harvest sha."""
    repo, outside = tmp_path / "repo", tmp_path / "outside"
    repo.mkdir()
    outside.mkdir()
    (outside / "victim.md").write_text(_ELIGIBLE_BODY, encoding="utf-8")
    return repo, outside, _init_repo_with_commits(repo)["harvest"]


def _add_candidate(repo: Path, rel: str, *, tracked: bool = True, body: str = _ELIGIBLE_BODY) -> Path:
    path = repo / rel
    path.write_text(body, encoding="utf-8")
    if tracked:
        _git("add", "--", rel, cwd=repo)
        _git("commit", "-q", "-m", f"add {rel}", cwd=repo)
    return path


def _apply_rows(repo: Path, harvest: str, rows: list[dict], run_id: str = "2026-07-23-01h00"):
    stamped = _stamped(_manifest(rows, run_id=run_id))
    return _run(apply_disposal_manifest(repo, stamped, harvest_committed_sha=harvest))


def _assert_nothing_happened(repo: Path, outside: Path, head: str) -> None:
    assert (repo / _CANDIDATE).exists()
    assert (outside / "victim.md").read_text(encoding="utf-8") == _ELIGIBLE_BODY
    assert _git("rev-parse", "HEAD", cwd=repo) == head


def _hostile_row_path(shape: str, repo: Path, outside: Path) -> str:
    if shape == "absolute":
        return str(outside / "victim.md")
    if shape == "dotdot":
        return "../outside/victim.md"
    if shape == "symlink":
        (repo / "archive" / "link").symlink_to(outside, target_is_directory=True)
        return "archive/link/victim.md"
    return ".git/config"


@pytest.mark.parametrize("eligible", [True, False])
@pytest.mark.parametrize("shape", ["absolute", "dotdot", "symlink", "dotgit"])
def test_one_hostile_row_refuses_the_whole_manifest(tmp_path: Path, shape: str, eligible: bool) -> None:
    repo, outside, harvest = _hostile_repo(tmp_path)
    head = _git("rev-parse", "HEAD", cwd=repo)
    hostile = _eligible_row(_hostile_row_path(shape, repo, outside))
    hostile["eligible"] = eligible
    if not eligible:
        hostile["retention_reason"] = "kept"

    with pytest.raises(DistillPathError, match=r"rows\[1\]\.path"):
        _apply_rows(repo, harvest, [_eligible_row(_CANDIDATE), hostile])

    _assert_nothing_happened(repo, outside, head)
    assert (repo / ".git" / "config").exists()


def _hostile_run_id(shape: str, repo: Path, outside: Path) -> str:
    if shape == "symlink":
        base = repo / "state" / "scratch" / "artifact-distillation"
        base.mkdir(parents=True)
        (base / "linked").symlink_to(outside, target_is_directory=True)
        return "linked"
    return {"absolute": str(outside), "dotdot": "../../../../outside", "dotgit": ".git"}[shape]


@pytest.mark.parametrize("via", ["manifest", "param"])
@pytest.mark.parametrize("shape", ["absolute", "dotdot", "symlink", "dotgit"])
def test_hostile_run_id_is_refused(tmp_path: Path, shape: str, via: str) -> None:
    repo, outside, harvest = _hostile_repo(tmp_path)
    head = _git("rev-parse", "HEAD", cwd=repo)
    run_id = _hostile_run_id(shape, repo, outside)

    with pytest.raises(DistillPathError, match="run_id"):
        if via == "manifest":
            _apply_rows(repo, harvest, [_eligible_row(_CANDIDATE)], run_id=run_id)
        else:
            _run(_handler({"run_id": run_id, "harvest_committed_sha": harvest}, repo_root=repo / ".git"))

    _assert_nothing_happened(repo, outside, head)
    assert sorted(p.name for p in outside.iterdir()) == ["victim.md"]


def test_manifest_run_id_differing_from_the_param_is_refused(tmp_path: Path) -> None:
    repo, outside, harvest = _hostile_repo(tmp_path)
    head = _git("rev-parse", "HEAD", cwd=repo)
    path = manifest_path_for_run(repo, "run-a")
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(_stamped(_manifest([_eligible_row(_CANDIDATE)], run_id="run-b"))), encoding="utf-8"
    )

    with pytest.raises(DistillPathError, match="differs"):
        _run(_handler({"run_id": "run-a", "harvest_committed_sha": harvest}, repo_root=repo / ".git"))

    _assert_nothing_happened(repo, outside, head)


@pytest.mark.parametrize(
    "target",
    [
        "state/distillation-log.md",
        "state/distillation-log",
        "state/distillation-log/2026-07.md",
        "state/ceremony/distill-apply-disposal",
    ],
)
def test_a_fixed_write_target_leading_outside_is_refused(tmp_path: Path, target: str) -> None:
    repo, outside, harvest = _hostile_repo(tmp_path)
    head = _git("rev-parse", "HEAD", cwd=repo)
    link = repo / target
    link.parent.mkdir(parents=True, exist_ok=True)
    link.unlink(missing_ok=True)
    link.symlink_to(outside / ("log.md" if target.endswith(".md") else ""))

    with pytest.raises(DistillPathError):
        _apply_rows(repo, harvest, [_eligible_row(_CANDIDATE)])

    _assert_nothing_happened(repo, outside, head)
    assert sorted(p.name for p in outside.iterdir()) == ["victim.md"]


def _swap_for_outside_link(path: Path, outside: Path) -> None:
    path.unlink()
    path.symlink_to(outside / "victim.md")


def _log_text(repo: Path) -> str:
    return (repo / _OLD_LOG).read_text(encoding="utf-8")


@_requires_rg
def test_path_swapped_before_unlink_is_not_deleted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops import distill_apply_disposal as mod

    repo, outside, harvest = _hostile_repo(tmp_path)
    swapped = _add_candidate(repo, _UNTRACKED, tracked=False)
    real_is_tracked = mod._is_tracked

    async def swapping_is_tracked(root, path):
        status = await real_is_tracked(root, path)
        _swap_for_outside_link(swapped, outside)
        return status

    monkeypatch.setattr(mod, "_is_tracked", swapping_is_tracked)

    result = _apply_rows(repo, harvest, [_eligible_row(_CANDIDATE), _eligible_row(_UNTRACKED)])

    assert swapped.is_symlink()
    assert (outside / "victim.md").exists()
    assert result.deleted_untracked == [] and result.deleted_tracked == [_CANDIDATE]
    assert any(f["path"] == _UNTRACKED and "outside the repo" in f["reason"] for f in result.failed)
    assert _UNTRACKED not in _log_text(repo)


@_requires_rg
@pytest.mark.parametrize("batch_fails", [False, True])
def test_path_swapped_before_git_rm_is_not_deleted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch_fails: bool
) -> None:
    from coordinator_core.ops import distill_apply_disposal as mod

    repo, outside, harvest = _hostile_repo(tmp_path)
    swapped = _add_candidate(repo, _SIBLING)
    real_run_git = mod._run_git

    async def swapping_run_git(*args, **kwargs):
        if not batch_fails and args[0] == "read-tree":
            _swap_for_outside_link(swapped, outside)
        if batch_fails and args[0] == "rm" and len(args) > 3:
            _swap_for_outside_link(swapped, outside)
            return 1, b"", b"simulated batch failure"
        return await real_run_git(*args, **kwargs)

    monkeypatch.setattr(mod, "_run_git", swapping_run_git)

    result = _apply_rows(repo, harvest, [_eligible_row(_CANDIDATE), _eligible_row(_SIBLING)])

    assert swapped.is_symlink()
    assert (outside / "victim.md").exists()
    assert result.deleted_tracked == [_CANDIDATE]
    assert any(f["path"] == _SIBLING and "outside the repo" in f["reason"] for f in result.failed)
    log = _log_text(repo)
    assert f"{_CANDIDATE} -> EPHEMERAL" in log and _SIBLING not in log


@_requires_rg
def test_parent_edge_leading_outside_is_skipped_and_left_alone(tmp_path: Path) -> None:
    repo, outside, harvest = _hostile_repo(tmp_path)
    victim = outside / "victim.md"
    _add_candidate(
        repo, _SIBLING,
        body=_ELIGIBLE_BODY.replace("---\n", f"---\npredecessor: {victim}\n", 1),
    )

    result = _apply_rows(repo, harvest, [_eligible_row(_SIBLING)])

    assert result.deleted_tracked == [_SIBLING]
    assert [s["reason"] for s in result.denorm_skipped] == ["parent-outside-repo"]
    assert victim.read_text(encoding="utf-8") == _ELIGIBLE_BODY


def test_a_parent_outside_the_repo_is_never_written(tmp_path: Path) -> None:
    from coordinator_core.ops.distill_apply_disposal import _write_denormalizations

    repo, outside, _harvest = _hostile_repo(tmp_path)
    victim = outside / "victim.md"
    parent = "archive/handoffs/parent.md"
    (repo / parent).symlink_to(victim)
    entry = {"parent": parent, "child": _CANDIDATE, "successor_ref": "x", "provenance_comment": "# x"}

    _t, _u, applied, failed = _run(_write_denormalizations(repo, [entry]))

    assert applied == [] and "resolves outside the repo" in failed[0]["reason"]
    assert victim.read_text(encoding="utf-8") == _ELIGIBLE_BODY


@_requires_rg
def test_commit_failure_keeps_another_writers_rows_and_names_the_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.ops import distill_apply_disposal as mod

    repo, _outside, harvest = _hostile_repo(tmp_path)
    real_run_git = mod._run_git

    async def commit_after_peer_append(*args, **kwargs):
        if "commit" in args:
            _log_append.append_row(repo / _OLD_LOG, "peer.md", "SKIP", "peer", "peer-run")
            return 1, b"", b"boom"
        return await real_run_git(*args, **kwargs)

    monkeypatch.setattr(mod, "_run_git", commit_after_peer_append)

    result = _apply_rows(repo, harvest, [_eligible_row(_CANDIDATE)])

    assert "peer.md" in _log_text(repo)
    [failure] = result.failed
    assert "revert-also-failed" in failure["reason"] and "distillation-log.md" in failure["reason"]
    assert (repo / _CANDIDATE).exists()


def test_a_cancelled_commit_undoes_the_append(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops import distill_apply_disposal as mod

    repo, _outside, harvest = _hostile_repo(tmp_path)
    before = _log_text(repo)
    real_run_git = mod._run_git

    async def cancelled_commit(*args, **kwargs):
        if "commit" in args:
            raise asyncio.CancelledError
        return await real_run_git(*args, **kwargs)

    monkeypatch.setattr(mod, "_run_git", cancelled_commit)

    with pytest.raises(asyncio.CancelledError):
        _apply_rows(repo, harvest, [_eligible_row(_CANDIDATE)])

    assert _log_text(repo) == before


def test_a_leftover_partial_batch_refuses_before_any_delete(tmp_path: Path) -> None:
    repo, _outside, harvest = _hostile_repo(tmp_path)
    untracked = _add_candidate(repo, _UNTRACKED, tracked=False)
    shards = repo / "state" / "distillation-log"
    shards.mkdir()
    written = b"## Run s\n- a -> SKIP, f (run: s)\n"
    (shards / "2000-01.md").write_bytes(written)
    digest = hashlib.sha256(written).hexdigest()
    files = [
        {"name": "2000-01.md", "prior": None, "new": digest},
        {"name": "2000-02.md", "prior": None, "new": digest},
    ]
    (shards / ".pending-append.json").write_text(json.dumps({"files": files}), encoding="utf-8")

    with pytest.raises(ApplyDisposalError, match="nothing deleted"):
        _apply_rows(repo, harvest, [_eligible_row(_CANDIDATE), _eligible_row(_UNTRACKED)])

    assert untracked.exists() and (repo / _CANDIDATE).exists()
